import asyncio
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ibid import db, jobs, worker
from ibid.context import Ctx
from tests.fakes import FakeClock

NOW = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)


def row(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row:
    return conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()


def test_enqueue_claim_finish(conn: sqlite3.Connection) -> None:
    jid = jobs.enqueue(conn, "chapter", {"story_id": 3})
    job = jobs.claim_next(conn, NOW)
    assert job == jobs.Job(jid, "chapter", {"story_id": 3}, 1)
    assert row(conn, jid)["status"] == "running"
    assert jobs.claim_next(conn, NOW) is None
    jobs.finish(conn, jid)
    assert row(conn, jid)["status"] == "done"
    assert jobs.pending(conn) == 0


def test_run_after_is_respected(conn: sqlite3.Connection) -> None:
    jid = jobs.enqueue(conn, "book", {"family_id": 1}, run_after=NOW + timedelta(seconds=30))
    assert jobs.pending(conn) == 1
    assert jobs.claim_next(conn, NOW) is None
    job = jobs.claim_next(conn, NOW + timedelta(seconds=30))
    assert job is not None and job.id == jid


def test_claim_order_is_fifo(conn: sqlite3.Connection) -> None:
    first = jobs.enqueue(conn, "research", {"claim_id": 1})
    second = jobs.enqueue(conn, "chapter", {"story_id": 1})
    assert [jobs.claim_next(conn, NOW).id, jobs.claim_next(conn, NOW).id] == [first, second]  # type: ignore[union-attr]


def test_enqueue_dedupe(conn: sqlite3.Connection) -> None:
    a = jobs.enqueue(conn, "chapter", {"story_id": 1}, dedupe_key="chapter:1")
    assert jobs.enqueue(conn, "chapter", {"story_id": 1}, dedupe_key="chapter:1") == a
    assert jobs.enqueue(conn, "book", {"family_id": 1}, dedupe_key="chapter:1") != a
    assert jobs.enqueue(conn, "chapter", {"story_id": 2}, dedupe_key="chapter:2") != a
    claimed = jobs.claim_next(conn, NOW)
    assert claimed is not None and claimed.id == a
    again = jobs.enqueue(conn, "chapter", {"story_id": 1}, dedupe_key="chapter:1")
    assert again != a
    assert jobs.enqueue(conn, "chapter", {"story_id": 1}, dedupe_key="chapter:1") == again
    plain = jobs.enqueue(conn, "chapter", {"story_id": 1})
    assert jobs.enqueue(conn, "chapter", {"story_id": 1}) != plain


def test_claim_next_is_atomic(tmp_path: Path) -> None:
    path = tmp_path / "queue.db"
    setup = db.connect(path)
    db.migrate(setup)
    jid = jobs.enqueue(setup, "ingest", {"conv_id": "c1"})
    setup.close()
    contenders = 6
    barrier = threading.Barrier(contenders)
    results: list[jobs.Job | None] = []
    errors: list[BaseException] = []

    def contend() -> None:
        c = db.connect(path)
        try:
            barrier.wait()
            results.append(jobs.claim_next(c, NOW))
        except BaseException as exc:
            errors.append(exc)
        finally:
            c.close()

    threads = [threading.Thread(target=contend) for _ in range(contenders)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    winners = [r for r in results if r is not None]
    assert len(results) == contenders
    assert len(winners) == 1 and winners[0].id == jid and winners[0].attempts == 1
    check = db.connect(path)
    assert tuple(check.execute("SELECT status, attempts FROM jobs WHERE id=?", (jid,)).fetchone()) == ("running", 1)
    check.close()


def test_retry_then_dead_after_3(conn: sqlite3.Connection) -> None:
    jid = jobs.enqueue(conn, "research", {"claim_id": 7})
    now = NOW
    for attempt in (1, 2):
        job = jobs.claim_next(conn, now)
        assert job is not None and job.attempts == attempt
        jobs.fail(conn, jid, f"boom {attempt}", 30 * attempt, now=now)
        r = row(conn, jid)
        assert (r["status"], r["error"]) == ("queued", f"boom {attempt}")
        assert r["run_after"] == jobs.ts(now + timedelta(seconds=30 * attempt))
        assert jobs.claim_next(conn, now) is None
        now += timedelta(seconds=30 * attempt)
    job = jobs.claim_next(conn, now)
    assert job is not None and job.attempts == 3
    jobs.fail(conn, jid, "boom 3", 90, now=now)
    r = row(conn, jid)
    assert (r["status"], r["attempts"], r["error"]) == ("failed", 3, "boom 3")
    assert jobs.claim_next(conn, now + timedelta(days=1)) is None
    assert jobs.pending(conn) == 0


def test_fail_without_retry_is_final(conn: sqlite3.Connection) -> None:
    jid = jobs.enqueue(conn, "nope", {})
    jobs.claim_next(conn, NOW)
    jobs.fail(conn, jid, "unknown kind", None, now=NOW)
    assert row(conn, jid)["status"] == "failed"


def test_requeue_running_after_crash(conn: sqlite3.Connection) -> None:
    a = jobs.enqueue(conn, "chapter", {"story_id": 1})
    b = jobs.enqueue(conn, "chapter", {"story_id": 2})
    jobs.claim_next(conn, NOW)
    jobs.claim_next(conn, NOW)
    conn.execute("UPDATE jobs SET attempts=3 WHERE id=?", (b,))
    jobs.requeue_running(conn)
    assert row(conn, a)["status"] == "queued"
    assert row(conn, b)["status"] == "failed"
    assert "interrupted" in row(conn, b)["error"]


async def test_worker_turns_handler_error_into_retry(ctx: Ctx, clock: FakeClock) -> None:
    async def boom(c: Ctx, payload: dict[str, Any]) -> None:
        raise RuntimeError("kaboom")

    jid = jobs.enqueue(ctx.conn, "boom", {})
    assert await worker.step(ctx, {"boom": boom}) is True
    r = row(ctx.conn, jid)
    assert (r["status"], r["attempts"]) == ("queued", 1)
    assert r["error"] == "RuntimeError: kaboom"
    assert r["run_after"] == jobs.ts(clock.now + timedelta(seconds=30))
    assert await worker.step(ctx, {"boom": boom}) is False
    clock.advance(30)
    assert await worker.step(ctx, {"boom": boom}) is True
    assert row(ctx.conn, jid)["run_after"] == jobs.ts(clock.now + timedelta(seconds=60))


async def test_worker_unknown_kind_fails_without_retry(ctx: Ctx) -> None:
    jid = jobs.enqueue(ctx.conn, "mystery", {})
    await worker.step(ctx, {})
    r = row(ctx.conn, jid)
    assert r["status"] == "failed" and "mystery" in r["error"]


async def test_worker_finishes_successful_job(ctx: Ctx) -> None:
    seen: list[dict[str, Any]] = []

    async def ok(c: Ctx, payload: dict[str, Any]) -> None:
        seen.append(payload)

    jid = jobs.enqueue(ctx.conn, "ok", {"x": 1})
    await worker.step(ctx, {"ok": ok})
    assert seen == [{"x": 1}] and row(ctx.conn, jid)["status"] == "done"


def test_handlers_cover_every_job_kind() -> None:
    assert set(worker.HANDLERS) == {"ingest", "research", "chapter", "book", "boxsync", "poll_conversations"}


def test_poll_scheduled_at_start_and_while_brain_active(ctx: Ctx, clock: FakeClock) -> None:
    def polls() -> int:
        return ctx.conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE kind='poll_conversations' AND status='queued'"
        ).fetchone()[0]

    last = worker.schedule_poll(ctx, None)
    assert last == clock.now and polls() == 1
    ctx.conn.execute("UPDATE jobs SET status='done'")
    clock.advance(31)
    assert worker.schedule_poll(ctx, last) == last and polls() == 0
    db.kv_set(ctx.conn, "brain.last_activity_unix", str(int(clock.now.timestamp()) - 60))
    clock.advance(1)
    assert worker.schedule_poll(ctx, last) == clock.now and polls() == 1
    last = clock.now
    clock.advance(10)
    assert worker.schedule_poll(ctx, last) == last and polls() == 1
    db.kv_set(ctx.conn, "brain.last_activity_unix", str(int(clock.now.timestamp()) - 16 * 60))
    clock.advance(30)
    assert worker.schedule_poll(ctx, last) == last


class FakeAwake:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def __call__(self, name: str) -> "FakeAwake":
        self.events.append(f"new:{name}")
        return self

    async def __aenter__(self) -> "FakeAwake":
        self.events.append("enter")
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.events.append("exit")


async def test_run_holds_keep_awake_while_jobs_pending(ctx: Ctx, clock: FakeClock) -> None:
    events: list[str] = []
    stop = asyncio.Event()

    async def boom(c: Ctx, payload: dict[str, Any]) -> None:
        events.append("boom")
        raise RuntimeError("down")

    async def noop(c: Ctx, payload: dict[str, Any]) -> None:
        events.append("poll")

    async def fake_sleep(seconds: float) -> None:
        events.append(f"sleep:{seconds}")
        stop.set()

    jid = jobs.enqueue(ctx.conn, "boom", {})
    await worker.run(
        ctx,
        handlers={"boom": boom, "poll_conversations": noop},
        stop=stop,
        sleep=fake_sleep,
        keep_awake=FakeAwake(events),
        idle_s=1.0,
    )
    assert events == ["new:ibid-jobs", "enter", "boom", "poll", "sleep:1.0", "exit"]
    assert row(ctx.conn, jid)["status"] == "queued"


async def test_run_releases_keep_awake_when_idle(ctx: Ctx) -> None:
    events: list[str] = []
    stop = asyncio.Event()

    async def noop(c: Ctx, payload: dict[str, Any]) -> None:
        events.append("poll")

    async def fake_sleep(seconds: float) -> None:
        events.append("sleep")
        stop.set()

    await worker.run(
        ctx, handlers={"poll_conversations": noop}, stop=stop, sleep=fake_sleep, keep_awake=FakeAwake(events)
    )
    assert events == ["new:ibid-jobs", "enter", "poll", "exit", "sleep"]


async def test_run_survives_locked_queue(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    stop = asyncio.Event()
    real_claim = jobs.claim_next
    calls = 0

    def flaky_claim(conn: sqlite3.Connection, now: datetime | None = None) -> jobs.Job | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise sqlite3.OperationalError("database is locked")
        return real_claim(conn, now)

    async def noop(c: Ctx, payload: dict[str, Any]) -> None:
        events.append("poll")

    async def fake_sleep(seconds: float) -> None:
        events.append("sleep")
        if "poll" in events:
            stop.set()

    monkeypatch.setattr(jobs, "claim_next", flaky_claim)
    await worker.run(
        ctx, handlers={"poll_conversations": noop}, stop=stop, sleep=fake_sleep, keep_awake=FakeAwake(events)
    )
    assert events == ["new:ibid-jobs", "enter", "sleep", "poll", "exit", "sleep"]
