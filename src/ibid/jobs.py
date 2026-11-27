import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from ibid.db import transaction

INGEST = "ingest"
RESEARCH = "research"
CHAPTER = "chapter"
BOOK = "book"
BOXSYNC = "boxsync"
POLL = "poll_conversations"
OUTBOUND = "outbound_call"
KINDS = (INGEST, RESEARCH, CHAPTER, BOOK, BOXSYNC, POLL, OUTBOUND)
MAX_ATTEMPTS = 3
ERROR_CHARS = 1000
SOON_S = 120


@dataclass(frozen=True)
class Job:
    id: int
    kind: str
    payload: dict[str, Any]
    attempts: int


def ts(when: datetime) -> str:
    """Fixed-width UTC timestamp so run_after compares correctly as text."""
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(UTC)


def enqueue(
    conn: sqlite3.Connection,
    kind: str,
    payload: dict[str, Any],
    run_after: datetime | None = None,
    dedupe_key: str | None = None,
) -> int:
    with transaction(conn):
        if dedupe_key is not None:
            row = conn.execute(
                "SELECT id FROM jobs WHERE kind=? AND dedupe_key=? AND status='queued' ORDER BY id LIMIT 1",
                (kind, dedupe_key),
            ).fetchone()
            if row is not None:
                return int(row[0])
        cur = conn.execute(
            "INSERT INTO jobs(kind, payload_json, status, attempts, run_after, dedupe_key) "
            "VALUES(?,?,'queued',0,?,?)",
            (kind, json.dumps(payload), ts(run_after) if run_after else None, dedupe_key),
        )
        return int(cur.lastrowid or 0)


def claim_next(conn: sqlite3.Connection, now: datetime | None = None) -> Job | None:
    with transaction(conn):
        rows = conn.execute(
            "UPDATE jobs SET status='running', attempts=attempts+1 WHERE id = ("
            "SELECT id FROM jobs WHERE status='queued' AND (run_after IS NULL OR run_after <= ?) "
            "ORDER BY id LIMIT 1) RETURNING id, kind, payload_json, attempts",
            (ts(_now(now)),),
        ).fetchall()
    if not rows:
        return None
    r = rows[0]
    return Job(int(r[0]), str(r[1]), json.loads(r[2] or "{}"), int(r[3]))


def due(conn: sqlite3.Connection, now: datetime | None = None) -> list[Job]:
    """Queued jobs whose time has come, oldest first (not claimed)."""
    rows = conn.execute(
        "SELECT id, kind, payload_json, attempts FROM jobs WHERE status='queued' "
        "AND (run_after IS NULL OR run_after <= ?) ORDER BY id",
        (ts(_now(now)),),
    ).fetchall()
    return [Job(int(r[0]), str(r[1]), json.loads(r[2] or "{}"), int(r[3])) for r in rows]


def claim_job(conn: sqlite3.Connection, job_id: int) -> Job | None:
    """Claim one specific queued job (None when someone else got it first)."""
    with transaction(conn):
        rows = conn.execute(
            "UPDATE jobs SET status='running', attempts=attempts+1 WHERE id=? AND status='queued' "
            "RETURNING id, kind, payload_json, attempts",
            (job_id,),
        ).fetchall()
    if not rows:
        return None
    r = rows[0]
    return Job(int(r[0]), str(r[1]), json.loads(r[2] or "{}"), int(r[3]))


def finish(conn: sqlite3.Connection, job_id: int) -> None:
    conn.execute("UPDATE jobs SET status='done', error=NULL, run_after=NULL WHERE id=?", (job_id,))


def fail(
    conn: sqlite3.Connection,
    job_id: int,
    error: str,
    retry_in_s: int | None,
    now: datetime | None = None,
) -> None:
    with transaction(conn):
        row = conn.execute("SELECT attempts FROM jobs WHERE id=?", (job_id,)).fetchone()
        attempts = int(row[0]) if row else MAX_ATTEMPTS
        if retry_in_s is None or attempts >= MAX_ATTEMPTS:
            conn.execute("UPDATE jobs SET status='failed', error=? WHERE id=?", (error, job_id))
            return
        later = ts(_now(now) + timedelta(seconds=retry_in_s))
        conn.execute(
            "UPDATE jobs SET status='queued', error=?, run_after=? WHERE id=?", (error, later, job_id)
        )


def describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:ERROR_CHARS]


def pending(conn: sqlite3.Connection, now: datetime | None = None) -> int:
    """Jobs running, or queued and due within SOON_S: a retry backing off for a minute keeps the Sprite awake
    instead of waiting for the next wake; a job due later does not."""
    row = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE status='running' "
        "OR (status='queued' AND (run_after IS NULL OR run_after <= ?))",
        (ts(_now(now) + timedelta(seconds=SOON_S)),),
    ).fetchone()
    return int(row[0])


def requeue_running(conn: sqlite3.Connection) -> None:
    """Jobs left 'running' by a worker that died go back to the queue (or fail when out of attempts)."""
    with transaction(conn):
        conn.execute(
            "UPDATE jobs SET status='failed', error=COALESCE(error || '; ', '') || 'interrupted' "
            "WHERE status='running' AND attempts >= ?",
            (MAX_ATTEMPTS,),
        )
        conn.execute("UPDATE jobs SET status='queued' WHERE status='running'")
