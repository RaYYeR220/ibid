"""HTTP routes of the Sprite's web app, kept thin: each one checks its caller and hands over to a module."""

import hmac
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from ibid.context import Ctx

NO_STORE = {"Cache-Control": "no-store"}


def bearer_ok(header: str | None, secret: str) -> bool:
    scheme, _, value = (header or "").partition(" ")
    if scheme.lower() != "bearer" or not secret:
        return False
    return hmac.compare_digest(value.strip().encode("utf-8"), secret.encode("utf-8"))


def ctx_of(request: Request) -> Ctx:
    current: Ctx = request.app.state.ctx
    return current


def authorized(request: Request, secret: str) -> bool:
    return bearer_ok(request.headers.get("authorization"), secret)


def unauthorized() -> JSONResponse:
    return JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})


def error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status, headers=NO_STORE)


async def json_object(request: Request) -> dict[str, Any] | None:
    """The request body as a JSON object; None for anything else."""
    try:
        body = await request.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None
