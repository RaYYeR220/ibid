"""Footnotes eval: does a method call a claim supported, contradicted or unverifiable?

    uv run python -m eval.footnotes.run [--limit N] [--pilot] [--out results/footnotes.json]

Methods: an Ollama model answering from memory, and Ibid (route.choose, then the live source lookup and
verify.check_claim). A source or provider failure is an "error" row, never a verdict."""

import argparse
import asyncio
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from eval import common, metrics
from eval.common import CostMeter
from ibid.config import Thresholds
from ibid.models import Claim
from ibid.pipeline import route, verify
from ibid.sources import LOOKUPS, SourceDeps

DATASET = Path(__file__).with_name("dataset.jsonl")
DEFAULT_OUT = Path("results/footnotes.json")
IBID_VERDICT = {"supports": "supports", "contradicts": "contradicts", "context": "unverifiable"}


class MemoryOut(BaseModel):
    verdict: Literal["supports", "contradicts", "unverifiable"]


@dataclass
class FootnoteDeps:
    ollama: Any
    jev: Any
    source_deps: SourceDeps
    model: str


def memory_messages(row: dict[str, Any]) -> list[dict[str, Any]]:
    where = f" Place: {row['where']}." if row.get("where") else ""
    return [
        {
            "role": "system",
            "content": "You check a family member's remembered claim against what you know of the public record. "
            "Answer supports if the record agrees with the claim, contradicts only if the record clearly says "
            "something incompatible, unverifiable if you cannot tell.",
        },
        {"role": "user", "content": f"Claim: {row['claim']}\nWhen: {row['when']}.{where}"},
    ]


def to_claim(row: dict[str, Any], idx: int) -> Claim:
    # kind stays None: the dataset's label is ground truth about the claim, not an input of the pipeline
    return Claim(
        id=idx,
        story_id=0,
        text=row["claim"],
        kind=None,
        when_text=row.get("when"),
        where_text=row.get("where"),
    )


async def ibid_verdict(
    row: dict[str, Any], deps: FootnoteDeps, meter: CostMeter, thresholds: Thresholds, idx: int
) -> dict[str, Any]:
    claim = to_claim(row, idx)
    subject = ("eval", idx)
    meter.charge("jev", common.RATES["jev_call"])
    routed = await route.choose(deps.jev, thresholds, claim, subject)
    out: dict[str, Any] = {
        "route": routed.label,
        "route_confidence": routed.confidence,
        "acted": False,
        "found": 0,
        "draft": None,
        "verdict": "unverifiable",
    }
    if not routed.act or routed.label not in LOOKUPS:
        return out
    out["acted"] = True
    if routed.label in common.PAID_LOOKUPS:
        meter.charge("apify", common.RATES["apify_run"])
    meter.charge("jev", common.RATES["jev_call"] * 2)
    found, draft = await verify.check_claim(
        deps.jev, thresholds, claim, routed.label, deps.source_deps, subject
    )
    out["found"] = len(found)
    if draft is not None:
        out["draft"] = draft.verdict
        out["verdict"] = IBID_VERDICT[draft.verdict]
    return out


async def score_item(
    row: dict[str, Any], deps: FootnoteDeps, meter: CostMeter, thresholds: Thresholds, idx: int
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": row["id"],
        "kind": row["kind"],
        "truth": row["truth"],
        "llm_memory": None,
        "ibid": None,
        "ibid_detail": None,
        "errors": {},
    }
    errors: dict[str, Any] = item["errors"]
    try:
        messages = memory_messages(row)
        meter.llm(" ".join(m["content"] for m in messages), reply_tokens=20)
        out = await deps.ollama.chat_json(messages, deps.model, MemoryOut)
        item["llm_memory"] = out.verdict
    except common.ERRORS as exc:
        errors["llm_memory"] = common.describe_error(exc)
    try:
        detail = await ibid_verdict(row, deps, meter, thresholds, idx)
        item["ibid"] = detail["verdict"]
        item["ibid_detail"] = detail
    except common.ERRORS as exc:
        errors["ibid"] = common.describe_error(exc)
    return item


def summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
    methods: dict[str, Any] = {}
    for method in ("llm_memory", "ibid"):
        scored = [i for i in items if i[method] is not None]
        res = metrics.footnote_metrics([(i["truth"], i[method]) for i in scored])
        res["per_kind"] = metrics.per_kind([(i["kind"], i["truth"], i[method]) for i in scored])
        res["errors"] = [
            {"id": i["id"], "kind": i["kind"], "error": i["errors"][method]} for i in items if method in i["errors"]
        ]
        res["n_errors"] = len(res["errors"])
        methods[method] = res
    both = [i for i in items if i["llm_memory"] is not None and i["ibid"] is not None]
    methods["common"] = {
        "n": len(both),
        "ibid_false_contradicts_n": metrics.footnote_metrics([(i["truth"], i["ibid"]) for i in both])["false_contradicts_n"],
        "llm_memory_false_contradicts_n": metrics.footnote_metrics(
            [(i["truth"], i["llm_memory"]) for i in both]
        )["false_contradicts_n"],
    }
    routed = [i["ibid_detail"] for i in items if i["ibid_detail"]]
    methods["ibid"]["unrouted"] = sum(1 for d in routed if not d["acted"])
    methods["ibid"]["context_footnotes"] = sum(1 for d in routed if d["draft"] == "context")
    return methods


async def run_footnotes(
    rows: list[dict[str, Any]],
    deps: FootnoteDeps,
    meter: CostMeter,
    thresholds: Thresholds,
    *,
    n_dataset: int | None = None,
    limit: int | None = None,
    pilot: bool = False,
    out: Path | None = None,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    partial = False
    aborted: str | None = None
    fatal: BaseException | None = None
    try:
        for idx, row in enumerate(rows):
            if meter.over():
                partial = True
                break
            items.append(await score_item(row, deps, meter, thresholds, idx))
            meter.end_item(row["kind"])
    except BaseException as exc:  # paid work done so far is written out whatever happened
        aborted = common.reason(exc)
        partial = True
        if not isinstance(exc, Exception):
            fatal = exc
    result = {
        "n": len(items),
        "n_dataset": n_dataset if n_dataset is not None else len(rows),
        "limit": limit,
        "pilot": pilot,
        "partial": partial,
        "aborted": aborted,
        "generated_at": common.now_iso(),
        **(meta or {}),
        "models": {"llm_memory": deps.model, "jev": getattr(deps.jev, "model", "jev-latest")},
        "thresholds": {
            "route_confidence": thresholds.route_confidence,
            "verdict_supports": thresholds.verdict_supports,
            "verdict_contradicts": thresholds.verdict_contradicts,
        },
        "cost": meter.report(),
        "methods": summarize(items),
        "per_item": items,
    }
    if out is not None:
        common.write_json(out, result)
    if fatal is not None:
        raise fatal
    return result


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Footnotes eval")
    p.add_argument("--limit", type=int, default=None, help="first N claims only")
    p.add_argument("--pilot", action="store_true", help="3 claims of different kinds, print the estimated full-run cost")
    p.add_argument("--out", type=Path, default=None)
    return p.parse_args(argv)


async def amain(args: argparse.Namespace) -> int:
    all_rows = common.load_rows(DATASET)
    total = len(all_rows)
    counts = dict(Counter(r["kind"] for r in all_rows))
    rows = all_rows
    if args.pilot:
        rows = common.pilot_rows(rows, common.PILOT_ITEMS, lambda r: r["kind"])
    elif args.limit is not None:
        rows = rows[: args.limit]
    out = args.out or common.default_out("footnotes", args)
    ledger = common.Ledger.load(common.BUDGET_FILE, common.cap_from_env(), common.run_id_from_env())
    try:
        common.preflight(ledger, Path("results/scratch-pilot-footnotes.json"), full_run=not args.pilot and args.limit is None)
    except common.BudgetError as exc:
        print(f"refusing to start: {exc}", file=sys.stderr)
        return 2
    try:
        info = common.begin_run(
            common.RUN_LOG, "footnotes", ledger.run_id, "pilot" if args.pilot else ("limit" if args.limit is not None else "full"), ledger.cap_usd, ledger.remaining()
        )
    except common.RerunError as exc:
        print(f"refusing to start: {exc}", file=sys.stderr)
        return 2
    meter = CostMeter(cap_usd=ledger.remaining(), configured_cap=ledger.cap_usd)
    result: dict[str, Any] = {"partial": True, "aborted": "interrupted", "n": None}
    try:
        async with common.live_ctx() as ctx:
            deps = FootnoteDeps(ctx.ollama, ctx.jev, ctx.source_deps, ctx.settings.models.extract)
            result = await run_footnotes(
                rows, deps, meter, ctx.thresholds, n_dataset=total, limit=args.limit, pilot=args.pilot, out=out, meta=info.meta()
            )
    finally:
        ledger.add("footnotes", meter.spent)
        common.finish_run(common.RUN_LOG, info, result, meter.spent)
    if args.pilot:
        est = meter.estimate_full(counts)
        result["estimated_full_run_usd"] = round(est, 4)
        common.write_json(out, result)
        print(f"pilot: {result['n']} claims, spent ~${meter.spent:.4f}, estimated full run ({total} claims) ~${est:.2f}")
    errs = sum(len(i["errors"]) for i in result["per_item"])
    print(f"wrote {out} (n={result['n']}, partial={result['partial']}, method errors={errs}, cost ~${meter.spent:.4f})")
    return 1 if result["aborted"] else 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(amain(parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
