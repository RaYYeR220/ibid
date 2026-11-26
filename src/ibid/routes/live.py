"""Server-Sent Events of one in-progress guest call: its turns and the steering decisions made for it."""

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator

from fastapi import APIRouter, Request, Response
from fastapi.responses import StreamingResponse

from ibid.routes import error
from ibid.voice.broadcast import Event, TooManySubscribers, broadcaster

router = APIRouter()
HEARTBEAT_S = 15.0
MAX_OPEN_S = 30 * 60.0
_REF = re.compile(r"^[0-9a-f]{64}$")
HEADERS = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}


def frame(event: Event) -> str:
    return f"event: {event.get('type', 'message')}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"


async def stream(ref: str) -> AsyncIterator[str]:
    try:
        queue = broadcaster.subscribe(ref)
    except TooManySubscribers:
        yield frame({"type": "end", "reason": "too many viewers"})
        return
    started = time.monotonic()
    try:
        yield ": open\n\n"
        for event in broadcaster.history(ref):
            yield frame(event)
        while True:
            left = MAX_OPEN_S - (time.monotonic() - started)
            if left <= 0:
                yield frame({"type": "end", "reason": "time limit"})
                return
            try:
                yield frame(await asyncio.wait_for(queue.get(), min(HEARTBEAT_S, left)))
            except TimeoutError:
                yield ": heartbeat\n\n"
    finally:
        broadcaster.unsubscribe(ref, queue)


@router.get("/api/calls/live")
async def live(request: Request, ref: str = "") -> Response:
    if not _REF.match(ref):
        return error(400, "ref must be the 64-character hex ref of a call")
    if not broadcaster.is_registered(ref):
        return error(404, "no such live call")
    if not broadcaster.has_room(ref):
        return error(429, "too many viewers on this call right now")
    return StreamingResponse(stream(ref), media_type="text/event-stream", headers=HEADERS)
