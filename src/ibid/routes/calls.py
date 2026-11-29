"""Browser calls for the public demo: a signed ElevenLabs URL and a guest token, rate limited."""

import logging

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from ibid import calltoken, db
from ibid.gateway import GatewayError
from ibid.routes import NO_STORE, ctx_of, error
from ibid.voice import calls
from ibid.voice.broadcast import broadcaster

log = logging.getLogger(__name__)

router = APIRouter()
RETRY_AFTER_S = 60


def client_ip(request: Request, trust_proxy: bool, header: str = "sprite-client-ip") -> str:
    """The socket peer; the proxy's client-IP header only when IBID_TRUST_PROXY_IP says the proxy in front of
    the Sprite sets it, and only the one header IBID_PROXY_IP_HEADER names (the Sprites proxy overwrites
    Sprite-Client-IP, Fly's edge Fly-Client-IP; a header the deployed proxy does not overwrite is the caller's
    to forge). X-Forwarded-For is never used: the proxy appends to what the client sent."""
    if trust_proxy and header:
        value = (request.headers.get(header) or "").strip()
        if value:
            return value
    return request.client.host if request.client else "unknown"


@router.get("/api/call/session")
async def session(request: Request) -> Response:
    """No auth: this is the public demo line. Guests only ever reach the guestbook family."""
    ctx = ctx_of(request)
    limiter: calls.SessionLimiter = request.app.state.session_limiter
    if not limiter.allow(client_ip(request, ctx.settings.trust_proxy_ip, ctx.settings.proxy_ip_header)):
        return JSONResponse(
            {"error": "too many calls right now, try again in a minute"},
            status_code=429,
            headers={**NO_STORE, "Retry-After": str(RETRY_AFTER_S)},
        )
    if calls.guestbook_family_id(ctx.conn) is None:
        return error(404, "there is no guestbook family for guest calls")
    agent_id = db.kv_get(ctx.conn, calls.AGENT_KEY)
    if not agent_id:
        return error(503, "the voice agent is not set up yet")
    try:
        body = await calls.browser_session(ctx, agent_id)
    except GatewayError as exc:
        log.warning("signed url failed: %s %s", exc.provider, exc.status)
        return error(502, "could not open a voice session")
    limiter.spend()
    token = body.get("dynamic_variables", {}).get("ibid_call")
    if token:
        ref = calltoken.ref(token)
        broadcaster.register(ref)
        body = {**body, "call_ref": ref}
    return JSONResponse(body, headers=NO_STORE)
