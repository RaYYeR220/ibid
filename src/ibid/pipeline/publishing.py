import asyncio
import hashlib
import sqlite3

from ibid import db, jobs
from ibid.context import Ctx
from ibid.gateway import GatewayError
from ibid.models import Family, Telling
from ibid.pipeline import book as typeset
from ibid.pipeline import chapter as chapter_md
from ibid.pipeline.chapter import HumanEditPending
from ibid.pipeline.retell import Disagreement
from ibid.pipeline.rows import load_family, load_story, teller_name
from ibid.pipeline.verify import SOURCE_NAMES, FootnoteDraft
from ibid.providers.box import BoxConflict, BoxItem

BOOK_NAME = "Book.pdf"
FALLBACK_BYLINE = "A narrator"
FALLBACK_NAME_A = "One narrator"
FALLBACK_NAME_B = "Another narrator"


def blocked_key(story_id: int) -> str:
    return f"chapter.blocked:{story_id}"


def book_blocked_key(family_id: int) -> str:
    return f"book.blocked:{family_id}"


def book_key(family_id: int, name: str) -> str:
    """box_files path for a file in the family folder root (chapter paths are already unique by story id)."""
    return f"family-{family_id}/{name}"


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


def _footnotes(
    conn: sqlite3.Connection, story_id: int
) -> list[tuple[str, FootnoteDraft, str | None, str | None]]:
    rows = conn.execute(
        "SELECT c.text AS claim_text, f.verdict, f.p, f.text, e.source, e.url FROM footnotes f "
        "JOIN claims c ON c.id = f.claim_id LEFT JOIN evidence e ON e.id = f.evidence_id "
        "WHERE c.story_id=? ORDER BY f.id",
        (story_id,),
    ).fetchall()
    return [
        (
            r["claim_text"],
            FootnoteDraft(r["verdict"], float(r["p"] or 0.0), r["text"], 0, 0),
            SOURCE_NAMES.get(r["source"], r["source"]) if r["source"] else None,
            r["url"],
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


async def chapter(ctx: Ctx, story_id: int) -> None:
    conn = ctx.conn
    story = load_story(conn, story_id)
    if story.status == "merged":
        return
    family = load_family(conn, story.family_id)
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
    names = list(dict.fromkeys(r["narrator_name"] for r in rows if r["narrator_name"]))
    latest = tellings[-1]
    body = await _body(ctx, latest)
    details = [r[0] for r in conn.execute("SELECT text FROM details WHERE story_id=? ORDER BY id", (story_id,))]
    md = chapter_md.render(
        story,
        " & ".join(names) or FALLBACK_BYLINE,
        [(t, t.text) for t in tellings[:-1]] + [(latest, body)],
        details,
        _footnotes(conn, story_id),
        _disagreements(conn, story_id),
    )
    try:
        await chapter_md.publish(ctx.box, conn, family, story, md, held=story.status == "private")
    except HumanEditPending as exc:
        db.kv_set(conn, blocked_key(story_id), str(exc))
        jobs.enqueue(conn, jobs.BOXSYNC, {"family_id": family.id}, dedupe_key=f"boxsync:{family.id}")
    else:
        db.kv_delete(conn, blocked_key(story_id))
    jobs.enqueue(conn, jobs.BOOK, {"family_id": family.id}, dedupe_key=f"book:{family.id}")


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
    if not items and tracked is None:
        return
    chapters = [(await ctx.box.download(i.id)).decode("utf-8", errors="replace") for i in items]
    pdf = await asyncio.to_thread(typeset.build, family.name, chapters)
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


async def boxsync(ctx: Ctx, family_id: int) -> None:
    return None
