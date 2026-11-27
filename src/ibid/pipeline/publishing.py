import asyncio
import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from ibid import db, jobs
from ibid.context import Ctx
from ibid.gateway import GatewayError
from ibid.models import Family, Story, Telling
from ibid.pipeline import book as typeset
from ibid.pipeline import chapter as chapter_md
from ibid.pipeline.chapter import HumanEditPending, HumanRemoved
from ibid.pipeline.retell import Disagreement
from ibid.pipeline.rows import is_guestbook, load_family, load_story, teller_name
from ibid.pipeline.verify import SOURCE_NAMES, FootnoteDraft
from ibid.providers.box import BoxConflict, BoxItem

BOOK_NAME = "Book.pdf"
GUESTBOOK_TITLE = "The Ibid guestbook"
BASELINE_FOLDER = "chapters"
FALLBACK_BYLINE = "A narrator"
FALLBACK_NAME_A = "One narrator"
FALLBACK_NAME_B = "Another narrator"
_STORY_TRAILER = re.compile(r"<!--\s*ibid:story=(\d+)")
_STORY_PREFIX = re.compile(r"^(\d+)-")
MAX_ROW_ID = 2**63 - 1


CHAPTER_BLOCKED_PREFIX = "chapter.blocked:"
BOOK_BLOCKED_PREFIX = "book.blocked:"


def blocked_key(story_id: int) -> str:
    return f"{CHAPTER_BLOCKED_PREFIX}{story_id}"


def book_blocked_key(family_id: int) -> str:
    return f"{BOOK_BLOCKED_PREFIX}{family_id}"


def book_key(family_id: int, name: str) -> str:
    """box_files path for a file in the family folder root (chapter paths are already unique by story id)."""
    return f"family-{family_id}/{name}"


def shown_key(story_id: int) -> str:
    return f"chapter.shown:{story_id}"


def baselines(ctx: Ctx) -> Path:
    """Where the chapters/ text Ibid last published is kept, per story."""
    return ctx.data_dir / BASELINE_FOLDER


@dataclass(frozen=True)
class Shown:
    """Tellings and footnotes the chapters/ copy already carries."""

    tellings: frozenset[int]
    footnotes: frozenset[int]


def shown(conn: sqlite3.Connection, story_id: int) -> Shown:
    raw = db.kv_get(conn, shown_key(story_id))
    data = json.loads(raw) if raw else {}
    return Shown(frozenset(data.get("tellings", [])), frozenset(data.get("footnotes", [])))


def _set_shown(conn: sqlite3.Connection, story_id: int, tellings: set[int], footnotes: set[int]) -> None:
    db.kv_set(conn, shown_key(story_id), json.dumps({"tellings": sorted(tellings), "footnotes": sorted(footnotes)}))


async def _body(ctx: Ctx, telling: Telling) -> str:
    """Edited words for a telling, cached; a fallback that may come from a failed edit is not cached."""
    key = f"chapter.body:{telling.id}"
    cached = db.kv_get(ctx.conn, key)
    if cached is not None:
        return cached
    body = await chapter_md.edit_words(ctx.ollama, ctx.settings.models.write, telling.text)
    clean = chapter_md.clean_words(telling.text)
    if body != clean or clean == " ".join(telling.text.split()):
        db.kv_set(ctx.conn, key, body)
    return body


@dataclass(frozen=True)
class _Note:
    id: int
    telling_id: int | None
    entry: tuple[str, FootnoteDraft, str | None, str | None]


def _notes(conn: sqlite3.Connection, story_id: int) -> list[_Note]:
    rows = conn.execute(
        "SELECT f.id, c.telling_id, c.text AS claim_text, f.verdict, f.p, f.text, e.source, e.url FROM footnotes f "
        "JOIN claims c ON c.id = f.claim_id LEFT JOIN evidence e ON e.id = f.evidence_id "
        "WHERE c.story_id=? ORDER BY f.id",
        (story_id,),
    ).fetchall()
    return [
        _Note(
            int(r["id"]),
            r["telling_id"],
            (
                r["claim_text"],
                FootnoteDraft(r["verdict"], float(r["p"] or 0.0), r["text"], 0, 0),
                SOURCE_NAMES.get(r["source"], r["source"]) if r["source"] else None,
                r["url"],
            ),
        )
        for r in rows
    ]


def _disagreements(conn: sqlite3.Connection, story_id: int) -> list[tuple[Disagreement, str, str]]:
    rows = conn.execute(
        "SELECT d.*, sa.status AS status_a, sb.status AS status_b FROM disagreements d "
        "JOIN stories sa ON sa.id = d.story_a LEFT JOIN stories sb ON sb.id = d.story_b "
        "WHERE d.story_a=? OR d.story_b=? ORDER BY d.id",
        (story_id, story_id),
    ).fetchall()
    out: list[tuple[Disagreement, str, str]] = []
    for r in rows:
        if r["story_a"] == story_id:
            partner, partner_status = r["story_b"], r["status_b"]
        else:
            partner, partner_status = r["story_a"], r["status_a"]
        if partner is not None and partner != story_id and partner_status == "private":
            continue
        d = Disagreement(r["field"], r["version_a"] or "", r["version_b"] or "", float(r["p"] or 0.0), 0)
        name_a = teller_name(conn, r["telling_a"]) or FALLBACK_NAME_A
        name_b = teller_name(conn, r["telling_b"]) or FALLBACK_NAME_B
        out.append((d, name_a, name_b))
    return out


def _blocked(ctx: Ctx, family: Family, story_id: int, exc: HumanEditPending) -> None:
    db.kv_set(ctx.conn, blocked_key(story_id), str(exc))
    jobs.enqueue(ctx.conn, jobs.BOXSYNC, {"family_id": family.id}, dedupe_key=f"boxsync:{family.id}")


def _book_later(ctx: Ctx, family: Family) -> None:
    jobs.enqueue(ctx.conn, jobs.BOOK, {"family_id": family.id}, dedupe_key=f"book:{family.id}")


async def _retire_merged(ctx: Ctx, family: Family, story: Story) -> None:
    if not family.box_folder_id:
        raise ValueError(f"family {family.slug} has no Box folder")
    survivor_title: str | None = None
    if story.merged_into is not None:
        row = ctx.conn.execute("SELECT title, status FROM stories WHERE id=?", (story.merged_into,)).fetchone()
        if row is not None and row["status"] == "active":
            survivor_title = row["title"]
    md = chapter_md.merged_placeholder(story, survivor_title)
    try:
        await chapter_md.replace_public_copy(ctx.box, ctx.conn, family.box_folder_id, story, md, baselines(ctx))
    except HumanEditPending as exc:
        _blocked(ctx, family, story.id, exc)
    else:
        db.kv_delete(ctx.conn, blocked_key(story.id))
    _book_later(ctx, family)


async def chapter(ctx: Ctx, story_id: int) -> None:
    conn = ctx.conn
    story = load_story(conn, story_id)
    family = load_family(conn, story.family_id)
    if story.status == "merged":
        await _retire_merged(ctx, family, story)
        return
    rows = conn.execute(
        "SELECT t.*, n.name AS narrator_name FROM tellings t LEFT JOIN narrators n ON n.id = t.narrator_id "
        "WHERE t.story_id=? ORDER BY t.id",
        (story_id,),
    ).fetchall()
    if not rows:
        return
    tellings = [
        Telling(r["id"], r["story_id"], r["text"], r["call_id"], r["narrator_id"], r["start_s"], r["end_s"])
        for r in rows
    ]
    if story.status == "active" and chapter_md.is_family_owned(conn, story_id):
        tellers = {int(r["id"]): r["narrator_name"] for r in rows}
        try:
            await _append(ctx, family, story, tellings, tellers)
        except HumanEditPending as exc:
            _blocked(ctx, family, story_id, exc)
        else:
            db.kv_delete(conn, blocked_key(story_id))
        _book_later(ctx, family)
        return
    names = list(dict.fromkeys(r["narrator_name"] for r in rows if r["narrator_name"]))
    latest = tellings[-1]
    body = await _body(ctx, latest)
    details = [
        r[0]
        for r in conn.execute("SELECT text FROM details WHERE story_id=? AND source='agent' ORDER BY id", (story_id,))
    ]
    notes = _notes(conn, story_id)
    md = chapter_md.render(
        story,
        " & ".join(names) or FALLBACK_BYLINE,
        [(t, t.text) for t in tellings[:-1]] + [(latest, body)],
        details,
        [n.entry for n in notes],
        _disagreements(conn, story_id),
    )
    held = story.status == "private"
    try:
        await chapter_md.publish(ctx.box, conn, family, story, md, held=held, baseline_dir=baselines(ctx))
    except HumanEditPending as exc:
        _blocked(ctx, family, story_id, exc)
    else:
        db.kv_delete(conn, blocked_key(story_id))
        if held:
            db.kv_delete(conn, shown_key(story_id))
        else:
            _set_shown(conn, story_id, {t.id for t in tellings}, {n.id for n in notes})
    _book_later(ctx, family)


async def _append(
    ctx: Ctx, family: Family, story: Story, tellings: list[Telling], tellers: dict[int, str | None]
) -> None:
    """Add new tellings and footnotes below a chapter the family has taken over; never touch their text."""
    conn = ctx.conn
    if not family.box_folder_id:
        raise ValueError(f"family {family.slug} has no Box folder")
    path = f"{chapter_md.CHAPTERS_FOLDER}/{chapter_md.file_name(story)}"
    row = conn.execute("SELECT * FROM box_files WHERE path=?", (path,)).fetchone()
    if row is None:
        raise HumanRemoved(path)
    folder = await ctx.box.ensure_folder(family.box_folder_id, chapter_md.CHAPTERS_FOLDER)
    remote = next((i for i in await ctx.box.list_folder(folder) if i.id == row["box_id"]), None)
    if remote is None:
        raise HumanRemoved(path)
    if remote.sha1 != row["sha1"] or not row["etag"]:
        raise HumanEditPending(path)
    seen = shown(conn, story.id)
    new = [t for t in tellings if t.id not in seen.tellings]
    notes = [n for n in _notes(conn, story.id) if n.id not in seen.footnotes]
    if not new and not notes:
        return
    data = await ctx.box.download(remote.id)
    if hashlib.sha1(data).hexdigest() != row["sha1"]:
        raise HumanEditPending(path)
    text = data.decode("utf-8", errors="replace")
    new_ids = {t.id for t in new}
    parts = [
        (tellers.get(t.id), await _body(ctx, t), [n.entry for n in notes if n.telling_id == t.id]) for t in new
    ]
    earlier = [n.entry for n in notes if n.telling_id not in new_ids]
    since = str(row["synced_at"] or ctx.clock().isoformat())[:10]
    section = chapter_md.added_section(since, parts, earlier, chapter_md.last_footnote_number(text) + 1)
    md = chapter_md.unhold(chapter_md.append_section(text, section), story.id)
    out = md.encode("utf-8")
    try:
        item = await ctx.box.upload_version(remote.id, out, if_match_etag=row["etag"])
    except BoxConflict as exc:
        raise HumanEditPending(path) from exc
    chapter_md.track_file(conn, path, item, md, out, ctx.clock())
    chapter_md.save_baseline(baselines(ctx), story.id, md)
    _set_shown(conn, story.id, set(seen.tellings) | new_ids, set(seen.footnotes) | {n.id for n in notes})


def _track(ctx: Ctx, key: str, item: BoxItem, data: bytes) -> None:
    ctx.conn.execute(
        "INSERT INTO box_files(path, box_id, etag, sha1, last_seen_text_hash, synced_at) VALUES(?,?,?,?,NULL,?) "
        "ON CONFLICT(path) DO UPDATE SET box_id=excluded.box_id, etag=excluded.etag, sha1=excluded.sha1, "
        "last_seen_text_hash=NULL, synced_at=excluded.synced_at",
        (key, item.id, item.etag, hashlib.sha1(data).hexdigest(), ctx.clock().isoformat()),
    )


async def _put_file(ctx: Ctx, family: Family, name: str, data: bytes) -> BoxItem:
    """Write a file Ibid owns in the family folder; anything a person touched raises HumanEditPending."""
    assert family.box_folder_id
    key = book_key(family.id, name)
    existing = await ctx.box.list_folder(family.box_folder_id)
    row = ctx.conn.execute("SELECT box_id, etag, sha1 FROM box_files WHERE path=?", (key,)).fetchone()
    if row is not None:
        remote = next((i for i in existing if i.id == row["box_id"]), None)
        if remote is None or remote.sha1 != row["sha1"] or not row["etag"]:
            raise HumanEditPending(name)
        try:
            item = await ctx.box.upload_version(remote.id, data, if_match_etag=row["etag"])
        except BoxConflict as exc:
            raise HumanEditPending(name) from exc
    else:
        if any(i.type == "file" and i.name == name for i in existing):
            raise HumanEditPending(name)
        try:
            item = await ctx.box.upload(family.box_folder_id, name, data)
        except GatewayError as exc:
            if exc.status == 409:
                raise HumanEditPending(name) from exc
            raise
    _track(ctx, key, item, data)
    return item


def book_title(family: Family) -> str | None:
    """The title page for a family's book: the guestbook is not "The Guestbook family"."""
    return GUESTBOOK_TITLE if is_guestbook(family) else None


def _story_status(conn: sqlite3.Connection, family_id: int, digits: str) -> str | None:
    """Status of this family's story with that id; None when there is none (or the number cannot be an id)."""
    story_id = int(digits)
    if story_id > MAX_ROW_ID:
        return None
    row = conn.execute("SELECT status FROM stories WHERE id=? AND family_id=?", (story_id, family_id)).fetchone()
    return None if row is None else str(row["status"])


def in_book(conn: sqlite3.Connection, family_id: int, name: str, text: str) -> bool:
    """Whether a chapters/ file goes in the family's book.

    A file with an Ibid trailer belongs to that story: in only while the story is this family's and active.
    Without a trailer, an NNN- name prefix counts as a story id only when this family has that story (then
    the same rule); any other file ("1955-flood.md", "Grandma's recipes.md") is the family's own writing
    and goes in."""
    trailers = _STORY_TRAILER.findall(text)
    if trailers:
        return _story_status(conn, family_id, trailers[-1]) == "active"
    m = _STORY_PREFIX.match(name)
    if m is not None:
        status = _story_status(conn, family_id, m.group(1))
        if status is not None:
            return status == "active"
    return True


async def book(ctx: Ctx, family_id: int) -> None:
    conn = ctx.conn
    family = load_family(conn, family_id)
    if not family.box_folder_id:
        raise ValueError(f"family {family.slug} has no Box folder")
    folder = await ctx.box.ensure_folder(family.box_folder_id, chapter_md.CHAPTERS_FOLDER)
    items = sorted(
        (i for i in await ctx.box.list_folder(folder) if i.type == "file" and i.name.lower().endswith(".md")),
        key=lambda i: i.name,
    )
    tracked = conn.execute(
        "SELECT 1 FROM box_files WHERE path=?", (book_key(family.id, BOOK_NAME),)
    ).fetchone()
    chapters: list[str] = []
    for item in items:
        text = (await ctx.box.download(item.id)).decode("utf-8", errors="replace")
        if in_book(conn, family.id, item.name, text):
            chapters.append(text)
    if not chapters and tracked is None:
        return
    extra: dict[str, str] = {}
    if family.label:
        extra["label"] = family.label
    title = book_title(family)
    if title:
        extra["title"] = title
    pdf = await asyncio.to_thread(typeset.build, family.name, chapters, **extra)
    try:
        await _put_file(ctx, family, BOOK_NAME, pdf)
    except HumanEditPending:
        dated = f"Book-{ctx.clock().date().isoformat()}.pdf"
        try:
            await _put_file(ctx, family, dated, pdf)
        except HumanEditPending as exc:
            db.kv_set(conn, book_blocked_key(family_id), str(exc))
            return
    db.kv_delete(conn, book_blocked_key(family_id))
