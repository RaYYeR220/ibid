"""Admin-only: what the proxy in front of the Sprite hands the app (to settle which header carries the client address)."""

from fastapi import APIRouter, Request, Response

from ibid.routes import ctx_of
from ibid.routes.families import is_admin, not_found, ok

router = APIRouter()
HIDDEN = {"authorization", "cookie"}


@router.get("/api/debug/headers")
async def headers(request: Request) -> Response:
    if not is_admin(request):
        return not_found()
    return ok(
        {
            "headers": {k: v for k, v in request.headers.items() if k.lower() not in HIDDEN},
            "client_host": request.client.host if request.client else None,
            "trust_proxy_ip": ctx_of(request).settings.trust_proxy_ip,
            "proxy_ip_header": ctx_of(request).settings.proxy_ip_header,
        }
    )
