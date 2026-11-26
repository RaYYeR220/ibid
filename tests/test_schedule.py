import json
import sqlite3
from datetime import UTC, datetime, timedelta

from ibid import db, jobs, schedule
from ibid.pipeline.rows import paused_key

SUNDAY_16Z = datetime(2026, 11, 29, 16, 0, tzinfo=UTC)


def add_family(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO families(id, slug, name, box_folder_id, pinecone_ns, public) "
        "VALUES(1, 'halloran', 'Halloran', '0', 'halloran', 0)"
    )


def add_narrator(
    conn: sqlite3.Connection,
    nid: int,
    name: str,
    phone: str | None = "+15705550101",
    tz: str | None = "America/New_York",
    day: int | None = 6,
    hour: int | None = 11,
    relation: str | None = "grandfather",
) -> None:
    conn.execute(
        "INSERT INTO narrators(id, family_id, name, relation, phone_e164, tz, call_day, call_hour) "
        "VALUES(?, 1, ?, ?, ?, ?, ?, ?)",
        (nid, name, relation, phone, tz, day, hour),
    )


def due_ids(conn: sqlite3.Connection, now: datetime) -> list[int]:
    return [n.id for n in schedule.due(conn, now)]


def test_due_respects_timezone(conn: sqlite3.Connection) -> None:
    add_family(conn)
    add_narrator(conn, 1, "Walt")
    add_narrator(conn, 2, "June", phone="+15705550102", tz="Europe/Berlin", day=6, hour=17)

    assert due_ids(conn, SUNDAY_16Z) == [1, 2]
    assert due_ids(conn, SUNDAY_16Z + timedelta(minutes=59)) == [1, 2]
    assert due_ids(conn, datetime(2026, 11, 29, 11, 0, tzinfo=UTC)) == []
    assert due_ids(conn, SUNDAY_16Z + timedelta(hours=1)) == []
    assert due_ids(conn, SUNDAY_16Z - timedelta(days=1)) == []
    summer = datetime(2026, 7, 5, 15, 0, tzinfo=UTC)
    assert due_ids(conn, summer) == [1, 2]


def test_due_needs_phone_schedule_and_a_real_narrator(conn: sqlite3.Connection) -> None:
    add_family(conn)
    add_narrator(conn, 1, "Walt", phone=None)
    add_narrator(conn, 2, "June", phone="+15705550102", tz=None)
    add_narrator(conn, 3, "Halloran household", phone="+15705550103", relation="household")
    add_narrator(conn, 4, "Guest", phone="+15705550104", relation="Guest")
    add_narrator(conn, 5, "Ruth", phone="+15705550105", tz="Mars/Olympus")
    add_narrator(conn, 6, "May", phone="+15705550106", day=None)
    add_narrator(conn, 7, "Ed", phone="+15705550107", relation=None)

    assert due_ids(conn, SUNDAY_16Z) == [7]


def test_not_due_within_6_days(conn: sqlite3.Connection) -> None:
    add_family(conn)
    add_narrator(conn, 1, "Walt")
    add_narrator(conn, 2, "June", phone="+15705550102")
    add_narrator(conn, 3, "Ed", phone="+15705550103")
    conn.execute(
        "INSERT INTO calls(narrator_id, el_conversation_id, direction, status, started_at) "
        "VALUES(1, 'c1', 'inbound', 'ingested', ?)",
        ((SUNDAY_16Z - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),),
    )
    conn.execute(
        "INSERT INTO calls(narrator_id, el_conversation_id, direction, status, started_at) "
        "VALUES(3, 'c3', 'outbound', 'ingested', ?)",
        ((SUNDAY_16Z - timedelta(days=7)).isoformat(),),
    )
    placed = {"at": (SUNDAY_16Z - timedelta(days=5, hours=23)).isoformat(), "conv_id": "c2"}
    db.kv_set(conn, schedule.placed_key(2), json.dumps(placed))

    assert due_ids(conn, SUNDAY_16Z) == [3]
    assert schedule.recently_called(conn, 1, SUNDAY_16Z)
    assert schedule.recently_called(conn, 2, SUNDAY_16Z)
    assert not schedule.recently_called(conn, 3, SUNDAY_16Z)
    assert due_ids(conn, SUNDAY_16Z + timedelta(days=7)) == [1, 2, 3]


def test_due_skips_paused_narrators(conn: sqlite3.Connection) -> None:
    add_family(conn)
    add_narrator(conn, 1, "Walt")
    add_narrator(conn, 2, "June", phone="+15705550102")
    db.kv_set(conn, paused_key(1), json.dumps({"phone": "+15705550101", "count": 3, "at": "2026-11-22T16:30:00Z"}))
    assert due_ids(conn, SUNDAY_16Z) == [2]


def test_wake_enqueues_only_and_dedupes_per_day(conn: sqlite3.Connection) -> None:
    add_family(conn)
    conn.execute("INSERT INTO families(id, slug, name) VALUES(2, 'nofolder', 'No Folder')")
    add_narrator(conn, 1, "Walt")

    first = schedule.wake(conn, SUNDAY_16Z)
    again = schedule.wake(conn, SUNDAY_16Z + timedelta(minutes=30))

    assert (first.outbound, first.boxsync, first.poll) == ([1], [1], True)
    assert again.outbound == [1]
    rows = conn.execute("SELECT kind, payload_json, dedupe_key, status FROM jobs ORDER BY id").fetchall()
    assert [(r["kind"], r["dedupe_key"], r["status"]) for r in rows] == [
        (jobs.POLL, "poll", "queued"),
        (jobs.BOXSYNC, "boxsync:1", "queued"),
        (jobs.OUTBOUND, "outbound:1:2026-11-29", "queued"),
    ]
    payload = json.loads(rows[2]["payload_json"])
    assert payload == {"narrator_id": 1, "due_unix": int(SUNDAY_16Z.timestamp())}
