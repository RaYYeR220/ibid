import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx

from ibid import boxsync, db, jobs
from ibid.config import get_settings, load_secrets
from ibid.context import Ctx, build_ctx
from ibid.gateway import GatewayClient, GatewayError
from ibid.pipeline import ingest, publishing
from ibid.pipeline.rows import load_family
from ibid.sprite import KeepAwake

log = logging.getLogger(__name__)

Handler = Callable[[Ctx, dict[str, Any]], Awaitable[None]]
KeepAwakeFactory = Callable[[str], AbstractAsyncContextManager[Any]]

KEEP_AWAKE_NAME = "ibid-jobs"
RETRY_STEP_S = 30
POLL_EVERY_S = 30
BRAIN_ACTIVE_S = 15 * 60
ACTIVITY_KEY = "brain.last_activity_unix"
IDLE_S = 1.0
HTTP_TIMEOUT_S = 60.0


async def _ingest(ctx: Ctx, payload: dict[str, Any]) -> None:
    await ingest.ingest_conversation(ctx, str(payload["conv_id"]))


async def _research(ctx: Ctx, payload: dict[str, Any]) -> None:
    await ingest.research(ctx, int(payload["claim_id"]))


async def _chapter(ctx: Ctx, payload: dict[str, Any]) -> None:
    await publishing.chapter(ctx, int(payload["story_id"]))


async def _book(ctx: Ctx, payload: dict[str, Any]) -> None:
    await publishing.book(ctx, int(payload["family_id"]))


async def _boxsync(ctx: Ctx, payload: dict[str, Any]) -> None:
    await boxsync.sync(ctx, load_family(ctx.conn, int(payload["family_id"])))


async def _poll(ctx: Ctx, payload: dict[str, Any]) -> None:
    await ingest.poll(ctx)


HANDLERS: dict[str, Handler] = {
    jobs.INGEST: _ingest,
    jobs.RESEARCH: _research,
    jobs.CHAPTER: _chapter,
    jobs.BOOK: _book,
    jobs.BOXSYNC: _boxsync,
    jobs.POLL: _poll,
}


@dataclass(frozen=True)
class Outcome:
    """What a job run produced; error None means success. Kept until it is written to the queue."""

    job_id: int
    error: str | None = None
    retry_in_s: int | None = None


async def execute(ctx: Ctx, job: jobs.Job, handlers: dict[str, Handler] | None = None) -> Outcome:
    table = HANDLERS if handlers is None else handlers
    handler = table.get(job.kind)
    if handler is None:
        return Outcome(job.id, f"unknown job kind {job.kind!r}", None)
    try:
        await handler(ctx, job.payload)
    except Exception as exc:
        if ctx.conn.in_transaction:
            ctx.conn.execute("ROLLBACK")
        error = jobs.describe(exc)
        log.warning("job %s (%s) attempt %s failed: %s", job.id, job.kind, job.attempts, error)
        return Outcome(job.id, error, RETRY_STEP_S * job.attempts)
    return Outcome(job.id)


def settle(ctx: Ctx, outcome: Outcome) -> None:
    if outcome.error is None:
        jobs.finish(ctx.conn, outcome.job_id)
    else:
        jobs.fail(ctx.conn, outcome.job_id, outcome.error, outcome.retry_in_s, now=ctx.clock())


async def run_job(ctx: Ctx, job: jobs.Job, handlers: dict[str, Handler] | None = None) -> None:
    settle(ctx, await execute(ctx, job, handlers))


async def step(ctx: Ctx, handlers: dict[str, Handler] | None = None) -> bool:
    job = jobs.claim_next(ctx.conn, ctx.clock())
    if job is None:
        return False
    await run_job(ctx, job, handlers)
    return True


def brain_active(ctx: Ctx, now: datetime) -> bool:
    raw = db.kv_get(ctx.conn, ACTIVITY_KEY)
    try:
        last = float(raw) if raw else None
    except ValueError:
        return False
    return last is not None and now.timestamp() - last <= BRAIN_ACTIVE_S


def schedule_poll(ctx: Ctx, last: datetime | None) -> datetime | None:
    """Queue a conversation poll at start, then every POLL_EVERY_S while the brain was recently active."""
    now = ctx.clock()
    if last is not None:
        if (now - last).total_seconds() < POLL_EVERY_S or not brain_active(ctx, now):
            return last
    jobs.enqueue(ctx.conn, jobs.POLL, {}, dedupe_key="poll")
    return now


async def run(
    ctx: Ctx,
    *,
    handlers: dict[str, Handler] | None = None,
    stop: asyncio.Event | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    keep_awake: KeepAwakeFactory = KeepAwake,
    idle_s: float = IDLE_S,
) -> None:
    """Claim and run jobs until stopped.

    A locked database never ends the loop: the iteration is retried after idle_s, and a finished
    job's outcome is kept and written on a later iteration, so no job is left 'running'.
    """
    stop = stop or asyncio.Event()
    recovered = False
    unsettled: Outcome | None = None
    last_poll: datetime | None = None
    awake: AbstractAsyncContextManager[Any] | None = None
    try:
        while not stop.is_set():
            try:
                if not recovered:
                    jobs.requeue_running(ctx.conn)
                    recovered = True
                if unsettled is not None:
                    settle(ctx, unsettled)
                    unsettled = None
                last_poll = schedule_poll(ctx, last_poll)
                if awake is None and jobs.pending(ctx.conn, ctx.clock()):
                    holder = keep_awake(KEEP_AWAKE_NAME)
                    await holder.__aenter__()
                    awake = holder
                job = jobs.claim_next(ctx.conn, ctx.clock())
                if job is not None:
                    unsettled = await execute(ctx, job, handlers)
                    settle(ctx, unsettled)
                    unsettled = None
                    continue
                if awake is not None and not jobs.pending(ctx.conn, ctx.clock()):
                    held, awake = awake, None
                    await held.__aexit__(None, None, None)
            except sqlite3.OperationalError as exc:
                log.warning("job queue unavailable, retrying: %s", exc)
            await sleep(idle_s)
    finally:
        if awake is not None:
            await awake.__aexit__(None, None, None)


async def amain() -> None:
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
            await run(build_ctx(settings, conn, gw, http, load_secrets(settings.data_dir)))
    finally:
        conn.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(amain())


if __name__ == "__main__":
    main()
