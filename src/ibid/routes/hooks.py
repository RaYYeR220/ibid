"""Calls from outside into Ibid: the hourly waker and ElevenLabs' conversation-initiation webhook."""

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from ibid import calltoken, dbwriter, schedule
from ibid.routes import NO_STORE, authorized, ctx_of, error, json_object, unauthorized
from ibid.voice import calls

router = APIRouter()


def webhook_secret(init_secret: str) -> str:
    return calltoken.derive_key(init_secret, calltoken.WEBHOOK_LABEL)


@router.post("/hooks/wake")
async def wake(request: Request) -> Response:
    """The Fly Machine waker, hourly. Only queues jobs (calls due, Box syncs, a conversation poll); the
    worker runs them, never this web process."""
    ctx = ctx_of(request)
    if not authorized(request, ctx.secrets.wake):
        return unauthorized()
    now = ctx.clock()
    report = await dbwriter.write(ctx.writer, ctx.conn, lambda conn: schedule.wake(conn, now))
    body = {"outbound": len(report.outbound), "boxsync": len(report.boxsync), "poll": report.poll}
    return JSONResponse(body, status_code=202, headers=NO_STORE)


@router.post("/hooks/el-init")
async def el_init(request: Request) -> Response:
    """ElevenLabs asks who is calling before it connects an inbound phone call. Authenticated with the
    webhook subkey of the init secret (GET /api/setup/el-init-secret), sent by ElevenLabs as a
    workspace-secret header; the init secret itself never leaves the Sprite. Reads only, never a 500."""
    ctx = ctx_of(request)
    if not authorized(request, webhook_secret(ctx.secrets.init)):
        return unauthorized()
    body = await json_object(request)
    if body is None:
        return error(400, "expected a JSON object")
    return JSONResponse(calls.init_response(ctx, calls.InitRequest.parse(body)), headers=NO_STORE)
