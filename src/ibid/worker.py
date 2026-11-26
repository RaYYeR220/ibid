import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx

from ibid import boxsync, db, jobs
from ibid.config import get_settings, load_secrets
from ibid.context import Ctx, build_ctx
from ibid.gateway import GatewayClient, GatewayError, current_family
from ibid.pipeline import ingest, publishing
from ibid.pipeline.rows import load_family
from ibid.sprite import KeepAwake
from ibid.voice import calls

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
PRUNE_EVERY_S = 3600
PRUNE_AGES = {
    "brain.steer:": timedelta(days=2),
    "brain.asked:": timedelta(days=2),
    "outbound.placed:": timedelta(days=30),
    "outbound.uncertain:": timedelta(days=30),
}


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


async def _outbound(ctx: Ctx, payload: dict[str, Any]) -> None:
    due = payload.get("due_unix")
    await calls.place_outbound(ctx, int(payload["narrator_id"]), int(due) if due is not None else None)


HANDLERS: dict[str, Handler] = {
    jobs.INGEST: _ingest,
    jobs.RESEARCH: _research,
    jobs.CHAPTER: _chapter,
    jobs.BOOK: _book,
    jobs.BOXSYNC: _boxsync,
    jobs.POLL: _poll,
    jobs.OUTBOUND: _outbound,
}


@dataclass(frozen=True)
class Outcome:
    """What a job run produced; error None means success. Kept until it is written to the queue."""

    job_id: int
    error: str | None = None
    retry_in_s: int | None = None


FAMILY_OF = {
    "family_id": "SELECT id FROM families WHERE id=?",
    "narrator_id": "SELECT family_id FROM narrators WHERE id=?",
    "story_id": "SELECT family_id FROM stories WHERE id=?",
    "claim_id": "SELECT s.family_id FROM claims c JOIN stories s ON s.id=c.story_id WHERE c.id=?",
    "conv_id": (
        "SELECT CASE WHEN c.narrator_id IS NOT NULL THEN n.family_id "
        "WHEN c.status = 'ingested' THEN (SELECT id FROM families WHERE public=1 ORDER BY id LIMIT 1) END "
        "FROM calls c LEFT JOIN narrators n ON n.id=c.narrator_id WHERE c.el_conversation_id=?"
    ),
}


def job_family(conn: sqlite3.Connection, payload: dict[str, Any]) -> int | None:
    """The family a job works for, for the connector log; None when the payload does not say or the call's
    owner is not settled yet (no call row, parked, or a call not yet filed under a narrator or as a guest)."""
    for key, sql in FAMILY_OF.items():
        value = payload.get(key)
        if value is None:
            continue
        try:
            row = conn.execute(sql, (value,)).fetchone()
        except sqlite3.Error:
            return None
        return None if row is None or row[0] is None else int(row[0])
    return None


async def execute(ctx: Ctx, job: jobs.Job, handlers: dict[str, Handler] | None = None) -> Outcome:
    table = HANDLERS if handlers is None else handlers
    handler = table.get(job.kind)
    if handler is None:
        return Outcome(job.id, f"unknown job kind {job.kind!r}", None)
    marker = current_family.set(job_family(ctx.conn, job.payload))
    try:
        await handler(ctx, job.payload)
    except Exception as exc:
        if ctx.conn.in_transaction:
            ctx.conn.execute("ROLLBACK")
        error = jobs.describe(exc)
        log.warning("job %s (%s) attempt %s failed: %s", job.id, job.kind, job.attempts, error)
        return Outcome(job.id, error, RETRY_STEP_S * job.attempts)
    finally:
        current_family.reset(marker)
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


def prune_kv(conn: sqlite3.Connection, now: datetime) -> int:
    """Drop per-call brain state left by calls that were never ingested (parked, abandoned, guests without
    a transcript) and old records of placed calls. Returns the number of rows removed."""
    removed = 0
    for prefix, age in PRUNE_AGES.items():
        cur = conn.execute(
            "DELETE FROM kv WHERE key LIKE ? AND updated_at IS NOT NULL AND updated_at < ?",
            (f"{prefix}%", db.kv_stamp(now - age)),
        )
        removed += cur.rowcount
    return removed


def maybe_prune(ctx: Ctx, last: datetime | None) -> datetime | None:
    """Prune kv once at start, then once per hour the worker runs."""
    now = ctx.clock()
    if last is not None and (now - last).total_seconds() < PRUNE_EVERY_S:
        return last
    removed = prune_kv(ctx.conn, now)
    if removed:
        log.info("pruned %d stale kv rows", removed)
    return now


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
    last_prune: datetime | None = None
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
                last_prune = maybe_prune(ctx, last_prune)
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
