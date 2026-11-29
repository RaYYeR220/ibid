"""Read back what the family changed in their Box folder, act on it, and never overwrite their edits.

Phone numbers in family.md start unverified (and a changed or re-entered number starts over): Ibid routes
inbound calls by a number only after the narrator confirmed their name on a call Ibid placed to it (see
pipeline.ingest). A number another family already holds is refused. When a call reached a wrong number, or
identity calls kept ending without a result, Ibid stops calling that narrator and says so. Only an edit to
that narrator's own line in family.md (compared with the text Ibid last synced) re-enters the number or lifts
the pause; an edit elsewhere in the file does not.

The Home line in family.md is the family's town: the weather route looks there when a story names no place.
family.md is the only source of it once read (a line removed or unusable clears it), and a new or changed Home
re-checks the weather claims that found no record for want of a place.

What Ibid has to tell the family (lines it could not use, a wrong number, a paused narrator, a call it set
aside, a chapter or book it would not overwrite) goes under "Notes from Ibid" at the end of review.md,
written with the same If-Match as the rest of that file.
"""

import hashlib
import json
import logging
import re
import sqlite3
from dataclasses import asdict, dataclass, field

from pydantic import BaseModel

from ibid import db, familyfile, jobs
from ibid.context import Ctx
from ibid.db import transaction
from ibid.familyfile import NarratorLine, QuestionLine, flat
from ibid.gateway import GatewayError
from ibid.models import Family
from ibid.pipeline import chapter as chapter_md
from ibid.pipeline import memory, reviews
from ibid.pipeline.book import is_held
from ibid.pipeline.publishing import baselines, blocked_key, book_blocked_key, book_key
from ibid.pipeline.rows import (
    GUESTBOOK_SLUG,
    denied_key,
    is_guestbook,
    load_story,
    parked_calls,
    paused_key,
    phone_key,
    survivor,
    unconfirmed_key,
)
from ibid.providers.box import BoxConflict, BoxItem

log = logging.getLogger(__name__)

CLAIMED_ELSEWHERE = "number already belongs to another family"
DENIED_NUMBER = (
    "Ibid called {name}'s number{when} and the person who answered said this is a wrong number, so Ibid "
    "stopped calling it. Please check {name}'s number in family.md; if you're sure it is right, re-enter it "
    "(edit {name}'s line) and Ibid will try it again."
)
PAUSED_NOTE = (
    "Ibid tried {name}'s number {tries} in a row and could not confirm it reaches {name}, so Ibid has stopped "
    "calling it for now. Edit {name}'s line in family.md to try again."
)
UNUSED_LINE_NOTE = "Ibid could not use this line in {file}: {line}"
PARKED_NOTES = {
    "unverified": (
        "A call on {day} came from a number in family.md that nobody has confirmed yet on a call Ibid placed, "
        "so Ibid set it aside instead of adding it to the book."
    ),
    "expired": (
        "A call on {day}{who} reached Ibid after its sign-in had expired, so Ibid set it aside instead of adding "
        "it to the book."
    ),
}
PARKED_NOTE = "A call on {day} was set aside instead of being added to the book: {reason}."
PARKED_TAIL = " Ibid's operator can file it under the right person."
BLOCKED_CHAPTER_NOTE = 'Chapter "{title}": {reason}.'
BLOCKED_BOOK_NOTE = "The book: {reason}."
DAY_NAMES = {number: day.capitalize() for day, number in familyfile.DAYS.items()}
NARRATOR_FIELDS = ("relation", "phone_e164", "tz", "call_day", "call_hour")
_CHAPTER_PATH = re.compile(rf"^{re.escape(chapter_md.CHAPTERS_FOLDER)}/(\d+)-")
_RENDER_TRAILER = re.compile(r"<!--\s*ibid:story=(\d+)\s+sha=([0-9a-f]{64})\s*-->\s*$")
CORRECTIONS_INSTRUCTIONS = (
    "A family member edited a chapter of their family book. BEFORE is the chapter as Ibid wrote it; "
    "AFTER is the family's version. List every fact the family changed: field (what the fact is "
    "about), was (the BEFORE version), now (the AFTER version). Ignore changes to wording, spelling, "
    "punctuation, layout and footnote markers. Return an empty list when no fact changed."
)


class Correction(BaseModel):
    field: str
    was: str
    now: str


class CorrectionsOut(BaseModel):
    corrections: list[Correction]


@dataclass
class SyncReport:
    changed_files: list[str] = field(default_factory=list)
    narrators_upserted: int = 0
    questions_added: int = 0
    questions_withdrawn: int = 0
    reviews_resolved: int = 0
    corrections: int = 0
    research_queued: int = 0
    unparsed_lines: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class FamilyFolder:
    root: str
    chapters: str
    held: str
    files: dict[str, BoxItem]


@dataclass(frozen=True)
class _Read:
    text: str
    sha1: str


def report_key(family_id: int) -> str:
    return f"boxsync.report:{family_id}"


def family_text_key(family_id: int) -> str:
    """kv: the family.md text Ibid last synced, to tell which narrator lines the family edited."""
    return f"boxsync.family_text:{family_id}"


def marked_key(family_id: int) -> str:
    return f"questions.marked:{family_id}"


def unused_lines_key(family_id: int) -> str:
    """kv: the lines of family.md and questions.md Ibid could not use, per file, as last read."""
    return f"boxsync.unused:{family_id}"


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _row(conn: sqlite3.Connection, path: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute("SELECT * FROM box_files WHERE path=?", (path,)).fetchone()
    return row


def _track(ctx: Ctx, path: str, item_id: str, etag: str | None, sha1: str, text: str) -> None:
    ctx.conn.execute(
        "INSERT INTO box_files(path, box_id, etag, sha1, last_seen_text_hash, synced_at) VALUES(?,?,?,?,?,?) "
        "ON CONFLICT(path) DO UPDATE SET box_id=excluded.box_id, etag=excluded.etag, sha1=excluded.sha1, "
        "last_seen_text_hash=excluded.last_seen_text_hash, synced_at=excluded.synced_at",
        (path, item_id, etag, sha1, hashlib.sha256(text.encode("utf-8")).hexdigest(), ctx.clock().isoformat()),
    )


def _unchanged(conn: sqlite3.Connection, path: str, row: sqlite3.Row | None, item: BoxItem) -> bool:
    """Same content as Ibid last saw. A new version with identical content only refreshes the etag.
    Callers skip items Box listed without a sha1: their content cannot be compared."""
    if row is None or row["box_id"] != item.id or row["sha1"] != item.sha1:
        return False
    if item.etag and item.etag != row["etag"]:
        conn.execute("UPDATE box_files SET etag=? WHERE path=?", (item.etag, path))
    return True


async def _read(ctx: Ctx, item: BoxItem) -> _Read | None:
    """The listed version's text; None when it changed again between listing and download."""
    data = await ctx.box.download(item.id)
    sha = _sha1(data)
    if sha != item.sha1:
        return None
    return _Read(data.decode("utf-8", errors="replace"), sha)


def family_file_template(family: Family) -> str:
    """family.md as Ibid first writes it, with the family's Home when Ibid knows it; the guestbook's names
    nobody and no home (guests are never phoned and come from anywhere)."""
    if is_guestbook(family):
        return familyfile.GUESTBOOK_TEMPLATE
    return familyfile.family_template(family.name, family.home_place)


def _templates(family: Family) -> dict[str, str]:
    return {
        familyfile.FAMILY_FILE: family_file_template(family),
        familyfile.QUESTIONS_FILE: familyfile.QUESTIONS_TEMPLATE,
        familyfile.REVIEW_FILE: familyfile.render_review([]),
    }


async def ensure_family_folder(ctx: Ctx, family: Family) -> FamilyFolder:
    """chapters/, Held for review/ and the family's three files, each created only when missing."""
    if not family.box_folder_id:
        raise ValueError(f"family {family.slug} has no Box folder")
    root = family.box_folder_id
    chapters = await ctx.box.ensure_folder(root, chapter_md.CHAPTERS_FOLDER)
    held = await ctx.box.ensure_folder(root, chapter_md.HELD_FOLDER)
    files = {i.name: i for i in await ctx.box.list_folder(root) if i.type == "file"}
    for name, text in _templates(family).items():
        if name in files:
            continue
        data = text.encode("utf-8")
        try:
            item = await ctx.box.upload(root, name, data)
        except GatewayError as exc:
            if exc.status != 409:
                raise
            continue
        _track(ctx, book_key(family.id, name), item.id, item.etag, _sha1(data), text)
        if name == familyfile.FAMILY_FILE:
            db.kv_set(ctx.conn, family_text_key(family.id), text)
        files[name] = item
    return FamilyFolder(root, chapters, held, files)


async def sync(ctx: Ctx, family: Family) -> SyncReport:
    folder = await ensure_family_folder(ctx, family)
    report = SyncReport()
    await _sync_family(ctx, family, folder, report)
    report.notes = [*denied_notes(ctx.conn, family), *paused_notes(ctx.conn, family)]
    await _sync_questions(ctx, family, folder, report)
    await _sync_reviews(ctx, family, folder, report)
    await _sync_chapters(ctx, family, folder, report)
    if report != SyncReport():
        db.kv_set(ctx.conn, report_key(family.id), json.dumps(asdict(report)))
    await _flush_memory(ctx, family)
    return report


# family.md


async def _sync_family(ctx: Ctx, family: Family, folder: FamilyFolder, report: SyncReport) -> None:
    """Narrator lines and the Home line from family.md. Never for the guestbook: its callers are guests and
    nobody is phoned from it, so a name, number or home written there is not read at all."""
    if is_guestbook(family):
        return
    name = familyfile.FAMILY_FILE
    path = book_key(family.id, name)
    item = folder.files.get(name)
    if item is None or not item.sha1 or _unchanged(ctx.conn, path, _row(ctx.conn, path), item):
        return
    got = await _read(ctx, item)
    if got is None:
        return
    parsed = familyfile.parse_family(got.text)
    with transaction(ctx.conn):
        edited = _edited_lines(ctx.conn, family, parsed.narrators)
        changed, rejected = _upsert_narrators(ctx.conn, family, parsed.narrators, edited)
        queued = _set_home(ctx.conn, family, parsed.home)
        _track(ctx, path, item.id, item.etag, got.sha1, got.text)
        db.kv_set(ctx.conn, family_text_key(family.id), got.text)
    report.narrators_upserted += changed
    report.research_queued += queued
    report.changed_files.append(name)
    report.unparsed_lines.extend(f"{name}: {line}" for line in [*parsed.unparsed, *rejected])
    _remember_unused(ctx.conn, family, name, [*parsed.unparsed, *rejected])


def _set_home(conn: sqlite3.Connection, family: Family, home: str | None) -> int:
    """Store the family's Home as family.md now gives it (none when the line is gone or unusable, so a footnote
    never names a home the file no longer gives). A new or changed Home queues research again for the
    family's weather claims that named no place and found no record; returns how many were queued."""
    row = conn.execute("SELECT home_place FROM families WHERE id=?", (family.id,)).fetchone()
    if row is None or row[0] == home:
        return 0
    conn.execute("UPDATE families SET home_place=? WHERE id=?", (home, family.id))
    return 0 if home is None else _recheck_weather(conn, family)


def _recheck_weather(conn: sqlite3.Connection, family: Family) -> int:
    """Weather claims that finished (or failed) without a record because the narrator named no place go back
    to pending with a research job; research then looks them up at the family's Home. A claim that named a
    place, has evidence, is waiting already, or went another route is left alone."""
    rows = conn.execute(
        "SELECT c.id, c.where_text FROM claims c JOIN stories s ON s.id = c.story_id "
        "WHERE s.family_id=? AND c.route='weather' AND c.status IN ('done', 'error') "
        "AND NOT EXISTS (SELECT 1 FROM evidence e WHERE e.claim_id = c.id) ORDER BY c.id",
        (family.id,),
    ).fetchall()
    ids = [int(r["id"]) for r in rows if not str(r["where_text"] or "").strip()]
    for claim_id in ids:
        conn.execute("UPDATE claims SET status='pending', error=NULL WHERE id=?", (claim_id,))
        jobs.enqueue(conn, jobs.RESEARCH, {"claim_id": claim_id}, dedupe_key=f"research:{claim_id}")
    return len(ids)


def _family_rows(conn: sqlite3.Connection, family: Family) -> list[sqlite3.Row]:
    """The family's own narrators (not the guest and household stand-ins Ibid creates)."""
    rows = conn.execute("SELECT * FROM narrators WHERE family_id=? ORDER BY id", (family.id,)).fetchall()
    return [r for r in rows if str(r["relation"] or "").casefold() not in familyfile.RESERVED_RELATIONS]


def _edited_lines(conn: sqlite3.Connection, family: Family, lines: list[NarratorLine]) -> set[str]:
    """Names (casefolded) whose line differs from the family.md text Ibid last synced; none when Ibid has
    no record of that text."""
    before_text = db.kv_get(conn, family_text_key(family.id))
    if before_text is None:
        return set()
    before = {n.name.casefold(): n.line for n in familyfile.parse_family(before_text).narrators}
    return {n.name.casefold() for n in lines if before.get(n.name.casefold()) != n.line}


def _note(conn: sqlite3.Connection, key: str) -> dict[str, object] | None:
    raw = db.kv_get(conn, key)
    if raw is None:
        return None
    try:
        note = json.loads(raw)
    except ValueError:
        return {}
    return note if isinstance(note, dict) else {}


def paused_notes(conn: sqlite3.Connection, family: Family) -> list[str]:
    """One line per narrator Ibid stopped calling after identity calls without a result."""
    out: list[str] = []
    rows = conn.execute("SELECT id, name, call_day FROM narrators WHERE family_id=? ORDER BY id", (family.id,))
    for r in rows.fetchall():
        note = _note(conn, paused_key(int(r["id"])))
        if note is None:
            continue
        count = note.get("count")
        count = count if isinstance(count, int) and not isinstance(count, bool) else 3
        day = DAY_NAMES.get(r["call_day"]) if r["call_day"] is not None else None
        tries = f"on {count} {day}s" if day else f"{count} times"
        out.append(PAUSED_NOTE.format(name=flat(str(r["name"])), tries=tries))
    return out


def denied_notes(conn: sqlite3.Connection, family: Family) -> list[str]:
    """One line per narrator whose number turned out to be a wrong number, until the family enters one again."""
    out: list[str] = []
    for r in conn.execute("SELECT id, name FROM narrators WHERE family_id=? ORDER BY id", (family.id,)).fetchall():
        note = _note(conn, denied_key(int(r["id"])))
        if note is None:
            continue
        day = str(note.get("at") or "")[:10]
        out.append(DENIED_NUMBER.format(name=flat(str(r["name"])), when=f" on {day}" if day else ""))
    return out


def _remember_unused(conn: sqlite3.Connection, family: Family, name: str, lines: list[str]) -> None:
    stored = _note(conn, unused_lines_key(family.id)) or {}
    stored[name] = list(dict.fromkeys(lines))
    db.kv_set(conn, unused_lines_key(family.id), json.dumps(stored))


def _unused_notes(conn: sqlite3.Connection, family: Family) -> list[str]:
    stored = _note(conn, unused_lines_key(family.id)) or {}
    out: list[str] = []
    for name in (familyfile.FAMILY_FILE, familyfile.QUESTIONS_FILE):
        lines = stored.get(name)
        if isinstance(lines, list):
            out += [UNUSED_LINE_NOTE.format(file=name, line=str(line)) for line in lines]
    return out


def _parked_notes(conn: sqlite3.Connection, family: Family) -> list[str]:
    """Calls Ibid set aside that may be this family's (a wrong number has its own note)."""
    out: list[str] = []
    for p in parked_calls(conn):
        if p.family_id != family.id or p.kind == "denied":
            continue
        day = str(p.started_at or "")[:10] or "an earlier day"
        who = ""
        if p.narrator_id is not None:
            row = conn.execute("SELECT name FROM narrators WHERE id=?", (p.narrator_id,)).fetchone()
            who = "" if row is None else f" with {flat(str(row[0]))}"
        text = PARKED_NOTES.get(p.kind or "", PARKED_NOTE).format(day=day, who=who, reason=p.reason)
        out.append(text + PARKED_TAIL)
    return out


def _blocked_notes(conn: sqlite3.Connection, family: Family) -> list[str]:
    out: list[str] = []
    for r in conn.execute("SELECT id, title FROM stories WHERE family_id=? ORDER BY id", (family.id,)).fetchall():
        reason = db.kv_get(conn, blocked_key(int(r["id"])))
        if reason:
            out.append(BLOCKED_CHAPTER_NOTE.format(title=flat(str(r["title"])), reason=flat(reason).rstrip(".")))
    reason = db.kv_get(conn, book_blocked_key(family.id))
    if reason:
        out.append(BLOCKED_BOOK_NOTE.format(reason=flat(reason).rstrip(".")))
    return out


def family_notes(conn: sqlite3.Connection, family: Family) -> list[str]:
    """Everything Ibid has to tell this family, and only this family, each once."""
    notes = [
        *_unused_notes(conn, family),
        *denied_notes(conn, family),
        *paused_notes(conn, family),
        *_parked_notes(conn, family),
        *_blocked_notes(conn, family),
    ]
    return list(dict.fromkeys(notes))


def _claimed_elsewhere(conn: sqlite3.Connection, family: Family, phone: str) -> bool:
    """Another family holds this number (a number left on a guestbook row is never used, so it holds nothing)."""
    rows = conn.execute(
        "SELECT n.phone_e164 FROM narrators n JOIN families f ON f.id = n.family_id "
        "WHERE n.family_id != ? AND n.phone_e164 IS NOT NULL AND f.slug != ?",
        (family.id, GUESTBOOK_SLUG),
    )
    return any(phone_key(r[0]) == phone for r in rows)


def _upsert_narrators(
    conn: sqlite3.Connection, family: Family, lines: list[NarratorLine], edited: set[str]
) -> tuple[int, list[str]]:
    """Insert or update by name (case-insensitive); only fields the line gives are written, none removed.

    A number another family already holds is refused. A line whose number belongs to a narrator of this
    family whose name is no longer in the file renames that narrator. A new or re-entered number starts
    unverified and clears a wrong-number note. A narrator whose number was a wrong number keeps no number
    until their line is edited (edited: casefolded names); editing the line also lifts a pause. Returns
    (rows changed, refused lines).
    """
    changed = 0
    refused: list[str] = []
    names = {line.name.casefold() for line in lines}
    for line in lines:
        phone = phone_key(line.phone_e164)
        if phone and _claimed_elsewhere(conn, family, phone):
            refused.append(f"{line.line} ({CLAIMED_ELSEWHERE})")
            continue
        rows = _family_rows(conn, family)
        row = next((r for r in rows if str(r["name"]).casefold() == line.name.casefold()), None)
        given = {k: getattr(line, k) for k in NARRATOR_FIELDS if getattr(line, k) is not None}
        if row is None and phone:
            row = next(
                (
                    r
                    for r in rows
                    if phone_key(r["phone_e164"]) == phone and str(r["name"]).casefold() not in names
                ),
                None,
            )
            if row is not None:
                given = {"name": line.name, **given}
        if row is None:
            cols = ["family_id", "name", *given]
            conn.execute(
                f"INSERT INTO narrators({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                (family.id, line.name, *given.values()),
            )
            changed += 1
            continue
        rid = int(row["id"])
        touched = line.name.casefold() in edited
        if not touched and db.kv_get(conn, denied_key(rid)) is not None:
            given.pop("phone_e164", None)
        if touched:
            db.kv_delete(conn, paused_key(rid))
            db.kv_delete(conn, unconfirmed_key(rid))
        diff: dict[str, object] = {k: v for k, v in given.items() if row[k] != v}
        if "phone_e164" in given and phone_key(row["phone_e164"]) != phone:
            diff["phone_verified_at"] = None
            for key in (denied_key(rid), paused_key(rid), unconfirmed_key(rid)):
                db.kv_delete(conn, key)
        if diff:
            conn.execute(
                f"UPDATE narrators SET {', '.join(f'{k}=?' for k in diff)} WHERE id=?", (*diff.values(), row["id"])
            )
            changed += 1
    return changed, refused


# questions.md


@dataclass(frozen=True)
class _Askable:
    id: int
    name: str
    callable: bool


def _askable(conn: sqlite3.Connection, family: Family) -> list[_Askable]:
    return [_Askable(int(r["id"]), str(r["name"]), bool(r["phone_e164"])) for r in _family_rows(conn, family)]


def _targets(narrators: list[_Askable], line: QuestionLine) -> list[int]:
    return [n.id for n in narrators if line.narrator is None or n.name == line.narrator]


def _expected(narrators: list[_Askable], line: QuestionLine) -> list[int]:
    """Narrators who must have been asked before a line counts as asked. A family-wide question
    waits only for narrators Ibid can phone (unless none can be)."""
    targets = [n for n in narrators if line.narrator is None or n.name == line.narrator]
    if line.narrator is None and any(n.callable for n in targets):
        targets = [n for n in targets if n.callable]
    return [n.id for n in targets]


def _matching(conn: sqlite3.Connection, narrator_id: int, norm: str) -> list[sqlite3.Row]:
    rows = conn.execute("SELECT * FROM questions WHERE narrator_id=? ORDER BY id", (narrator_id,)).fetchall()
    return [r for r in rows if familyfile.normalise_question(r["text"]) == norm]


def _add_questions(conn: sqlite3.Connection, narrators: list[_Askable], lines: list[QuestionLine]) -> int:
    added = 0
    for line in lines:
        if line.asked:
            continue
        norm = familyfile.normalise_question(line.text)
        for nid in _targets(narrators, line):
            if not _matching(conn, nid, norm):
                conn.execute("INSERT INTO questions(narrator_id, text, source) VALUES(?,?,'family')", (nid, line.text))
                added += 1
    return added


def _withdraw_questions(conn: sqlite3.Connection, narrators: list[_Askable], lines: list[QuestionLine]) -> int:
    """Drop the family's unasked questions no open line asks any more; asked ones stay as history."""
    wanted: dict[int, set[str]] = {n.id: set() for n in narrators}
    for line in lines:
        if not line.asked:
            for nid in _targets(narrators, line):
                wanted[nid].add(familyfile.normalise_question(line.text))
    dropped = 0
    for n in narrators:
        rows = conn.execute(
            "SELECT id, text FROM questions WHERE narrator_id=? AND source='family' AND asked_call_id IS NULL",
            (n.id,),
        ).fetchall()
        for r in rows:
            if familyfile.normalise_question(r["text"]) not in wanted[n.id]:
                conn.execute("DELETE FROM questions WHERE id=?", (r["id"],))
                dropped += 1
    return dropped


def _marked(conn: sqlite3.Connection, family: Family) -> set[int]:
    return set(json.loads(db.kv_get(conn, marked_key(family.id)) or "[]"))


def _add_marked(conn: sqlite3.Connection, family: Family, ids: set[int]) -> None:
    if ids:
        db.kv_set(conn, marked_key(family.id), json.dumps(sorted(_marked(conn, family) | ids)))


def _asked_unmarked(conn: sqlite3.Connection, family: Family) -> set[int]:
    rows = conn.execute(
        "SELECT q.id FROM questions q JOIN narrators n ON n.id = q.narrator_id "
        "WHERE n.family_id=? AND q.source='family' AND q.asked_call_id IS NOT NULL",
        (family.id,),
    )
    return {int(r[0]) for r in rows} - _marked(conn, family)


def _asked_on(conn: sqlite3.Connection, rows: list[sqlite3.Row], fallback: str) -> str:
    dates: list[str] = []
    for r in rows:
        call = conn.execute("SELECT started_at FROM calls WHERE id=?", (r["asked_call_id"],)).fetchone()
        if call is not None and call["started_at"]:
            dates.append(str(call["started_at"])[:10])
    return max(dates, default=fallback)


def _marks(
    ctx: Ctx, narrators: list[_Askable], lines: list[QuestionLine], pending: set[int]
) -> tuple[dict[int, str], set[int], set[int]]:
    """Lines whose questions were all asked (with the date), their question ids, and pending ids no open line holds."""
    marks: dict[int, str] = {}
    marked: set[int] = set()
    covered: set[int] = set()
    fallback = ctx.clock().date().isoformat()
    for line in lines:
        if line.asked:
            continue
        norm = familyfile.normalise_question(line.text)
        rows = [r for nid in _targets(narrators, line) for r in _matching(ctx.conn, nid, norm)]
        expected = set(_expected(narrators, line))
        must = [r for r in rows if r["narrator_id"] in expected]
        ids = {int(r["id"]) for r in rows}
        covered |= ids
        if must and all(r["asked_call_id"] is not None for r in must):
            marks[line.index] = _asked_on(ctx.conn, must, fallback)
            marked |= ids
    return marks, marked, pending - covered


async def _sync_questions(ctx: Ctx, family: Family, folder: FamilyFolder, report: SyncReport) -> None:
    conn = ctx.conn
    name = familyfile.QUESTIONS_FILE
    path = book_key(family.id, name)
    item = folder.files.get(name)
    if item is None or not item.sha1:
        return
    changed = not _unchanged(conn, path, _row(conn, path), item)
    pending = _asked_unmarked(conn, family)
    if not changed and not pending:
        return
    got = await _read(ctx, item)
    if got is None:
        return
    narrators = _askable(conn, family)
    lines, unparsed = familyfile.parse_questions(got.text, [n.name for n in narrators])
    if changed:
        with transaction(conn):
            report.questions_added += _add_questions(conn, narrators, lines)
            report.questions_withdrawn += _withdraw_questions(conn, narrators, lines)
        report.changed_files.append(name)
        report.unparsed_lines.extend(f"{name}: {line}" for line in unparsed)
        _remember_unused(conn, family, name, unparsed)
    marks, marked, gone = _marks(ctx, narrators, lines, pending)
    text = familyfile.mark_asked(got.text, marks)
    if text != got.text and item.etag:
        data = text.encode("utf-8")
        try:
            new = await ctx.box.upload_version(item.id, data, if_match_etag=item.etag)
        except BoxConflict:
            log.info("questions.md for family %s changed while marking asked questions; next sync", family.id)
            _track(ctx, path, item.id, item.etag, got.sha1, got.text)
            return
        with transaction(conn):
            _track(ctx, path, new.id, new.etag, _sha1(data), text)
            _add_marked(conn, family, marked | gone)
        return
    with transaction(conn):
        _track(ctx, path, item.id, item.etag, got.sha1, got.text)
        _add_marked(conn, family, gone if marks else marked | gone)


# review.md


async def _sync_reviews(ctx: Ctx, family: Family, folder: FamilyFolder, report: SyncReport) -> None:
    conn = ctx.conn
    name = familyfile.REVIEW_FILE
    path = book_key(family.id, name)
    item = folder.files.get(name)
    if item is None or not item.sha1:
        return
    current = item.sha1
    if not _unchanged(conn, path, _row(conn, path), item):
        got = await _read(ctx, item)
        if got is None:
            return
        report.changed_files.append(name)
        answers = familyfile.parse_review(got.text)
        shown = familyfile.review_prompts(got.text)
        report.reviews_resolved += await reviews.apply_answers(ctx, family, answers, shown)
        _track(ctx, path, item.id, item.etag, got.sha1, got.text)
        current = got.sha1
    desired = familyfile.render_review(reviews.open_reviews(conn, family), family_notes(conn, family))
    data = desired.encode("utf-8")
    if _sha1(data) == current or not item.etag:
        return
    try:
        new = await ctx.box.upload_version(item.id, data, if_match_etag=item.etag)
    except BoxConflict:
        log.info("review.md for family %s changed while Ibid was rewriting it; next sync", family.id)
        return
    _track(ctx, path, new.id, new.etag, _sha1(data), desired)


async def _flush_memory(ctx: Ctx, family: Family) -> None:
    """Re-file moved tellings in Pinecone under their new story; kept in kv until it succeeds."""
    conn = ctx.conn
    key = reviews.reupsert_key(family.id)
    raw = db.kv_get(conn, key)
    if not raw:
        return
    done: set[int] = set()
    if family.pinecone_ns:
        for telling_id in json.loads(raw):
            r = conn.execute(
                "SELECT id, story_id, narrator_id, text FROM tellings WHERE id=?", (telling_id,)
            ).fetchone()
            if r is not None:
                await memory.remember(
                    ctx.pinecone, family, r["text"], int(r["story_id"]), int(r["id"]), int(r["narrator_id"] or 0)
                )
            done.add(int(telling_id))
    else:
        done = set(json.loads(raw))
    with transaction(conn):
        left = set(json.loads(db.kv_get(conn, key) or "[]")) - done
        if left:
            db.kv_set(conn, key, json.dumps(sorted(left)))
        else:
            db.kv_delete(conn, key)


# chapters/*.md


def _chapter_story(conn: sqlite3.Connection, family: Family, path: str) -> int | None:
    m = _CHAPTER_PATH.match(path)
    if m is None:
        return None
    row = conn.execute("SELECT id FROM stories WHERE id=? AND family_id=?", (int(m.group(1)), family.id)).fetchone()
    return None if row is None else int(row[0])


async def _sync_chapters(ctx: Ctx, family: Family, folder: FamilyFolder, report: SyncReport) -> None:
    conn = ctx.conn
    accepted = False
    for item in sorted(await ctx.box.list_folder(folder.chapters), key=lambda i: i.name):
        if item.type != "file" or not item.sha1:
            continue
        row = conn.execute(
            "SELECT * FROM box_files WHERE box_id=? AND path LIKE ?", (item.id, f"{chapter_md.CHAPTERS_FOLDER}/%")
        ).fetchone()
        if row is None or _unchanged(conn, row["path"], row, item):
            continue
        story_id = _chapter_story(conn, family, str(row["path"]))
        if story_id is None:
            continue
        found = await _accept_chapter(ctx, str(row["path"]), item, story_id)
        if found is None:
            continue
        report.changed_files.append(str(row["path"]))
        report.corrections += found
        accepted = True
    if accepted:
        jobs.enqueue(conn, jobs.BOOK, {"family_id": family.id}, dedupe_key=f"book:{family.id}")


def _detail(c: Correction) -> str:
    now, was, about = flat(c.now), flat(c.was), flat(c.field)
    if not now or now == was:
        return ""
    text = f"{about}: {now}" if about else now
    return f"{text} (the chapter said {was})" if was else text


async def _corrections(ctx: Ctx, before: str, after: str) -> list[Correction]:
    messages = [
        {"role": "system", "content": CORRECTIONS_INSTRUCTIONS},
        {"role": "user", "content": f"BEFORE:\n{before.strip()}\n\nAFTER:\n{after.strip()}"},
    ]
    out = await ctx.ollama.chat_json(messages, ctx.settings.models.extract, CorrectionsOut)
    return out.corrections


def _ibid_wrote(conn: sqlite3.Connection, story_id: int, text: str) -> bool:
    """text is exactly a chapter or placeholder Ibid rendered (a write whose record was lost)."""
    m = _RENDER_TRAILER.search(text)
    if m is not None and int(m.group(1)) == story_id:
        if hashlib.sha256(text[: m.start()].encode("utf-8")).hexdigest() == m.group(2):
            return True
    story = load_story(conn, story_id)
    survivor_title = None
    if story.merged_into is not None:
        row = conn.execute("SELECT title FROM stories WHERE id=? AND status='active'", (story.merged_into,)).fetchone()
        survivor_title = None if row is None else str(row[0])
    own = {
        chapter_md.placeholder(story),
        chapter_md.merged_placeholder(story, None),
        chapter_md.merged_placeholder(story, survivor_title),
    }
    return text in own


async def _accept_chapter(ctx: Ctx, path: str, item: BoxItem, story_id: int) -> int | None:
    """A person edited this chapter: record their corrections, hand the chapter to the family, take
    their text as the new baseline. Returns the number of corrections stored, None to retry later."""
    conn = ctx.conn
    got = await _read(ctx, item)
    if got is None:
        return None
    by_family = not _ibid_wrote(conn, story_id, got.text)
    before = chapter_md.load_baseline(baselines(ctx), story_id)
    found: list[Correction] = []
    if by_family and before is not None and not is_held(before) and before != got.text:
        found = await _corrections(ctx, before, got.text)
    target = survivor(conn, story_id) or story_id
    with transaction(conn):
        have = {
            r[0] for r in conn.execute("SELECT text FROM details WHERE story_id=? AND source='family'", (target,))
        }
        texts = [t for t in dict.fromkeys(_detail(c) for c in found) if t and t not in have]
        conn.executemany(
            "INSERT INTO details(story_id, telling_id, text, first_seen_call_id, source) "
            "VALUES(?, NULL, ?, NULL, 'family')",
            [(target, t) for t in texts],
        )
        if by_family:
            db.kv_set(conn, chapter_md.family_owned_key(story_id), "1")
        _track(ctx, path, item.id, item.etag, got.sha1, got.text)
        if db.kv_get(conn, blocked_key(story_id)) is not None:
            jobs.enqueue(conn, jobs.CHAPTER, {"story_id": story_id}, dedupe_key=f"chapter:{story_id}")
    chapter_md.save_baseline(baselines(ctx), story_id, got.text)
    return len(texts)
