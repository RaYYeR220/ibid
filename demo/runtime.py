"""A live Ctx for the demo scripts, wired the way the worker wires its own."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx

from ibid import db
from ibid.config import get_settings, load_secrets
from ibid.context import Ctx, build_ctx
from ibid.gateway import GatewayClient, GatewayError

log = logging.getLogger(__name__)
HTTP_TIMEOUT_S = 60.0


@asynccontextmanager
async def live_ctx() -> AsyncIterator[Ctx]:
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
            yield build_ctx(settings, conn, gw, http, load_secrets(settings.data_dir))
    finally:
        conn.close()
