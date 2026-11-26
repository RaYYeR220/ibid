import asyncio
import json
import logging
import sqlite3
import time
from collections.abc import AsyncGenerator, AsyncIterator, Coroutine
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict

from ibid import db, jobs
from ibid.context import Ctx
from ibid.gateway import current_family
from ibid.voice import context, steer
from ibid.voice.broadcast import broadcaster
from ibid.voice.context import Caller, Queued, Recalled, TurnContext
from ibid.worker import ACTIVITY_KEY as ACTIVITY_KEY

log = logging.getLogger(__name__)

BUFFER_PHRASE = "Mm, let me think... "
APOLOGY = "Sorry — could you say that again?"
BUDGET_S = 0.6
CONTEXT_TIMEOUT_S = 3.0
FIRST_TOKEN_S = 8.0
CHUNK_GAP_S = 10.0
DEAD_AIR_S = 1.5
DONE = "data: [DONE]\n\n"

_steers: dict[str, asyncio.Task[Any]] = {}
_background: set[asyncio.Task[Any]] = set()


class UpstreamFailed(Exception):
    """The model stalled or answered with an error instead of a reply."""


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


def is_public_guest(caller: Caller) -> bool:
    """Only guests of the public demo family are ever shown on the live call view."""
    return caller.mode == "guest" and caller.ref is not None and caller.family is not None and caller.family.public


def _publish_turn(caller: Caller, role: str, text: str) -> None:
    if caller.ref is not None and text.strip() and is_public_guest(caller):
        broadcaster.publish(caller.ref, {"type": "turn", "role": role, "text": text.strip()})


def _mark_activity(ctx: Ctx) -> None:
    """Tell the worker a call is live. Queued on the writer thread, so a locked database costs the call nothing."""
    value = str(int(ctx.clock().timestamp()))

    def write(conn: sqlite3.Connection) -> None:
        db.kv_set(conn, ACTIVITY_KEY, value)

    if ctx.writer is not None:
        ctx.writer.submit(write)
        return
    try:
        write(ctx.conn)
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


async def _upstream(
    ctx: Ctx,
    messages: list[dict[str, Any]],
    model: str,
    tools: list[dict[str, Any]] | None,
    dead_air_at: float | None,
) -> AsyncGenerator[dict[str, Any] | str, None]:
    """Model chunks with bounded silence: FIRST_TOKEN_S for the first, CHUNK_GAP_S between the rest.

    If no content has arrived by dead_air_at (a perf_counter time), BUFFER_PHRASE is yielded once (as a str)
    and the wait goes on. A stall or an error chunk raises UpstreamFailed; the upstream stream is always
    closed. The pending read runs as a task so the buffer phrase does not cancel it."""
    stream = ctx.ollama.stream_chat(messages, model, tools)
    deadline = time.perf_counter() + FIRST_TOKEN_S
    first, heard = True, False
    try:
        while True:
            pending = asyncio.ensure_future(anext(stream))
            try:
                while True:
                    now = time.perf_counter()
                    limit = deadline - now if first else CHUNK_GAP_S
                    wait = limit
                    if dead_air_at is not None and not heard:
                        wait = min(limit, dead_air_at - now)
                    done, _ = await asyncio.wait({pending}, timeout=max(wait, 0.0))
                    if done:
                        break
                    if dead_air_at is not None and not heard and time.perf_counter() >= dead_air_at:
                        dead_air_at = None
                        yield BUFFER_PHRASE
                        continue
                    raise UpstreamFailed(f"no model output for {(FIRST_TOKEN_S if first else CHUNK_GAP_S):.1f} s")
            except BaseException:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                raise
            try:
                chunk = pending.result()
            except StopAsyncIteration:
                return
            if isinstance(chunk, dict) and "error" in chunk and not chunk.get("choices"):
                raise UpstreamFailed(f"model error: {str(chunk['error'])[:200]}")
            first = False
            heard = heard or bool(_content(chunk))
            yield chunk
    finally:
        close = getattr(stream, "aclose", None)
        if close is not None:
            await close()


async def reply(ctx: Ctx, req: ChatRequest) -> AsyncIterator[str]:
    """SSE lines for one turn. Always ends with [DONE]; a failure becomes a short apology, never an error.

    A buffer phrase ("... ") fills silence once: when the context takes longer than BUDGET_S, or when no
    words have gone out DEAD_AIR_S after the request arrived. Nothing here writes to SQLite on the event
    loop, and the after-turn work is scheduled once [DONE] is out, even if the stream is closed there."""
    opened = time.perf_counter()
    model = ctx.settings.models.brain
    created = int(ctx.clock().timestamp())
    turn: TurnContext | None = None
    reply_text: list[str] = []
    try:
        _mark_activity(ctx)
        caller = context.resolve(ctx, parse_markers(req.messages).token)
        # Only a verified narrator token or a valid guest token (both carry a ref) names a family.
        current_family.set(caller.family.id if caller.ref is not None and caller.family is not None else None)
        heard = context.spoken_turns(req.messages)
        if heard and heard[-1][0] == "user":
            _publish_turn(caller, "user", heard[-1][1])
        started = time.perf_counter()
        building = asyncio.ensure_future(context.build(ctx, caller, req.messages))
        buffered = False
        try:
            done, _ = await asyncio.wait({building}, timeout=BUDGET_S)
            if not done:
                buffered = True
                yield sse(text_chunk(BUFFER_PHRASE, model, created))
            turn = await _settle(building, caller, started)
        finally:
            if not building.done():
                building.cancel()
        upstream = _upstream(
            ctx, forwarded(req.messages, turn.message), model, req.tools or None,
            None if buffered else opened + DEAD_AIR_S,
        )
        async with aclosing(upstream) as chunks:
            async for chunk in chunks:
                if isinstance(chunk, str):
                    yield sse(text_chunk(chunk, model, created))
                    continue
                reply_text.append(_content(chunk))
                yield sse(chunk)
    except UpstreamFailed as exc:
        log.warning("brain reply cut short: %s", exc)
        yield sse(text_chunk(APOLOGY, model, created, "stop"))
    except Exception:
        log.exception("brain reply failed")
        yield sse(text_chunk(APOLOGY, model, created, "stop"))
    if turn is not None:
        _publish_turn(turn.caller, "assistant", "".join(reply_text))
    try:
        yield DONE
    finally:
        if turn is not None:
            _spawn(_after_turn(ctx, turn, req.messages, "".join(reply_text)))


def _spawn(work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any] | None:
    try:
        task = asyncio.get_running_loop().create_task(work)
    except RuntimeError:
        work.close()
        log.warning("no running loop; after-turn work dropped")
        return None
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


async def _after_turn(ctx: Ctx, turn: TurnContext, messages: list[dict[str, Any]], reply_text: str) -> None:
    """Asked-question marks and the next steer. A guest without a token keeps no state, and an identity call
    (first call to an unconfirmed number) is never steered, so nothing runs for either."""
    ref = turn.caller.ref
    if ref is None or context.identity_pending(turn.caller):
        return
    asked: set[int] = set()
    try:
        asked = await context.mark_asked(ctx, ref, turn.queued, reply_text)
        await context.drop_spoken_suggestion(ctx, ref, turn.steer, reply_text)
    except Exception as exc:
        log.warning("could not record asked questions: %s", jobs.describe(exc))
    try:
        if messages and messages[-1].get("role") == "user":
            remaining = [q for q in turn.queued if not set(q.ids) & asked]
            schedule_steer(ctx, turn.caller, messages, remaining, turn.recall[0] if turn.recall else None)
    except Exception:
        log.exception("could not schedule steering")


def schedule_steer(
    ctx: Ctx, caller: Caller, messages: list[dict[str, Any]], queued: list[Queued], best: Recalled | None
) -> asyncio.Task[Any] | None:
    """One steer in flight per call; a turn that arrives meanwhile is covered by the next one."""
    ref = caller.ref
    if ref is None:
        return None
    loop = asyncio.get_running_loop()
    running = _steers.get(ref)
    if running is not None and not running.done() and running.get_loop() is loop:
        return None
    task = loop.create_task(steer.run(ctx, caller, messages, queued, best))
    _steers[ref] = task

    def forget(done: asyncio.Task[Any]) -> None:
        if _steers.get(ref) is done:
            del _steers[ref]

    task.add_done_callback(forget)
    return task


async def drain(ctx: Ctx | None = None) -> None:
    """Wait for after-turn work and steers started on this loop, then for queued writes."""
    loop = asyncio.get_running_loop()
    while True:
        tasks = [t for t in (*_background, *_steers.values()) if t.get_loop() is loop and not t.done()]
        if not tasks:
            break
        await asyncio.gather(*tasks, return_exceptions=True)
    if ctx is not None and ctx.writer is not None:
        await ctx.writer.flush()


def cancel_background() -> None:
    for task in [*_background, *_steers.values()]:
        task.cancel()
