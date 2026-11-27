"""Build the whole Halloran demo, one conversation at a time.

    uv run python -m demo.run [--pilot] [--only N] [--reset] [--turns 12]

First the family, the Box folder, family.md and questions.md exist (the queued question "@Walt Ask about the
first car he owned" is in the database before the first call). Then for each of the five conversations, in
order: skip it when it is already ingested; otherwise simulate it (the persona talks to Ibid's real brain, which
by now recalls the earlier conversations' stories), save the transcript, ingest it, and run the demo family's
jobs (research, chapters) before the next one starts. A last drain builds the book. Stop the worker first
(`sprite-env services stop worker`): this process runs the queue itself and refuses to start next to a running job.

Cost: a full run is estimated at about $1.70 (pessimistic, unmeasured rates in demo/cost.py), so the default cap
IBID_DEMO_MAX_USD is $2.00; the run refuses to start when its estimate is over the cap. --pilot runs conversation
1 only and prints the estimate next to the usage it observed (Ollama tokens, gateway calls by provider), so the
rates can be corrected from evidence before the full run.
"""

import argparse
import asyncio
import json
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from demo import cost, personas, seed, simulate
from demo.personas import Hallorans
from ibid import jobs
from ibid.context import Ctx
from ibid.gateway import current_family
from ibid.pipeline import ingest

SimulateFn = Callable[..., Awaitable[dict[str, Any]]]


async def run(
    ctx: Ctx,
    sheet: Hallorans,
    transcripts: Path = personas.TRANSCRIPTS_DIR,
    only: int | None = None,
    pilot: bool = False,
    do_reset: bool = False,
    turns: int = 12,
    simulate_fn: SimulateFn = simulate.simulate,
    cap_s: float = seed.DRAIN_CAP_S,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    say: Callable[[str], None] = print,
) -> seed.Summary:
    steps = list(enumerate(sheet.plan, start=1))
    if pilot:
        only = 1
    if only is not None:
        if not 1 <= only <= len(steps):
            raise seed.SeedError(f"--only must be between 1 and {len(steps)}")
        steps = [steps[only - 1]]
    todo = [(n, s) for n, s in steps if do_reset or not seed.is_ingested(ctx.conn, Path(s.file).stem)]
    estimate = len(todo) * (cost.simulate_estimate(turns) + cost.seed_estimate(1))
    before = _usage(ctx)
    cost.guard(estimate * (cost.simulate_estimate(turns) + cost.seed_estimate(1)), "the demo run")
    seed.ensure_idle(ctx.conn)
    family_id = seed.ensure_family(ctx.conn, sheet)[0]
    marker = current_family.set(family_id)
    try:
        family_id, ids = await seed.prepare(ctx, sheet, do_reset, say)
        for n, step in steps:
            ref = Path(step.file).stem
            if seed.is_ingested(ctx.conn, ref):
                say(f"{n}. {step.file}: already ingested, skipped")
                continue
            path = transcripts / step.file
            if path.is_file():
                saved = seed.read_transcript(path, step)
                say(f"{n}. {step.file}: using the saved transcript")
            else:
                say(f"{n}. {step.file}: simulating {step.narrator}/{step.topic} ({turns} turns)")
                result = await simulate_fn(ctx, sheet, step.narrator, step.topic, turns, step.started_at)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
                saved = seed.read_transcript(path, step)
            call_id = await ingest.ingest_transcript(
                ctx, saved.turns, ids[step.narrator], saved.started_at, saved.ref
            )
            say(f"{n}. ingested as call {call_id}")
            await seed.drain(ctx, family_id, cap_s, now, sleep)
        jobs.enqueue(ctx.conn, jobs.BOXSYNC, {"family_id": family_id}, dedupe_key=f"boxsync:{family_id}")
        drained = await seed.drain(ctx, family_id, cap_s, now, sleep)
    finally:
        current_family.reset(marker)
    if pilot:
        for line in _pilot_report(ctx, estimate, before):
            say(line)
    summary = await seed.summarise(ctx, family_id, drained)
    for line in summary.lines():
        say(line)
    return summary


def _usage(ctx: Ctx) -> dict[str, int]:
    usage = getattr(ctx.ollama, "usage", None)
    out = {k: int(v) for k, v in usage.items()} if isinstance(usage, dict) else {}
    out["gateway_rows"] = int(ctx.conn.execute("SELECT COALESCE(MAX(id), 0) FROM gateway_log").fetchone()[0])
    return out


def _pilot_report(ctx: Ctx, estimate: float, before: dict[str, int]) -> list[str]:
    after = _usage(ctx)
    rows = ctx.conn.execute(
        "SELECT provider, COUNT(*) FROM gateway_log WHERE id > ? GROUP BY provider ORDER BY provider",
        (before["gateway_rows"],),
    ).fetchall()
    calls = ", ".join(f"{r[0]} {r[1]}" for r in rows) or "none logged"
    tokens = (
        f"Ollama {after.get('calls', 0) - before.get('calls', 0)} calls, "
        f"{after.get('prompt_tokens', 0) - before.get('prompt_tokens', 0)} prompt + "
        f"{after.get('completion_tokens', 0) - before.get('completion_tokens', 0)} completion tokens"
        if "calls" in after
        else "Ollama usage not available"
    )
    return [
        f"pilot: estimated ${estimate:.2f} for this conversation (rates in demo/cost.py, unmeasured)",
        f"pilot: observed {tokens}; gateway calls: {calls}",
        "pilot: multiply by 5 for the full run; change a rate in demo/cost.py only with these figures cited",
    ]


def _args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="demo.run", description=__doc__)
    p.add_argument("--pilot", action="store_true", help="run conversation 1 only and report estimate vs usage")
    p.add_argument("--only", type=int, default=None, help="run only conversation N (1-5)")
    p.add_argument("--reset", action="store_true", help="delete the demo family's database rows first")
    p.add_argument("--turns", type=int, default=12)
    p.add_argument("--transcripts", type=Path, default=personas.TRANSCRIPTS_DIR)
    return p.parse_args(argv)


async def amain(args: argparse.Namespace) -> int:
    from demo.runtime import live_ctx

    sheet = personas.load()
    async with live_ctx() as ctx:
        await run(ctx, sheet, args.transcripts, args.only, args.pilot, args.reset, args.turns)
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return asyncio.run(amain(_args(argv)))
    except (personas.PersonaError, seed.SeedError, simulate.SimulationError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
