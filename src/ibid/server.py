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
from ibid.dbwriter import Writer
from ibid.gateway import GatewayClient, GatewayError, LogRow, write_log
from ibid.voice import brain

log = logging.getLogger(__name__)

HTTP_TIMEOUT_S = 30.0
READ_BUSY_MS = 200
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def bearer_ok(header: str | None, secret: str) -> bool:
    scheme, _, value = (header or "").partition(" ")
    if scheme.lower() != "bearer" or not secret:
        return False
    return hmac.compare_digest(value.strip().encode("utf-8"), secret.encode("utf-8"))


def prepare(ctx: Ctx, writer: Writer | None = None) -> Ctx:
    """Wire a Ctx for the web process, which must never wait on SQLite during a call.

    Writes (brain kv, Jev decisions, gateway log) go to one writer thread with its own connection; the
    loop's own connection only reads, and gives up after READ_BUSY_MS if the database is locked."""
    if ctx.writer is None:
        ctx.writer = writer or Writer.for_conn(ctx.conn)
    queued = ctx.writer
    ctx.conn.execute(f"PRAGMA busy_timeout={READ_BUSY_MS}")
    ctx.jev.db_run = queued.run
    if ctx.gw is not None:

        def sink(row: LogRow) -> None:
            queued.submit(lambda conn: write_log(conn, row))

        ctx.gw.log_sink = sink
    return ctx


@asynccontextmanager
async def live_ctx(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    path = settings.data_dir / "ibid.db"
    conn = db.connect(path)
    db.migrate(conn)
    writer = Writer(path)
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
            app.state.ctx = prepare(build_ctx(settings, conn, gw, http, load_secrets(settings.data_dir)), writer)
            try:
                yield
            finally:
                brain.cancel_background()
    finally:
        writer.close()
        conn.close()


def create_app(ctx: Ctx | None = None) -> FastAPI:
    """The Sprite's web app. A given ctx (tests) is prepared for the web process; without one the lifespan
    builds the live one."""
    app = FastAPI(
        title="Ibid", lifespan=None if ctx is not None else live_ctx, docs_url=None, redoc_url=None, openapi_url=None
    )
    if ctx is not None:
        app.state.ctx = prepare(ctx)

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
