"""When Ibid phones each narrator: on their call day, in their call hour, in their own time zone, and never
twice within six days. The Sprite has no cron, so an hourly Fly Machine posts to /hooks/wake, which only
queues work here; the worker places the calls."""

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ibid import db, jobs
from ibid.familyfile import RESERVED_RELATIONS
from ibid.models import Narrator
from ibid.pipeline.rows import GUESTBOOK_SLUG, load_narrator, paused_key

log = logging.getLogger(__name__)

PLACED_PREFIX = "outbound.placed:"
MIN_GAP = timedelta(days=6)


WAKE_KEY = "wake.last_unix"


def placed_key(narrator_id: int) -> str:
    """kv: when Ibid last placed an outbound call to this narrator, and its conversation id."""
    return f"{PLACED_PREFIX}{narrator_id}"


@dataclass
class WakeReport:
    outbound: list[int] = field(default_factory=list)
    boxsync: list[int] = field(default_factory=list)
    poll: bool = False


def as_utc(when: datetime) -> datetime:
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


def _parse(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return as_utc(datetime.fromisoformat(text))
    except ValueError:
        return None


def last_placed(conn: sqlite3.Connection, narrator_id: int) -> datetime | None:
    raw = db.kv_get(conn, placed_key(narrator_id))
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        return None
    return _parse(data.get("at")) if isinstance(data, dict) else None


def last_call(conn: sqlite3.Connection, narrator_id: int) -> datetime | None:
    """The latest start of any call with this narrator: calls Ibid ingested and calls it placed."""
    rows = conn.execute(
        "SELECT started_at FROM calls WHERE narrator_id=? AND started_at IS NOT NULL", (narrator_id,)
    ).fetchall()
    times = [t for t in (_parse(r[0]) for r in rows) if t is not None]
    placed = last_placed(conn, narrator_id)
    if placed is not None:
        times.append(placed)
    return max(times, default=None)


def recently_called(conn: sqlite3.Connection, narrator_id: int, now: datetime) -> bool:
    last = last_call(conn, narrator_id)
    return last is not None and as_utc(now) - last < MIN_GAP


def local_time(now_utc: datetime, tz: str | None) -> datetime | None:
    if not tz:
        return None
    try:
        return as_utc(now_utc).astimezone(ZoneInfo(tz))
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def paused(conn: sqlite3.Connection, narrator_id: int) -> bool:
    return db.kv_get(conn, paused_key(narrator_id)) is not None


def due(conn: sqlite3.Connection, now_utc: datetime) -> list[Narrator]:
    """Narrators whose call hour it is now on their call day, in their time zone, who have a number, are a
    real family member (not the guest or household stand-ins, nobody in the guestbook), were not called in
    the last six days and are not paused after unconfirmed identity calls."""
    rows = conn.execute(
        "SELECT n.id, n.relation, n.tz, n.call_day, n.call_hour FROM narrators n JOIN families f ON f.id = n.family_id "
        "WHERE n.phone_e164 IS NOT NULL AND n.phone_e164 != '' AND n.call_day IS NOT NULL AND n.call_hour IS NOT NULL "
        "AND f.slug != ? ORDER BY n.id",
        (GUESTBOOK_SLUG,),
    ).fetchall()
    out: list[Narrator] = []
    for r in rows:
        if str(r["relation"] or "").casefold() in RESERVED_RELATIONS:
            continue
        local = local_time(now_utc, r["tz"])
        if local is None or local.weekday() != int(r["call_day"]) or local.hour != int(r["call_hour"]):
            continue
        if recently_called(conn, int(r["id"]), now_utc) or paused(conn, int(r["id"])):
            continue
        out.append(load_narrator(conn, int(r["id"])))
    return out


def outbound_dedupe(narrator: Narrator, now_utc: datetime) -> str:
    local = local_time(now_utc, narrator.tz) or as_utc(now_utc)
    return f"outbound:{narrator.id}:{local.date().isoformat()}"


def wake(conn: sqlite3.Connection, now_utc: datetime) -> WakeReport:
    """Queue the work of one wake: a conversation poll, a Box sync per family with a folder, and an outbound
    call per due narrator. Runs nothing itself."""
    report = WakeReport()
    jobs.enqueue(conn, jobs.POLL, {}, dedupe_key="poll")
    report.poll = True
    for row in conn.execute("SELECT id FROM families WHERE box_folder_id IS NOT NULL ORDER BY id").fetchall():
        family_id = int(row[0])
        jobs.enqueue(conn, jobs.BOXSYNC, {"family_id": family_id}, dedupe_key=f"boxsync:{family_id}")
        report.boxsync.append(family_id)
    stamp = int(as_utc(now_utc).timestamp())
    for narrator in due(conn, now_utc):
        jobs.enqueue(
            conn,
            jobs.OUTBOUND,
            {"narrator_id": narrator.id, "due_unix": stamp},
            dedupe_key=outbound_dedupe(narrator, now_utc),
        )
        report.outbound.append(narrator.id)
    log.info("wake: %d calls due, %d families to sync", len(report.outbound), len(report.boxsync))
    return report
