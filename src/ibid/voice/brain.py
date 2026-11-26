import asyncio
import json
import logging
import sqlite3
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict

from ibid import db, jobs
from ibid.context import Ctx
from ibid.voice import context, steer
from ibid.voice.context import Caller, Queued, Recalled, TurnContext
from ibid.worker import ACTIVITY_KEY as ACTIVITY_KEY

log = logging.getLogger(__name__)

BUFFER_PHRASE = "Mm, let me think... "
APOLOGY = "Sorry — could you say that again?"
BUDGET_S = 0.6
CONTEXT_TIMEOUT_S = 3.0
DONE = "data: [DONE]\n\n"

_steers: dict[str, asyncio.Task[Any]] = {}


@dataclass(frozen=True)
class Markers:
    token: str | None


class ChatRequest(BaseModel):
    """The OpenAI Chat Completions body ElevenLabs sends; unknown fields are accepted and not forwarded."""

    model_config = ConfigDict(extra="allow")

    messages: list[dict[str, Any]]
    model: str | None = None
    tools: list[dict[str, Any]] | None = None
    stream: bool = True


def parse_markers(messages: list[dict[str, Any]]) -> Markers:
    """The signed call token from the agent's own system prompt (the first system message) only."""
    return Markers(context.token_marker(messages))


def sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def text_chunk(text: str, model: str, created: int, finish_reason: str | None = None) -> dict[str, Any]:
    return {
        "id": "chatcmpl-ibid",
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": finish_reason}],
    }


def _content(chunk: Any) -> str:
    try:
        delta = chunk["choices"][0].get("delta") or {}
    except (KeyError, IndexError, TypeError, AttributeError):
        return ""
    content = delta.get("content") if isinstance(delta, dict) else None
    return content if isinstance(content, str) else ""


def forwarded(messages: list[dict[str, Any]], note: str) -> list[dict[str, Any]]:
    """The conversation for the model: the agent's prompt first (token marker removed), then Ibid's notes."""
    out = [
        {**m, "content": context.MARKER.sub("", context.text_of(m.get("content")))} if m.get("role") == "system" else m
        for m in messages
    ]
    ours = {"role": "system", "content": note}
    if out and out[0].get("role") == "system":
        return [out[0], ours, *out[1:]]
    return [ours, *out]


def _mark_activity(ctx: Ctx) -> None:
    try:
        db.kv_set(ctx.conn, ACTIVITY_KEY, str(int(ctx.clock().timestamp())))
    except sqlite3.Error as exc:
        log.warning("could not record brain activity: %s", exc)


async def _settle(building: "asyncio.Future[TurnContext]", caller: Caller, started: float) -> TurnContext:
    try:
        turn = await asyncio.wait_for(building, max(CONTEXT_TIMEOUT_S - (time.perf_counter() - started), 0.0))
    except Exception as exc:
        log.warning("turn context unavailable: %s", jobs.describe(exc))
        turn = TurnContext(caller, [], [], None, context.render(caller, [], [], None))
    log.info("brain context (%s) in %.0f ms", caller.mode, (time.perf_counter() - started) * 1000)
    return turn


async def reply(ctx: Ctx, req: ChatRequest) -> AsyncIterator[str]:
    """SSE lines for one turn. Always ends with [DONE]; a failure becomes a short apology, never an error."""
    model = ctx.settings.models.brain
    created = int(ctx.clock().timestamp())
    turn: TurnContext | None = None
    reply_text: list[str] = []
    try:
        _mark_activity(ctx)
        caller = context.resolve(ctx, parse_markers(req.messages).token, req.messages)
        started = time.perf_counter()
        building = asyncio.ensure_future(context.build(ctx, caller, req.messages))
        try:
            done, _ = await asyncio.wait({building}, timeout=BUDGET_S)
            if not done:
                yield sse(text_chunk(BUFFER_PHRASE, model, created))
            turn = await _settle(building, caller, started)
        finally:
            if not building.done():
                building.cancel()
        async for chunk in ctx.ollama.stream_chat(forwarded(req.messages, turn.message), model, req.tools or None):
            reply_text.append(_content(chunk))
            yield sse(chunk)
    except Exception:
        log.exception("brain reply failed")
        yield sse(text_chunk(APOLOGY, model, created, "stop"))
    if turn is not None:
        try:
            _after_turn(ctx, turn, req.messages, "".join(reply_text))
        except Exception:
            log.exception("after-turn bookkeeping failed")
    yield DONE


def _after_turn(ctx: Ctx, turn: TurnContext, messages: list[dict[str, Any]], reply_text: str) -> None:
    ref = turn.caller.ref
    asked: set[int] = set()
    try:
        asked = context.mark_asked(ctx.conn, ref, turn.queued, reply_text)
        context.drop_spoken_suggestion(ctx.conn, ref, turn.steer, reply_text)
    except Exception as exc:
        log.warning("could not record asked questions: %s", jobs.describe(exc))
    if messages and messages[-1].get("role") == "user":
        remaining = [q for q in turn.queued if not set(q.ids) & asked]
        schedule_steer(ctx, turn.caller, messages, remaining, turn.recall[0] if turn.recall else None)


def schedule_steer(
    ctx: Ctx, caller: Caller, messages: list[dict[str, Any]], queued: list[Queued], best: Recalled | None
) -> asyncio.Task[Any] | None:
    """One steer in flight per call; a turn that arrives meanwhile is covered by the next one."""
    loop = asyncio.get_running_loop()
    running = _steers.get(caller.ref)
    if running is not None and not running.done() and running.get_loop() is loop:
        return None
    task = loop.create_task(steer.run(ctx, caller, messages, queued, best))
    _steers[caller.ref] = task

    def forget(done: asyncio.Task[Any], ref: str = caller.ref) -> None:
        if _steers.get(ref) is done:
            del _steers[ref]

    task.add_done_callback(forget)
    return task


async def drain_steers() -> None:
    loop = asyncio.get_running_loop()
    while True:
        tasks = [t for t in _steers.values() if t.get_loop() is loop and not t.done()]
        if not tasks:
            return
        await asyncio.gather(*tasks, return_exceptions=True)


def cancel_steers() -> None:
    for task in list(_steers.values()):
        task.cancel()
