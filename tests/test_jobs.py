import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ibid import db, jobs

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
