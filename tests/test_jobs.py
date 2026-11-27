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
    assert jobs.pending(conn, NOW) == 0


def test_run_after_is_respected(conn: sqlite3.Connection) -> None:
    jid = jobs.enqueue(conn, "book", {"family_id": 1}, run_after=NOW + timedelta(seconds=30))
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
    assert jobs.pending(conn, now + timedelta(days=1)) == 0


def test_pending_counts_jobs_due_soon_but_not_later_ones(conn: sqlite3.Connection) -> None:
    jobs.enqueue(conn, "book", {"family_id": 1}, run_after=NOW + timedelta(seconds=300))
    assert jobs.pending(conn, NOW) == 0
    assert jobs.pending(conn, NOW + timedelta(seconds=300 - jobs.SOON_S)) == 1
    jobs.enqueue(conn, "chapter", {"story_id": 1})
    assert jobs.pending(conn, NOW) == 1
    jobs.claim_next(conn, NOW)
    assert jobs.pending(conn, NOW) == 1
    jobs.enqueue(conn, "research", {"claim_id": 1}, run_after=NOW - timedelta(seconds=1))
    assert jobs.pending(conn, NOW) == 2


def test_a_retry_backing_off_keeps_the_sprite_awake(conn: sqlite3.Connection) -> None:
    jid = jobs.enqueue(conn, "research", {"claim_id": 1})
    jobs.claim_next(conn, NOW)
    jobs.fail(conn, jid, "flaky source", 60, now=NOW)
    assert jobs.claim_next(conn, NOW) is None
    assert jobs.pending(conn, NOW) == 1
    assert jobs.SOON_S == 120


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
    assert set(worker.HANDLERS) == {
        "ingest", "research", "chapter", "book", "boxsync", "poll_conversations", "outbound_call",
    }
    assert set(worker.HANDLERS) == set(jobs.KINDS)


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


async def test_run_stays_awake_through_a_short_retry_backoff(ctx: Ctx, clock: FakeClock) -> None:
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


class Flaky:
    """Wraps a function so its first `failures` calls raise a locked-database error."""

    def __init__(self, fn: Any, failures: int = 1) -> None:
        self.fn = fn
        self.failures = failures
        self.calls = 0

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        if self.calls <= self.failures:
            raise sqlite3.OperationalError("database is locked")
        return self.fn(*args, **kwargs)


def stop_after(events: list[str], stop: asyncio.Event, sleeps: int) -> Any:
    async def fake_sleep(seconds: float) -> None:
        events.append("sleep")
        if events.count("sleep") >= sleeps:
            stop.set()

    return fake_sleep


async def test_run_survives_locked_queue(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    stop = asyncio.Event()

    async def noop(c: Ctx, payload: dict[str, Any]) -> None:
        events.append("poll")

    monkeypatch.setattr(jobs, "claim_next", Flaky(jobs.claim_next))
    await worker.run(
        ctx, handlers={"poll_conversations": noop}, stop=stop, sleep=stop_after(events, stop, 2),
        keep_awake=FakeAwake(events),
    )
    assert events == ["new:ibid-jobs", "enter", "sleep", "poll", "exit", "sleep"]


async def test_worker_survives_locked_db_in_poll_and_pending(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    stop = asyncio.Event()

    async def noop(c: Ctx, payload: dict[str, Any]) -> None:
        events.append("poll")

    flaky_requeue = Flaky(jobs.requeue_running)
    flaky_poll = Flaky(worker.schedule_poll)
    flaky_pending = Flaky(jobs.pending)
    monkeypatch.setattr(jobs, "requeue_running", flaky_requeue)
    monkeypatch.setattr(worker, "schedule_poll", flaky_poll)
    monkeypatch.setattr(jobs, "pending", flaky_pending)
    await worker.run(
        ctx, handlers={"poll_conversations": noop}, stop=stop, sleep=stop_after(events, stop, 4),
        keep_awake=FakeAwake(events),
    )
    assert flaky_requeue.calls == 2 and flaky_poll.calls >= 2 and flaky_pending.calls >= 2
    assert events.count("poll") == 1
    assert events[-2:] == ["exit", "sleep"]
    assert ctx.conn.execute("SELECT status FROM jobs").fetchone()[0] == "done"


async def test_worker_retries_finish_after_lock(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    stop = asyncio.Event()

    async def ok(c: Ctx, payload: dict[str, Any]) -> None:
        events.append("ran")

    jid = jobs.enqueue(ctx.conn, "ok", {})
    flaky_finish = Flaky(jobs.finish, failures=2)
    monkeypatch.setattr(jobs, "finish", flaky_finish)
    await worker.run(
        ctx, handlers={"ok": ok, "poll_conversations": ok}, stop=stop, sleep=stop_after(events, stop, 3),
        keep_awake=FakeAwake(events),
    )
    assert events.count("ran") == 2
    assert flaky_finish.calls >= 4
    assert row(ctx.conn, jid)["status"] == "done"
    assert ctx.conn.execute("SELECT COUNT(*) FROM jobs WHERE status != 'done'").fetchone()[0] == 0
    assert events[-2:] == ["exit", "sleep"]


async def test_worker_retries_fail_after_lock(ctx: Ctx, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    stop = asyncio.Event()

    async def boom(c: Ctx, payload: dict[str, Any]) -> None:
        events.append("boom")
        raise RuntimeError("down")

    async def noop(c: Ctx, payload: dict[str, Any]) -> None:
        events.append("poll")

    jid = jobs.enqueue(ctx.conn, "boom", {})
    monkeypatch.setattr(jobs, "fail", Flaky(jobs.fail))
    await worker.run(
        ctx, handlers={"boom": boom, "poll_conversations": noop}, stop=stop, sleep=stop_after(events, stop, 2),
        keep_awake=FakeAwake(events),
    )
    assert events.count("boom") == 1
    r = row(ctx.conn, jid)
    assert (r["status"], r["error"], r["attempts"]) == ("queued", "RuntimeError: down", 1)
