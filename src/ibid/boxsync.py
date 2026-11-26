"""Read back what the family changed in their Box folder, act on it, and never overwrite their edits."""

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
from ibid.pipeline import memory, privacy
from ibid.pipeline.book import is_held
from ibid.pipeline.publishing import baselines, blocked_key, book_key
from ibid.pipeline.rows import load_story, survivor
from ibid.providers.box import BoxConflict, BoxItem

log = logging.getLogger(__name__)

GUEST_RELATION = "guest"
NARRATOR_FIELDS = ("relation", "phone_e164", "tz", "call_day", "call_hour")
_CHAPTER_PATH = re.compile(rf"^{re.escape(chapter_md.CHAPTERS_FOLDER)}/(\d+)-")
_PROMPT_P = re.compile(r"\(p=([0-9]*\.?[0-9]+)\)\s*$")
_RENDER_TRAILER = re.compile(r"<!--\s*ibid:story=(\d+)\s+sha=([0-9a-f]{64})\s*-->\s*$")
_OPEN_REVIEWS = (
    "SELECT r.* FROM reviews r JOIN stories s ON s.id = r.candidate_story_id "
    "WHERE s.family_id=? AND r.status='open' AND (r.box_line_key LIKE 'privacy-%' "
    "OR (r.box_line_key LIKE 'review-%' AND r.telling_id IS NOT NULL))"
)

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
    reviews_resolved: int = 0
    corrections: int = 0
    unparsed_lines: list[str] = field(default_factory=list)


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


def reupsert_key(family_id: int) -> str:
    return f"memory.reupsert:{family_id}"


def marked_key(family_id: int) -> str:
    return f"questions.marked:{family_id}"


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


def _templates(family: Family) -> dict[str, str]:
    return {
        familyfile.FAMILY_FILE: familyfile.family_template(family.name),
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
        files[name] = item
    return FamilyFolder(root, chapters, held, files)


async def sync(ctx: Ctx, family: Family) -> SyncReport:
    folder = await ensure_family_folder(ctx, family)
    report = SyncReport()
    await _sync_family(ctx, family, folder, report)
    await _sync_questions(ctx, family, folder, report)
    await _sync_reviews(ctx, family, folder, report)
    await _sync_chapters(ctx, family, folder, report)
    if report != SyncReport():
        db.kv_set(ctx.conn, report_key(family.id), json.dumps(asdict(report)))
    await _flush_memory(ctx, family)
    return report


# family.md


async def _sync_family(ctx: Ctx, family: Family, folder: FamilyFolder, report: SyncReport) -> None:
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
        report.narrators_upserted += _upsert_narrators(ctx.conn, family, parsed.narrators)
        _track(ctx, path, item.id, item.etag, got.sha1, got.text)
    report.changed_files.append(name)
    report.unparsed_lines.extend(f"{name}: {line}" for line in parsed.unparsed)


def _upsert_narrators(conn: sqlite3.Connection, family: Family, lines: list[NarratorLine]) -> int:
    """Insert or update by name (case-insensitive); only fields the line gives are written, none removed."""
    changed = 0
    for line in lines:
        rows = conn.execute(
            "SELECT * FROM narrators WHERE family_id=? AND COALESCE(relation, '') != ? ORDER BY id",
            (family.id, GUEST_RELATION),
        ).fetchall()
        row = next((r for r in rows if str(r["name"]).casefold() == line.name.casefold()), None)
        given = {k: getattr(line, k) for k in NARRATOR_FIELDS if getattr(line, k) is not None}
        if row is None:
            cols = ["family_id", "name", *given]
            conn.execute(
                f"INSERT INTO narrators({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                (family.id, line.name, *given.values()),
            )
            changed += 1
            continue
        diff = {k: v for k, v in given.items() if row[k] != v}
        if diff:
            conn.execute(
                f"UPDATE narrators SET {', '.join(f'{k}=?' for k in diff)} WHERE id=?", (*diff.values(), row["id"])
            )
            changed += 1
    return changed


# questions.md


def _askable(conn: sqlite3.Connection, family: Family) -> list[tuple[int, str]]:
    rows = conn.execute(
        "SELECT id, name FROM narrators WHERE family_id=? AND COALESCE(relation, '') != ? ORDER BY id",
        (family.id, GUEST_RELATION),
    ).fetchall()
    return [(int(r["id"]), str(r["name"])) for r in rows]


def _targets(narrators: list[tuple[int, str]], line: QuestionLine) -> list[int]:
    return [nid for nid, name in narrators if line.narrator is None or name == line.narrator]


def _matching(conn: sqlite3.Connection, narrator_id: int, norm: str) -> list[sqlite3.Row]:
    rows = conn.execute("SELECT * FROM questions WHERE narrator_id=? ORDER BY id", (narrator_id,)).fetchall()
    return [r for r in rows if familyfile.normalise_question(r["text"]) == norm]


def _add_questions(conn: sqlite3.Connection, narrators: list[tuple[int, str]], lines: list[QuestionLine]) -> int:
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
    ctx: Ctx, narrators: list[tuple[int, str]], lines: list[QuestionLine], pending: set[int]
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
        ids = {int(r["id"]) for r in rows}
        covered |= ids
        if rows and all(r["asked_call_id"] is not None for r in rows):
            marks[line.index] = _asked_on(ctx.conn, rows, fallback)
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
    lines, unparsed = familyfile.parse_questions(got.text, [n for _, n in narrators])
    if changed:
        with transaction(conn):
            report.questions_added += _add_questions(conn, narrators, lines)
        report.changed_files.append(name)
        report.unparsed_lines.extend(f"{name}: {line}" for line in unparsed)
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


def _open_reviews(conn: sqlite3.Connection, family: Family) -> list[tuple[int, str]]:
    rows = conn.execute(_OPEN_REVIEWS + " ORDER BY r.id", (family.id,)).fetchall()
    return [(int(r["id"]), str(r["prompt"])) for r in rows]


def _open_review(conn: sqlite3.Connection, family: Family, review_id: int) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(_OPEN_REVIEWS + " AND r.id=?", (family.id, review_id)).fetchone()
    return row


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
        for review_id, answer in familyfile.parse_review(got.text).items():
            if answer is not None and await resolve_review(ctx, family, review_id, answer):
                report.reviews_resolved += 1
        _track(ctx, path, item.id, item.etag, got.sha1, got.text)
        current = got.sha1
    desired = familyfile.render_review(_open_reviews(conn, family))
    data = desired.encode("utf-8")
    if _sha1(data) == current or not item.etag:
        return
    try:
        new = await ctx.box.upload_version(item.id, data, if_match_etag=item.etag)
    except BoxConflict:
        log.info("review.md for family %s changed while Ibid was rewriting it; next sync", family.id)
        return
    _track(ctx, path, new.id, new.etag, _sha1(data), desired)


async def resolve_review(ctx: Ctx, family: Family, review_id: int, answer: familyfile.Answer) -> bool:
    """Apply the family's yes/no to one of its open reviews; False when it is not theirs, not open,
    or cannot be applied. Moved tellings are re-filed in Pinecone by the next sync."""
    review = _open_review(ctx.conn, family, review_id)
    return review is not None and await _resolve(ctx, family, review, answer)


async def _resolve(ctx: Ctx, family: Family, review: sqlite3.Row, answer: familyfile.Answer) -> bool:
    key = str(review["box_line_key"] or "")
    if key.startswith("review-"):
        if answer == "yes":
            return await _merge(ctx, family, review)
        with transaction(ctx.conn):
            _close(ctx, review, "no", "skip")
        return True
    if key.startswith("privacy-"):
        if answer == "no":
            _release(ctx, review)
        else:
            with transaction(ctx.conn):
                _close(ctx, review, "yes", "hold")
        return True
    return False


def _close(ctx: Ctx, review: sqlite3.Row, status: str, action: str) -> None:
    ctx.conn.execute(
        "UPDATE reviews SET status=?, resolved_at=? WHERE id=? AND status='open'",
        (status, ctx.clock().isoformat(), review["id"]),
    )
    if review["decision_id"] is not None:
        ctx.jev.record_action(int(review["decision_id"]), action)


def _release(ctx: Ctx, review: sqlite3.Row) -> None:
    """The family said the story may go in the book: make it active, research it, write its chapter."""
    conn = ctx.conn
    story_id = survivor(conn, int(review["candidate_story_id"]))
    with transaction(conn):
        if story_id is not None:
            conn.execute("UPDATE stories SET status='active' WHERE id=? AND status='private'", (story_id,))
            claims = [
                int(r[0])
                for r in conn.execute(
                    "SELECT id FROM claims WHERE story_id=? AND status='skipped_private' ORDER BY id", (story_id,)
                )
            ]
            conn.execute(
                "UPDATE claims SET status='pending' WHERE story_id=? AND status='skipped_private'", (story_id,)
            )
            for claim_id in claims:
                jobs.enqueue(conn, jobs.RESEARCH, {"claim_id": claim_id}, dedupe_key=f"research:{claim_id}")
            jobs.enqueue(conn, jobs.CHAPTER, {"story_id": story_id}, dedupe_key=f"chapter:{story_id}")
        _close(ctx, review, "no", "auto")


async def _merge(ctx: Ctx, family: Family, review: sqlite3.Row) -> bool:
    """Fold the provisional story the review's telling started into the story it was asked about."""
    conn = ctx.conn
    telling = conn.execute("SELECT story_id FROM tellings WHERE id=?", (review["telling_id"],)).fetchone()
    target = survivor(conn, int(review["candidate_story_id"]))
    if telling is None or target is None:
        log.warning("review %s left open: its stories are gone", review["id"])
        return False
    provisional = int(telling["story_id"])
    stories = {
        int(r["id"]): r
        for r in conn.execute(
            "SELECT * FROM stories WHERE id IN (?, ?) AND family_id=?", (provisional, target, family.id)
        )
    }
    if provisional not in stories or target not in stories:
        log.warning("review %s left open: its stories are not in family %s", review["id"], family.id)
        return False
    if provisional == target:
        with transaction(conn):
            _close(ctx, review, "yes", "auto")
        return True
    await ctx.checkpoint(f"before:merge:{review['id']}")
    with transaction(conn):
        moved = [
            int(r[0]) for r in conn.execute("SELECT id FROM tellings WHERE story_id=? ORDER BY id", (provisional,))
        ]
        for table in ("tellings", "details", "claims"):
            conn.execute(f"UPDATE {table} SET story_id=? WHERE story_id=?", (target, provisional))
        conn.execute("UPDATE disagreements SET story_a=? WHERE story_a=?", (target, provisional))
        conn.execute("UPDATE disagreements SET story_b=? WHERE story_b=?", (target, provisional))
        conn.execute("UPDATE stories SET status='merged', merged_into=? WHERE id=?", (target, provisional))
        if "private" in (stories[provisional]["status"], stories[target]["status"]):
            _carry_privacy(conn, stories[provisional], stories[target])
        _close(ctx, review, "yes", "auto")
        _queue_reupsert(conn, family, moved)
        for story_id in (target, provisional):
            jobs.enqueue(conn, jobs.CHAPTER, {"story_id": story_id}, dedupe_key=f"chapter:{story_id}")
    return True


def _carry_privacy(conn: sqlite3.Connection, provisional: sqlite3.Row, target: sqlite3.Row) -> None:
    """Privacy is sticky across a merge: held content keeps the merged story held until the family answers."""
    p = privacy.held_p(conn, int(provisional["id"]))
    title = str(target["title"])
    for r in conn.execute(
        "SELECT id, prompt FROM reviews WHERE candidate_story_id=? AND status='open' "
        "AND box_line_key LIKE 'privacy-%'",
        (provisional["id"],),
    ).fetchall():
        m = _PROMPT_P.search(str(r["prompt"]))
        prompt = privacy.prompt(title, float(m.group(1))) if m else str(r["prompt"])
        conn.execute("UPDATE reviews SET candidate_story_id=?, prompt=? WHERE id=?", (target["id"], prompt, r["id"]))
    if target["status"] != "active":
        return
    conn.execute("UPDATE stories SET status='private' WHERE id=?", (target["id"],))
    asking = conn.execute(
        "SELECT 1 FROM reviews WHERE candidate_story_id=? AND status='open' AND box_line_key LIKE 'privacy-%'",
        (target["id"],),
    ).fetchone()
    if asking is None:
        conn.execute(
            "INSERT INTO reviews(decision_id, prompt, box_line_key, status, candidate_story_id) "
            "VALUES(NULL, ?, ?, 'open', ?)",
            (privacy.prompt(title, p), f"privacy-story-{target['id']}", target["id"]),
        )


def _queue_reupsert(conn: sqlite3.Connection, family: Family, telling_ids: list[int]) -> None:
    current = set(json.loads(db.kv_get(conn, reupsert_key(family.id)) or "[]"))
    db.kv_set(conn, reupsert_key(family.id), json.dumps(sorted(current | set(telling_ids))))


async def _flush_memory(ctx: Ctx, family: Family) -> None:
    """Re-file moved tellings in Pinecone under their new story; kept in kv until it succeeds."""
    conn = ctx.conn
    key = reupsert_key(family.id)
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
