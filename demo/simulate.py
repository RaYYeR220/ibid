"""One simulated conversation: a persona (an Ollama model playing a Halloran) talks to Ibid's real brain.

    uv run python -m demo.simulate --narrator walt --topic flood --turns 12 --out demo/transcripts/01-walt-flood.json

The brain runs in-process in text mode with a narrator token Ibid signed, so recall, queued family questions and
steering work as on a real call. The topic hint goes to the persona only, never to Ibid. The result is labelled
simulated: nothing here is a real person's voice.
"""

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from demo import cost, personas
from demo.family import ensure_family
from demo.personas import Hallorans
from ibid import calltoken
from ibid.context import Ctx
from ibid.voice import agentcfg, brain

LABEL = "simulated narrator"
MAX_PERSONA_WORDS = 90
NARRATOR_WPS = 2.4
IBID_WPS = 2.7
PAUSE_S = 1.5


class SimulationError(RuntimeError):
    pass


def system_message(token: str) -> str:
    """The agent's system prompt as ElevenLabs would send it, with the call token filled in."""
    return agentcfg.SYSTEM_PROMPT.replace("{{verify_name}}", "0").replace("{{ibid_call}}", token)


def _delta_text(line: str) -> str:
    if not line.startswith("data: ") or line.strip() == "data: [DONE]":
        return ""
    try:
        chunk = json.loads(line[len("data: "):])
    except ValueError:
        return ""
    choices = chunk.get("choices") if isinstance(chunk, dict) else None
    if not choices:
        return ""
    delta = choices[0].get("delta") or {}
    return str(delta.get("content") or "")


async def ibid_turn(ctx: Ctx, messages: list[dict[str, Any]]) -> str:
    """Ibid's reply to the conversation so far, from the real brain in text mode."""
    req = brain.ChatRequest(messages=messages, stream=True)
    parts: list[str] = []
    async for event in brain.reply(ctx, req):
        for line in event.splitlines():
            parts.append(_delta_text(line))
    text = "".join(parts).strip()
    if text.startswith(brain.BUFFER_PHRASE.strip()):
        text = text[len(brain.BUFFER_PHRASE.strip()):].strip()
    await brain.drain(ctx)  # asked-question marks and the next steer land before the next turn, as in a pause
    if not text or text == brain.APOLOGY:
        raise SimulationError("the brain gave no usable reply (it fell back to its apology)")
    return text


def _trim(text: str) -> str:
    """At most MAX_PERSONA_WORDS words, cut back to the end of a sentence."""
    words = text.split()
    if len(words) <= MAX_PERSONA_WORDS:
        return text.strip()
    cut = " ".join(words[:MAX_PERSONA_WORDS])
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "), cut.rfind("..."))
    return (cut[: end + 1] if end > 40 else cut).strip()


async def persona_turn(ctx: Ctx, system: str, heard: list[tuple[str, str]], model: str) -> str:
    """The persona's next line. heard is the call so far as (role, text), role 'agent' for Ibid."""
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for role, text in heard:
        messages.append({"role": "user" if role == "agent" else "assistant", "content": text})
    text = _trim(await ctx.ollama.chat(messages, model))
    if not text:
        raise SimulationError("the persona model returned nothing")
    return text


def _seconds(text: str, words_per_s: float) -> float:
    return len(text.split()) / words_per_s + PAUSE_S


async def simulate(
    ctx: Ctx,
    sheet: Hallorans,
    narrator_key: str,
    topic: str,
    turns: int,
    started_at: str,
    model: str | None = None,
) -> dict[str, Any]:
    """Run one conversation of `turns` narrator lines. Ibid opens; the last narrator line ends the transcript."""
    if turns < 1:
        raise SimulationError("turns must be at least 1")
    persona = sheet.narrator(narrator_key)
    _, ids = ensure_family(ctx.conn, sheet)
    now = int(ctx.clock().timestamp())
    token = calltoken.issue(calltoken.derive_key(ctx.secrets.init), ids[narrator_key], now)
    system = personas.system_prompt(sheet, persona, topic)
    chosen = model or ctx.settings.models.brain
    opening = agentcfg.opening("narrator", persona.name, sheet.family.name)

    transcript: list[dict[str, Any]] = [{"role": "agent", "text": opening, "t_s": 0.0}]
    brain_messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_message(token)},
        {"role": "assistant", "content": opening},
    ]
    t = _seconds(opening, IBID_WPS)
    for turn in range(turns):
        heard = [(m["role"], m["text"]) for m in transcript]
        said = await persona_turn(ctx, system, heard, chosen)
        transcript.append({"role": "user", "text": said, "t_s": round(t, 1)})
        brain_messages.append({"role": "user", "content": said})
        t += _seconds(said, NARRATOR_WPS)
        if turn == turns - 1:
            break
        reply = await ibid_turn(ctx, brain_messages)
        transcript.append({"role": "agent", "text": reply, "t_s": round(t, 1)})
        brain_messages.append({"role": "assistant", "content": reply})
        t += _seconds(reply, IBID_WPS)
    return {
        "simulated": True,
        "label": LABEL,
        "family_label": sheet.family.label,
        "narrator": narrator_key,
        "topic": topic,
        "started_at": started_at,
        "transcript": transcript,
    }


def _args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="demo.simulate", description=__doc__)
    p.add_argument("--narrator", required=True)
    p.add_argument("--topic", required=True)
    p.add_argument("--turns", type=int, default=12)
    p.add_argument("--out", type=Path, default=None)
    p.add_argument("--started-at", default=None)
    p.add_argument("--model", default=None, help="Ollama model for the persona (default: the brain model)")
    return p.parse_args(argv)


async def amain(args: argparse.Namespace) -> int:
    from demo.runtime import live_ctx

    sheet = personas.load()
    step = personas.plan_step(sheet, args.narrator, args.topic)
    out = args.out or personas.TRANSCRIPTS_DIR / (step.file if step else f"{args.narrator}-{args.topic}.json")
    started = args.started_at or (step.started_at if step else datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
    cost.guard(cost.simulate_estimate(args.turns), f"{args.narrator}/{args.topic}")
    async with live_ctx() as ctx:
        result = await simulate(ctx, sheet, args.narrator, args.topic, args.turns, started, args.model)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"wrote {out} ({sum(1 for t in result['transcript'] if t['role'] == 'user')} narrator turns)")
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return asyncio.run(amain(_args(argv)))
    except (personas.PersonaError, SimulationError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
