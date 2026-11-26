"""Browser calls for the public demo: a signed ElevenLabs URL and a guest token, rate limited."""

import logging

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from ibid import db
from ibid.gateway import GatewayError
from ibid.routes import NO_STORE, ctx_of, error
from ibid.voice import calls

log = logging.getLogger(__name__)

router = APIRouter()
RETRY_AFTER_S = 60


def client_ip(request: Request) -> str:
    """The caller's address: Fly's edge header, else the address the last proxy saw, else the socket peer."""
    fly = (request.headers.get("fly-client-ip") or "").strip()
    if fly:
        return fly
    forwarded = [p.strip() for p in (request.headers.get("x-forwarded-for") or "").split(",") if p.strip()]
    if forwarded:
        return forwarded[-1]
    return request.client.host if request.client else "unknown"


@router.get("/api/call/session")
async def session(request: Request) -> Response:
    """No auth: this is the judges' path. Guests only ever reach the public demo family."""
    ctx = ctx_of(request)
    limiter: calls.SessionLimiter = request.app.state.session_limiter
    if not limiter.allow(client_ip(request)):
        return JSONResponse(
            {"error": "too many calls right now, try again in a minute"},
            status_code=429,
            headers={**NO_STORE, "Retry-After": str(RETRY_AFTER_S)},
        )
    if calls.public_family_id(ctx.conn) is None:
        return error(404, "there is no public demo family")
    agent_id = db.kv_get(ctx.conn, calls.AGENT_KEY)
    if not agent_id:
        return error(503, "the voice agent is not set up yet")
    try:
        body = await calls.browser_session(ctx, agent_id)
    except GatewayError as exc:
        log.warning("signed url failed: %s %s", exc.provider, exc.status)
        return error(502, "could not open a voice session")
    return JSONResponse(body, headers=NO_STORE)
