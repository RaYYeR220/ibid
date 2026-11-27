import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import ValidationError

from ibid import db
from ibid.config import get_settings, load_secrets
from ibid.context import Ctx, build_ctx
from ibid.dbwriter import Writer
from ibid.gateway import GatewayClient, GatewayError, LogRow, write_log
from ibid.routes import bearer_ok
from ibid.routes import calls as call_routes
from ibid.routes import admin, computer, debug, families, hooks, ledger, live, setup
from ibid.voice import brain
from ibid.voice.calls import SessionLimiter

log = logging.getLogger(__name__)

HTTP_TIMEOUT_S = 30.0
READ_BUSY_MS = 200
SHUTDOWN_DRAIN_S = 3.0
WEB_DIST = Path(__file__).resolve().parents[2] / "web" / "dist"
PLACEHOLDER = (
    "<!doctype html><meta charset=utf-8><title>Ibid</title>"
    "<body style=\"font-family:system-ui;max-width:36rem;margin:4rem auto;padding:0 1rem\">"
    "<h1>Ibid</h1><p>A voice agent that interviews family elders and writes their book. The web app is not built yet; "
    "the API is at <code>/api</code>.</p>"
)
RESERVED = frozenset({"api", "hooks", "llm", "healthz"})
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


__all__ = ["WEB_DIST", "app", "bearer_ok", "create_app", "live_ctx", "prepare", "shutdown"]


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


async def shutdown(ctx: Ctx) -> None:
    """Let the last turn's after-turn work and steers land (at most SHUTDOWN_DRAIN_S), cancel what is left,
    then close the writer on a thread so the loop never blocks on it."""
    try:
        await asyncio.wait_for(brain.drain(ctx), SHUTDOWN_DRAIN_S)
    except TimeoutError:
        log.warning("shutdown: background work still running after %.1f s, cancelling it", SHUTDOWN_DRAIN_S)
    except Exception:
        log.exception("shutdown: draining background work failed")
    brain.cancel_background()
    if ctx.writer is not None:
        await asyncio.to_thread(ctx.writer.close)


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
            live = prepare(build_ctx(settings, conn, gw, http, load_secrets(settings.data_dir)), writer)
            app.state.ctx = live
            try:
                yield
            finally:
                await shutdown(live)
    finally:
        await asyncio.to_thread(writer.close)
        conn.close()


def create_app(ctx: Ctx | None = None) -> FastAPI:
    """The Sprite's web app. A given ctx (tests) is prepared for the web process; without one the lifespan
    builds the live one."""
    app = FastAPI(
        title="Ibid", lifespan=None if ctx is not None else live_ctx, docs_url=None, redoc_url=None, openapi_url=None
    )
    if ctx is not None:
        app.state.ctx = prepare(ctx)
    app.state.session_limiter = SessionLimiter()
    app.include_router(hooks.router)
    app.include_router(setup.router)
    app.include_router(call_routes.router)
    for router in (families.router, ledger.router, computer.router, live.router, debug.router, admin.router):
        app.include_router(router)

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

    mount_ui(app, WEB_DIST)
    return app


def mount_ui(app: FastAPI, dist: Path) -> None:
    """The built web app at / (unknown GET paths outside the API fall back to index.html); a placeholder page
    until it exists. Hooked on 404 so known routes keep their own 405s."""
    index = dist / "index.html"
    root = dist.resolve()

    async def ui(request: Request, exc: Exception) -> Response:
        path = request.url.path.lstrip("/")
        if request.method != "GET" or path.split("/", 1)[0] in RESERVED:
            return JSONResponse({"error": "not found"}, status_code=404)
        if not index.is_file():
            return HTMLResponse(PLACEHOLDER)
        target = (dist / path).resolve()
        if path and target.is_file() and target.is_relative_to(root):
            return FileResponse(target)
        return FileResponse(index)

    app.add_exception_handler(404, ui)


app = create_app()
