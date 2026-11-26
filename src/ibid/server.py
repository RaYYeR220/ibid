import hmac
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import ValidationError

from ibid import db
from ibid.config import get_settings, load_secrets
from ibid.context import Ctx, build_ctx
from ibid.gateway import GatewayClient, GatewayError
from ibid.voice import brain

log = logging.getLogger(__name__)

HTTP_TIMEOUT_S = 30.0
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def bearer_ok(header: str | None, secret: str) -> bool:
    scheme, _, value = (header or "").partition(" ")
    if scheme.lower() != "bearer" or not secret:
        return False
    return hmac.compare_digest(value.strip().encode("utf-8"), secret.encode("utf-8"))


@asynccontextmanager
async def live_ctx(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    conn = db.connect(settings.data_dir / "ibid.db")
    db.migrate(conn)
    try:
        async with (
            httpx.AsyncClient(
                timeout=HTTP_TIMEOUT_S, follow_redirects=True, headers={"User-Agent": "ibid/0.1"}
            ) as http,
            GatewayClient(conn=conn, ids=settings.connection_ids) as gw,
        ):
            try:
                await gw.discover()
            except GatewayError as exc:
                log.warning("gateway discovery failed, using cached connections: %s", exc)
            app.state.ctx = build_ctx(settings, conn, gw, http, load_secrets(settings.data_dir))
            try:
                yield
            finally:
                brain.cancel_steers()
    finally:
        conn.close()


def create_app(ctx: Ctx | None = None) -> FastAPI:
    """The Sprite's web app. With a ctx (tests) it is used as is; without one the lifespan builds the live one."""
    app = FastAPI(
        title="Ibid", lifespan=None if ctx is not None else live_ctx, docs_url=None, redoc_url=None, openapi_url=None
    )
    if ctx is not None:
        app.state.ctx = ctx

    @app.get("/healthz")
    async def healthz() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/llm/v1/chat/completions")
    async def chat_completions(request: Request) -> Response:
        current: Ctx = request.app.state.ctx
        if not bearer_ok(request.headers.get("authorization"), current.secrets.llm):
            return JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
        try:
            req = brain.ChatRequest.model_validate(await request.json())
        except (ValueError, ValidationError):
            return JSONResponse({"error": "invalid chat completions request"}, status_code=400)
        return StreamingResponse(brain.reply(current, req), media_type="text/event-stream", headers=SSE_HEADERS)

    return app


app = create_app()
