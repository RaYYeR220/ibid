import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from ibid import boxsync, db, familyfile, jobs, worker
from ibid.context import Ctx
from ibid.gateway import GatewayError
from ibid.models import Family
from ibid.pipeline import chapter as chapter_md
from ibid.pipeline import ingest, publishing, reviews
from ibid.pipeline.chapter import CHAPTERS_FOLDER, HELD_FOLDER
from ibid.pipeline.rows import load_family
from ibid.sources import SourceDeps
from tests.conftest import JUNE_FLOOD
from tests.fakes import FakeBox

WALT_FLOOD = "It was 1956 when the creek came up, and I watched it all from the bridge with my brother."
WALT_MORE = "The water came right up to the porch of the Henry place and nobody slept that night at all."
FLOOD_PROMPT = 'Is this the same story as "The \'55 flood"? (p=0.60)'


def family(ctx: Ctx) -> Family:
    return load_family(ctx.conn, 1)


def root_file(box: FakeBox, name: str) -> dict[str, Any]:
    return next(f for f in box.files.values() if f["folder"] == FakeBox.ROOT and f["name"] == name)


def file_id(box: FakeBox, name: str) -> str:
    return next(i for i, f in box.files.items() if f["name"] == name)


def chapter_file(box: FakeBox, name: str) -> dict[str, Any]:
    ids = {i for i, (_, n) in box.folders.items() if n == CHAPTERS_FOLDER}
    return next(f for f in box.files.values() if f["folder"] in ids and f["name"] == name)


def family_edit(f: dict[str, Any], text: str) -> None:
    f["data"] = text.encode("utf-8")
    f["version"] += 1


def text_of(f: dict[str, Any]) -> str:
    return f["data"].decode("utf-8")


def queued(conn: sqlite3.Connection) -> list[tuple[str, dict[str, Any]]]:
    rows = conn.execute("SELECT kind, payload_json FROM jobs WHERE status='queued' ORDER BY id").fetchall()
    return [(r["kind"], json.loads(r["payload_json"])) for r in rows]


def tracked(conn: sqlite3.Connection, path: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM box_files WHERE path=?", (path,)).fetchone()
    assert row is not None
    return row


def add_retell_review(conn: sqlite3.Connection) -> int:
    """Walt's telling 6 started provisional story 11; Ibid asked whether it is story 10."""
    conn.execute("INSERT INTO stories(id, family_id, title, status) VALUES(11, 1, 'The flood again', 'active')")
    conn.execute("INSERT INTO tellings(id, story_id, narrator_id, text) VALUES(6, 11, 1, ?)", (WALT_FLOOD,))
    conn.execute("INSERT INTO details(story_id, telling_id, text) VALUES(11, 6, 'Walt watched from the bridge.')")
    conn.execute(
        "INSERT INTO claims(id, story_id, telling_id, text, kind, status) "
        "VALUES(1, 11, 6, 'The creek rose in 1956', 'newspaper', 'done')"
    )
    conn.execute(
        "INSERT INTO footnotes(claim_id, verdict, p, text) VALUES(1, 'context', 0.6, 'The record mentions a 1955 flood.')"
    )
    conn.execute(
        "INSERT INTO disagreements(story_a, field, version_a, version_b, p, telling_a, telling_b) "
        "VALUES(11, 'the year', '1955', '1956', 0.9, 5, 6)"
    )
    dec = conn.execute(
        "INSERT INTO decisions(kind, subject_type, subject_id, p, action) VALUES('retell_s10', 'call', 1, 0.6, 'ask')"
    ).lastrowid
    conn.execute(
        "INSERT INTO reviews(id, decision_id, prompt, box_line_key, status, telling_id, candidate_story_id) "
        "VALUES(1, ?, ?, ?, 'open', 6, 10)",
        (dec, FLOOD_PROMPT, f"review-{dec}"),
    )
    return int(dec or 0)


def add_privacy_review(conn: sqlite3.Connection, with_decision: bool = True) -> int | None:
    conn.execute("UPDATE stories SET status='private' WHERE id=10")
    dec: int | None = None
    if with_decision:
        dec = int(
            conn.execute(
                "INSERT INTO decisions(kind, subject_type, subject_id, p, action) "
                "VALUES('privacy', 'story', 10, 0.8, 'hold')"
            ).lastrowid
            or 0
        )
    key = f"privacy-{dec}" if dec else "privacy-story-10"
    conn.execute(
        "INSERT INTO reviews(id, decision_id, prompt, box_line_key, status, candidate_story_id) "
        "VALUES(2, ?, ?, ?, 'open', 10)",
        (dec, 'Keep "The \'55 flood" out of the family book? (p=0.80)', key),
    )
    return dec


def tick(box: FakeBox, review_id: int, *answers: str) -> None:
    f = root_file(box, "review.md")
    lines = text_of(f).split("\n")
    start = lines.index(f"<!-- ibid:review={review_id} -->")
    for i in range(start + 1, min(start + 5, len(lines))):
        for a in answers:
            if lines[i] == f"- [ ] {a}":
                lines[i] = f"- [x] {a}"
    family_edit(f, "\n".join(lines))


async def test_ensure_family_folder_creates_templates_once(ctx: Ctx, halloran: dict[str, int]) -> None:
    folder = await boxsync.ensure_family_folder(ctx, family(ctx))
    names = {f["name"] for f in ctx.box.files.values() if f["folder"] == FakeBox.ROOT}
    assert names == {"family.md", "questions.md", "review.md"}
    folders = {n for i, (p, n) in ctx.box.folders.items() if p == FakeBox.ROOT and i != FakeBox.ROOT}
    assert folders == {CHAPTERS_FOLDER, HELD_FOLDER}
    assert (folder.chapters, folder.held) == (
        await ctx.box.ensure_folder("0", CHAPTERS_FOLDER),
        await ctx.box.ensure_folder("0", HELD_FOLDER),
    )
    for name in names:
        row = tracked(ctx.conn, publishing.book_key(1, name))
        assert row["sha1"] == FakeBox._sha1(root_file(ctx.box, name)["data"]) and row["etag"] == "1"
    fam = root_file(ctx.box, "family.md")
    assert familyfile.parse_family(text_of(fam)) == familyfile.FamilyFile([], [])
    assert text_of(root_file(ctx.box, "review.md")) == familyfile.render_review([])
    family_edit(fam, "- Walt (grandfather)\n")

    await boxsync.ensure_family_folder(ctx, family(ctx))

    assert len(ctx.box.files) == 3 and len(ctx.box.uploads) == 3
    assert text_of(fam) == "- Walt (grandfather)\n"
    assert root_file(ctx.box, "questions.md")["version"] == 1 and ctx.box.version_writes == []


async def test_family_md_upserts_narrators_and_lists_unparsed(ctx: Ctx, halloran: dict[str, int]) -> None:
    await boxsync.sync(ctx, family(ctx))
    fam = root_file(ctx.box, "family.md")
    family_edit(
        fam,
        text_of(fam)
        + "- walt (grandfather) +1 (570) 555-0199 — calls Sunday 16:00 America/New_York\n"
        "- Aunt May (great-aunt) 570.555.0123 - calls sat 10am America/Chicago\n"
        "- Ruth\n"
        "- Ed (cousin) 12345 — calls Sunday 16:00 America/New_York\n"
        "- Lou (uncle) — calls Funday 16:00 America/New_York\n"
        "- Bo (brother) — calls Sunday 16:00 Mars/Olympus\n",
    )
    report = await boxsync.sync(ctx, family(ctx))

    rows = ctx.conn.execute(
        "SELECT name, relation, phone_e164, tz, call_day, call_hour FROM narrators WHERE family_id=1 ORDER BY id"
    ).fetchall()
    assert [tuple(r) for r in rows] == [
        ("Walt", "grandfather", "+15705550199", "America/New_York", 6, 16),
        ("June", "grandmother", "+15705550102", None, None, None),
        ("Aunt May", "great-aunt", "+15705550123", "America/Chicago", 5, 10),
        ("Ruth", None, None, None, None, None),
    ]
    assert report.narrators_upserted == 3
    assert report.changed_files == ["family.md"]
    assert len(report.unparsed_lines) == 3
    assert any("Ed (cousin) 12345" in line for line in report.unparsed_lines)
    assert any("Funday" in line for line in report.unparsed_lines)
    assert any("Mars/Olympus" in line for line in report.unparsed_lines)
    assert tracked(ctx.conn, "family-1/family.md")["sha1"] == FakeBox._sha1(fam["data"])
    assert fam["version"] == 2
    stored = json.loads(db.kv_get(ctx.conn, "boxsync.report:1") or "{}")
    assert stored["narrators_upserted"] == 3

    family_edit(fam, text_of(fam).replace("Ruth\n", "Ruth (aunt)\n"))
    again = await boxsync.sync(ctx, family(ctx))
    assert again.narrators_upserted == 1
    assert ctx.conn.execute("SELECT COUNT(*) FROM narrators").fetchone()[0] == 4
    assert ctx.conn.execute("SELECT relation FROM narrators WHERE name='Ruth'").fetchone()[0] == "aunt"


async def test_questions_parsed_with_narrator_tag(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.conn.execute("INSERT INTO narrators(id, family_id, name, relation) VALUES(3, 1, 'Guest', 'guest')")
    await boxsync.sync(ctx, family(ctx))
    q = root_file(ctx.box, "questions.md")
    family_edit(
        q,
        text_of(q)
        + "- [ ] @Walt What did the bridge look like before the flood?\n"
        "- [ ] What was your first car?\n"
        "- [x] Where were you born? (asked 2026-11-01)\n"
        "- [ ] @walt  what did the bridge look like before the flood\n"
        "- [ ] @Nobody Who is this?\n",
    )
    report = await boxsync.sync(ctx, family(ctx))

    rows = ctx.conn.execute("SELECT narrator_id, text, source, asked_call_id FROM questions ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [
        (1, "What did the bridge look like before the flood?", "family", None),
        (1, "What was your first car?", "family", None),
        (2, "What was your first car?", "family", None),
    ]
    assert report.questions_added == 3 and report.changed_files == ["questions.md"]
    assert report.unparsed_lines == ["questions.md: - [ ] @Nobody Who is this?"]

    family_edit(q, text_of(q) + "- [ ] @June Who taught you to dance?\n")
    again = await boxsync.sync(ctx, family(ctx))
    assert again.questions_added == 1
    assert ctx.conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 4


async def test_asked_question_marked_with_if_match(ctx: Ctx, halloran: dict[str, int]) -> None:
    await boxsync.sync(ctx, family(ctx))
    q = root_file(ctx.box, "questions.md")
    family_edit(q, text_of(q) + "- [ ] @Walt What did the bridge look like?\n- [ ] @June Who taught you to dance?\n")
    await boxsync.sync(ctx, family(ctx))
    ctx.conn.execute("INSERT INTO calls(id, narrator_id, direction, status, started_at) VALUES(7, 1, 'outbound', 'ingested', '2026-11-29T16:00:00Z')")
    ctx.conn.execute("UPDATE questions SET asked_call_id=7 WHERE narrator_id=1")
    etag = str(q["version"])

    await boxsync.sync(ctx, family(ctx))

    assert "- [x] @Walt What did the bridge look like? (asked 2026-11-29)\n" in text_of(q)
    assert "- [ ] @June Who taught you to dance?\n" in text_of(q)
    assert ctx.box.version_writes[-1] == (file_id(ctx.box, "questions.md"), etag)
    assert tracked(ctx.conn, "family-1/questions.md")["sha1"] == FakeBox._sha1(q["data"])
    writes = len(ctx.box.version_writes)
    ctx.box.downloads.clear()
    await boxsync.sync(ctx, family(ctx))
    assert len(ctx.box.version_writes) == writes and ctx.box.downloads == []
    assert ctx.conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 2


async def test_asked_question_rewrite_skipped_on_conflict(
    ctx: Ctx, halloran: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    await boxsync.sync(ctx, family(ctx))
    q = root_file(ctx.box, "questions.md")
    family_edit(q, text_of(q) + "- [ ] @Walt What did the bridge look like?\n")
    await boxsync.sync(ctx, family(ctx))
    ctx.conn.execute("INSERT INTO calls(id, narrator_id, direction, status) VALUES(7, 1, 'outbound', 'ingested')")
    ctx.conn.execute("UPDATE questions SET asked_call_id=7")
    real = ctx.box.download

    async def racing_download(fid: str) -> bytes:
        data = await real(fid)
        if ctx.box.files[fid]["name"] == "questions.md":
            family_edit(ctx.box.files[fid], data.decode() + "- [ ] A question typed meanwhile?\n")
        return data

    monkeypatch.setattr(ctx.box, "download", racing_download)
    await boxsync.sync(ctx, family(ctx))
    assert text_of(q).endswith("- [ ] A question typed meanwhile?\n")
    assert "[x]" not in text_of(q)

    monkeypatch.setattr(ctx.box, "download", real)
    report = await boxsync.sync(ctx, family(ctx))
    assert report.questions_added == 2
    assert "- [x] @Walt What did the bridge look like? (asked 2026-11-26)" in text_of(q)
    assert "- [ ] A question typed meanwhile?" in text_of(q)


async def test_review_yes_merges_story(ctx: Ctx, halloran: dict[str, int]) -> None:
    dec = add_retell_review(ctx.conn)
    await boxsync.sync(ctx, family(ctx))
    review_md = text_of(root_file(ctx.box, "review.md"))
    assert f"<!-- ibid:review=1 -->\n{FLOOD_PROMPT}\n- [ ] yes\n- [ ] no\n" in review_md
    tick(ctx.box, 1, "yes")
    listed_etag = str(root_file(ctx.box, "review.md")["version"])

    report = await boxsync.sync(ctx, family(ctx))

    assert report.reviews_resolved == 1 and "review.md" in report.changed_files
    c = ctx.conn
    assert c.execute("SELECT story_id FROM tellings WHERE id=6").fetchone()[0] == 10
    assert c.execute("SELECT story_id FROM details WHERE telling_id=6").fetchone()[0] == 10
    assert c.execute("SELECT story_id FROM claims WHERE id=1").fetchone()[0] == 10
    assert c.execute("SELECT story_a FROM disagreements").fetchone()[0] == 10
    story = c.execute("SELECT status, merged_into FROM stories WHERE id=11").fetchone()
    assert tuple(story) == ("merged", 10)
    assert c.execute("SELECT status FROM stories WHERE id=10").fetchone()[0] == "active"
    review = c.execute("SELECT status, resolved_at FROM reviews WHERE id=1").fetchone()
    assert review["status"] == "yes" and review["resolved_at"]
    assert c.execute("SELECT action FROM decisions WHERE id=?", (dec,)).fetchone()[0] == "auto"
    assert ("chapter", {"story_id": 10}) in queued(c) and ("chapter", {"story_id": 11}) in queued(c)
    assert ctx.checkpoint.comments == ["before:merge:1"]
    after = text_of(root_file(ctx.box, "review.md"))
    assert after == familyfile.render_review([])
    assert ctx.box.version_writes[-1] == (file_id(ctx.box, "review.md"), listed_etag)


async def test_merge_reupserts_pinecone_with_new_story_id(
    ctx: Ctx, halloran: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_retell_review(ctx.conn)
    await boxsync.sync(ctx, family(ctx))
    tick(ctx.box, 1, "yes")
    real = ctx.pinecone.upsert

    async def down(ns: str, records: list[dict[str, Any]]) -> None:
        raise GatewayError("pinecone", 503, "unavailable")

    monkeypatch.setattr(ctx.pinecone, "upsert", down)
    with pytest.raises(GatewayError):
        await boxsync.sync(ctx, family(ctx))
    assert ctx.conn.execute("SELECT status FROM stories WHERE id=11").fetchone()[0] == "merged"
    assert ctx.conn.execute("SELECT status FROM reviews WHERE id=1").fetchone()[0] == "yes"

    monkeypatch.setattr(ctx.pinecone, "upsert", real)
    await boxsync.sync(ctx, family(ctx))

    assert ctx.pinecone.upserts == [
        (
            "halloran",
            [{"_id": "telling-6", "text": WALT_FLOOD, "story_id": 10, "telling_id": 6, "narrator_id": 1, "family_id": 1}],
        )
    ]
    await boxsync.sync(ctx, family(ctx))
    assert len(ctx.pinecone.upserts) == 1


async def test_review_no_keeps_separate(ctx: Ctx, halloran: dict[str, int]) -> None:
    dec = add_retell_review(ctx.conn)
    await boxsync.sync(ctx, family(ctx))
    tick(ctx.box, 1, "no")
    ctx.conn.execute("DELETE FROM jobs")

    report = await boxsync.sync(ctx, family(ctx))

    assert report.reviews_resolved == 1
    assert ctx.conn.execute("SELECT story_id FROM tellings WHERE id=6").fetchone()[0] == 11
    story = ctx.conn.execute("SELECT status, merged_into FROM stories WHERE id=11").fetchone()
    assert tuple(story) == ("active", None)
    assert ctx.conn.execute("SELECT status FROM reviews WHERE id=1").fetchone()[0] == "no"
    assert ctx.conn.execute("SELECT action FROM decisions WHERE id=?", (dec,)).fetchone()[0] == "skip"
    assert queued(ctx.conn) == [] and ctx.pinecone.upserts == []
    assert "ibid:review=1" not in text_of(root_file(ctx.box, "review.md"))


async def test_both_boxes_ticked_leaves_review_open(ctx: Ctx, halloran: dict[str, int]) -> None:
    dec = add_retell_review(ctx.conn)
    add_privacy_review(ctx.conn)
    await boxsync.sync(ctx, family(ctx))
    tick(ctx.box, 1, "yes", "no")

    report = await boxsync.sync(ctx, family(ctx))

    assert report.reviews_resolved == 0
    rows = ctx.conn.execute("SELECT id, status FROM reviews ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [(1, "open"), (2, "open")]
    assert ctx.conn.execute("SELECT action FROM decisions WHERE id=?", (dec,)).fetchone()[0] == "ask"
    assert ctx.conn.execute("SELECT story_id FROM tellings WHERE id=6").fetchone()[0] == 11
    md = text_of(root_file(ctx.box, "review.md"))
    assert md == familyfile.render_review(
        [(1, FLOOD_PROMPT), (2, 'Keep "The \'55 flood" out of the family book? (p=0.80)')]
    )


async def test_privacy_review_yes_keeps_private(ctx: Ctx, halloran: dict[str, int]) -> None:
    dec = add_privacy_review(ctx.conn)
    await boxsync.sync(ctx, family(ctx))
    assert 'Keep "The \'55 flood" out of the family book? (p=0.80)' in text_of(root_file(ctx.box, "review.md"))
    tick(ctx.box, 2, "yes")
    ctx.conn.execute("DELETE FROM jobs")

    report = await boxsync.sync(ctx, family(ctx))

    assert report.reviews_resolved == 1
    assert ctx.conn.execute("SELECT status FROM stories WHERE id=10").fetchone()[0] == "private"
    assert ctx.conn.execute("SELECT status FROM reviews WHERE id=2").fetchone()[0] == "yes"
    assert ctx.conn.execute("SELECT action FROM decisions WHERE id=?", (dec,)).fetchone()[0] == "hold"
    assert queued(ctx.conn) == []


@pytest.mark.parametrize("with_decision", [True, False])
async def test_privacy_review_no_releases_and_requeues_research(
    ctx: Ctx, halloran: dict[str, int], with_decision: bool
) -> None:
    dec = add_privacy_review(ctx.conn, with_decision)
    ctx.conn.executemany(
        "INSERT INTO claims(id, story_id, telling_id, text, kind, status) VALUES(?, 10, 5, ?, 'weather', ?)",
        [(1, "It rained 80 mm", "skipped_private"), (2, "The bridge went", "done")],
    )
    await boxsync.sync(ctx, family(ctx))
    tick(ctx.box, 2, "no")
    ctx.conn.execute("DELETE FROM jobs")
    decisions_before = ctx.conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]

    report = await boxsync.sync(ctx, family(ctx))

    assert report.reviews_resolved == 1
    assert ctx.conn.execute("SELECT status FROM stories WHERE id=10").fetchone()[0] == "active"
    claims = ctx.conn.execute("SELECT id, status FROM claims ORDER BY id").fetchall()
    assert [tuple(r) for r in claims] == [(1, "pending"), (2, "done")]
    assert queued(ctx.conn) == [("research", {"claim_id": 1}), ("chapter", {"story_id": 10})]
    review = ctx.conn.execute("SELECT status, resolved_at FROM reviews WHERE id=2").fetchone()
    assert review["status"] == "no" and review["resolved_at"]
    assert ctx.conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == decisions_before
    if dec is not None:
        assert ctx.conn.execute("SELECT action FROM decisions WHERE id=?", (dec,)).fetchone()[0] == "auto"


async def test_review_md_regenerated_with_if_match_and_412_skips(
    ctx: Ctx, halloran: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_privacy_review(ctx.conn)
    await boxsync.sync(ctx, family(ctx))
    f = root_file(ctx.box, "review.md")
    assert f["version"] == 2 and ctx.box.version_writes[-1] == (file_id(ctx.box, "review.md"), "1")
    tick(ctx.box, 2, "yes")
    real = ctx.box.download

    async def racing_download(fid: str) -> bytes:
        data = await real(fid)
        if ctx.box.files[fid]["name"] == "review.md":
            family_edit(ctx.box.files[fid], data.decode() + "\nA note June typed meanwhile.\n")
        return data

    monkeypatch.setattr(ctx.box, "download", racing_download)
    report = await boxsync.sync(ctx, family(ctx))
    assert report.reviews_resolved == 1
    assert ctx.box.version_writes[-1] == (file_id(ctx.box, "review.md"), "3")
    assert text_of(f).endswith("A note June typed meanwhile.\n") and f["version"] == 4

    monkeypatch.setattr(ctx.box, "download", real)
    again = await boxsync.sync(ctx, family(ctx))
    assert again.reviews_resolved == 0
    assert ctx.box.version_writes[-1] == (file_id(ctx.box, "review.md"), "4")
    assert text_of(f) == familyfile.render_review([])
    assert tracked(ctx.conn, "family-1/review.md")["sha1"] == FakeBox._sha1(f["data"])


async def test_new_open_review_written_without_family_edit(ctx: Ctx, halloran: dict[str, int]) -> None:
    await boxsync.sync(ctx, family(ctx))
    add_retell_review(ctx.conn)
    ctx.box.downloads.clear()
    await boxsync.sync(ctx, family(ctx))
    assert ctx.box.downloads == []
    assert "<!-- ibid:review=1 -->" in text_of(root_file(ctx.box, "review.md"))


async def test_review_from_other_family_is_ignored(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.conn.execute("INSERT INTO families(id, slug, name, box_folder_id, pinecone_ns) VALUES(2, 'other', 'Other', '99', 'other')")
    ctx.conn.execute("INSERT INTO stories(id, family_id, title, status) VALUES(50, 2, 'Theirs', 'private')")
    ctx.conn.execute(
        "INSERT INTO reviews(id, prompt, box_line_key, status, candidate_story_id) "
        "VALUES(9, 'Keep \"Theirs\" out of the family book? (p=1.00)', 'privacy-story-50', 'open', 50)"
    )
    await boxsync.sync(ctx, family(ctx))
    f = root_file(ctx.box, "review.md")
    assert "ibid:review=9" not in text_of(f)
    family_edit(f, text_of(f) + "\n<!-- ibid:review=9 -->\nforged\n- [ ] yes\n- [x] no\n")
    report = await boxsync.sync(ctx, family(ctx))
    assert report.reviews_resolved == 0
    assert ctx.conn.execute("SELECT status FROM stories WHERE id=50").fetchone()[0] == "private"
    assert ctx.conn.execute("SELECT status FROM reviews WHERE id=9").fetchone()[0] == "open"


async def test_chapter_edit_records_correction_and_unblocks_publish(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.ollama.queue(JUNE_FLOOD)
    await publishing.chapter(ctx, 10)
    await boxsync.sync(ctx, family(ctx))
    f = chapter_file(ctx.box, "010-the-55-flood.md")
    published = text_of(f)
    assert (ctx.data_dir / "chapters" / "10.md").read_text(encoding="utf-8") == published
    edited = published.replace("In August 1955", "In July 1955")
    assert edited != published
    family_edit(f, edited)
    ctx.conn.execute("INSERT INTO tellings(id, story_id, narrator_id, text) VALUES(6, 10, 1, ?)", (WALT_FLOOD,))
    ctx.ollama.queue(WALT_FLOOD)
    await publishing.chapter(ctx, 10)
    assert text_of(f) == edited and db.kv_get(ctx.conn, "chapter.blocked:10")
    ctx.conn.execute("DELETE FROM jobs")

    ctx.ollama.queue({"corrections": [{"field": "month of the flood", "was": "August 1955", "now": "July 1955"}]})
    report = await boxsync.sync(ctx, family(ctx))

    assert report.corrections == 1 and report.changed_files == ["chapters/010-the-55-flood.md"]
    detail = ctx.conn.execute("SELECT * FROM details WHERE source='family'").fetchone()
    assert (detail["story_id"], detail["telling_id"]) == (10, None)
    assert detail["text"] == "month of the flood: July 1955 (the chapter said August 1955)"
    prompt = ctx.ollama.calls[-1]["messages"][-1]["content"]
    assert published.strip() in prompt and edited.strip() in prompt
    assert db.kv_get(ctx.conn, "chapter.family_owned:10") == "1"
    row = tracked(ctx.conn, "chapters/010-the-55-flood.md")
    assert row["sha1"] == FakeBox._sha1(edited.encode()) and row["etag"] == str(f["version"])
    assert (ctx.data_dir / "chapters" / "10.md").read_text(encoding="utf-8") == edited
    assert ("chapter", {"story_id": 10}) in queued(ctx.conn) and ("book", {"family_id": 1}) in queued(ctx.conn)

    calls = len(ctx.ollama.calls)
    await publishing.chapter(ctx, 10)

    text = text_of(f)
    assert text.startswith(edited.split("<!--")[0].rstrip())
    assert "In July 1955" in text and "In August 1955" not in text
    assert "### Added after 2026-11-26" in text and WALT_FLOOD in text
    assert db.kv_get(ctx.conn, "chapter.blocked:10") is None
    assert len(ctx.ollama.calls) == calls


async def test_family_owned_chapter_gets_appended_not_rewritten(ctx: Ctx, halloran: dict[str, int]) -> None:
    c = ctx.conn
    c.execute("INSERT INTO claims(id, story_id, telling_id, text, kind, status) VALUES(1, 10, 5, 'the creek took the bridge', 'newspaper', 'done')")
    c.execute("INSERT INTO evidence(id, claim_id, source, url) VALUES(1, 1, 'loc', 'https://chroniclingamerica.loc.gov/a')")
    c.execute("INSERT INTO footnotes(id, claim_id, evidence_id, verdict, p, text) VALUES(1, 1, 1, 'supports', 0.9, 'Bridge lost.')")
    ctx.ollama.queue(JUNE_FLOOD)
    await publishing.chapter(ctx, 10)
    await boxsync.sync(ctx, family(ctx))
    f = chapter_file(ctx.box, "010-the-55-flood.md")
    edited = text_of(f).replace("the creek took the bridge", "the creek took our bridge")
    family_edit(f, edited)
    ctx.ollama.queue({"corrections": []})
    await boxsync.sync(ctx, family(ctx))
    assert db.kv_get(c, "chapter.family_owned:10") == "1"

    c.execute("INSERT INTO tellings(id, story_id, narrator_id, text) VALUES(6, 10, 1, ?)", (WALT_MORE,))
    c.execute("INSERT INTO claims(id, story_id, telling_id, text, kind, status) VALUES(2, 10, 6, 'water up to the porch of the Henry place', 'web', 'done')")
    c.execute("INSERT INTO evidence(id, claim_id, source, url) VALUES(2, 2, 'web', 'https://example.org/henry')")
    c.execute("INSERT INTO footnotes(id, claim_id, evidence_id, verdict, p, text) VALUES(2, 2, 2, 'context', 0.6, 'A history of the Henry place.')")
    c.execute("INSERT INTO evidence(id, claim_id, source, url) VALUES(3, 1, 'era5', 'https://archive-api.open-meteo.com/x')")
    c.execute("INSERT INTO footnotes(id, claim_id, evidence_id, verdict, p, text) VALUES(3, 1, 3, 'context', 0.7, '80 mm of rain that day.')")
    etag = str(f["version"])
    ctx.ollama.queue(WALT_MORE)
    await publishing.chapter(ctx, 10)

    text = text_of(f)
    head, added = text.split("### Added after 2026-11-26", 1)
    assert head.startswith(edited.split("<!-- ibid:story=10")[0].rstrip())
    assert "the creek took our bridge" in head and "[^1]" in head
    assert "*Told again by Walt.*" in added
    assert "nobody slept that night at all.[^2]" in added
    assert "- As told: the creek took the bridge[^3]" in added
    assert "[^2]: A history of the Henry place. [Web source](https://example.org/henry)" in added
    assert "[^3]: 80 mm of rain that day. [ERA5 reanalysis](https://archive-api.open-meteo.com/x)" in added
    assert text.rstrip().endswith("-->")
    assert ctx.box.version_writes[-1] == (file_id(ctx.box, "010-the-55-flood.md"), etag)
    assert (ctx.data_dir / "chapters" / "10.md").read_text(encoding="utf-8") == text
    version = f["version"]

    await publishing.chapter(ctx, 10)
    assert f["version"] == version and text_of(f) == text

    family_edit(f, text + "\nJune added a line.\n")
    c.execute("INSERT INTO tellings(id, story_id, narrator_id, text) VALUES(7, 10, 2, 'And the church bell rang all night long over the water.')")
    c.execute("DELETE FROM jobs")
    ctx.ollama.queue("And the church bell rang all night long over the water.")
    await publishing.chapter(ctx, 10)
    assert text_of(f).endswith("June added a line.\n")
    assert "chapters/010-the-55-flood.md" in (db.kv_get(c, "chapter.blocked:10") or "")
    assert ("boxsync", {"family_id": 1}) in queued(c)


async def test_family_owned_story_held_never_clobbers(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.ollama.queue(JUNE_FLOOD)
    await publishing.chapter(ctx, 10)
    await boxsync.sync(ctx, family(ctx))
    f = chapter_file(ctx.box, "010-the-55-flood.md")
    edited = text_of(f) + "\nOur own ending.\n"
    family_edit(f, edited)
    ctx.ollama.queue({"corrections": []})
    await boxsync.sync(ctx, family(ctx))
    ctx.conn.execute("UPDATE stories SET status='private' WHERE id=10")
    await publishing.chapter(ctx, 10)
    assert text_of(f) == edited
    assert db.kv_get(ctx.conn, "chapter.blocked:10")


async def test_unchanged_files_skipped(ctx: Ctx, halloran: dict[str, int]) -> None:
    add_retell_review(ctx.conn)
    ctx.ollama.queue(JUNE_FLOOD)
    await publishing.chapter(ctx, 10)
    await boxsync.sync(ctx, family(ctx))
    for name, extra in [("family.md", "- Ruth (aunt)\n"), ("questions.md", "- [ ] Who built the barn?\n")]:
        fobj = root_file(ctx.box, name)
        family_edit(fobj, text_of(fobj) + extra)
    await boxsync.sync(ctx, family(ctx))
    ctx.box.downloads.clear()
    ctx.box.uploads.clear()
    ctx.box.version_writes.clear()
    calls = len(ctx.ollama.calls)

    report = await boxsync.sync(ctx, family(ctx))

    assert ctx.box.downloads == [] and ctx.box.uploads == [] and ctx.box.version_writes == []
    assert report == boxsync.SyncReport()
    assert len(ctx.ollama.calls) == calls


async def test_boxsync_job_runs_sync(ctx: Ctx, halloran: dict[str, int]) -> None:
    jid = jobs.enqueue(ctx.conn, "boxsync", {"family_id": 1})
    await worker.step(ctx)
    assert ctx.conn.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()[0] == "done"
    assert {f["name"] for f in ctx.box.files.values()} == {"family.md", "questions.md", "review.md"}


def test_chapter_baseline_roundtrip(tmp_path: Path) -> None:
    assert chapter_md.load_baseline(tmp_path, 10) is None
    chapter_md.save_baseline(tmp_path, 10, "# T\n")
    assert chapter_md.load_baseline(tmp_path, 10) == "# T\n"
    assert not list(tmp_path.glob("*.tmp"))


async def test_ibid_own_unrecorded_write_is_not_a_family_edit(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.ollama.queue(JUNE_FLOOD)
    await publishing.chapter(ctx, 10)
    await boxsync.sync(ctx, family(ctx))
    ctx.conn.execute("UPDATE box_files SET sha1=? WHERE path='chapters/010-the-55-flood.md'", ("0" * 40,))
    calls = len(ctx.ollama.calls)

    report = await boxsync.sync(ctx, family(ctx))

    assert report.changed_files == ["chapters/010-the-55-flood.md"] and report.corrections == 0
    assert len(ctx.ollama.calls) == calls
    assert db.kv_get(ctx.conn, "chapter.family_owned:10") is None
    f = chapter_file(ctx.box, "010-the-55-flood.md")
    assert tracked(ctx.conn, "chapters/010-the-55-flood.md")["sha1"] == FakeBox._sha1(f["data"])


async def test_merge_keeps_held_content_private(ctx: Ctx, halloran: dict[str, int]) -> None:
    add_retell_review(ctx.conn)
    ctx.conn.execute("UPDATE stories SET status='private' WHERE id=11")
    dec = ctx.conn.execute(
        "INSERT INTO decisions(kind, subject_type, subject_id, p, action) VALUES('privacy', 'story', 11, 0.7, 'hold')"
    ).lastrowid
    ctx.conn.execute(
        "INSERT INTO reviews(id, decision_id, prompt, box_line_key, status, candidate_story_id) "
        "VALUES(3, ?, 'Keep \"The flood again\" out of the family book? (p=0.70)', ?, 'open', 11)",
        (dec, f"privacy-{dec}"),
    )
    await boxsync.sync(ctx, family(ctx))
    tick(ctx.box, 1, "yes")

    await boxsync.sync(ctx, family(ctx))

    assert ctx.conn.execute("SELECT status FROM stories WHERE id=10").fetchone()[0] == "private"
    review = ctx.conn.execute("SELECT * FROM reviews WHERE status='open'").fetchone()
    assert (review["candidate_story_id"], review["decision_id"]) == (10, dec)
    assert review["id"] > 3
    assert review["prompt"] == 'Keep "The \'55 flood" out of the family book? (p=0.70)'
    assert ctx.conn.execute("SELECT COUNT(*) FROM reviews WHERE status='open'").fetchone()[0] == 1
    md = text_of(root_file(ctx.box, "review.md"))
    assert f"ibid:review={review['id']} " in md and "ibid:review=3 " not in md


async def test_merge_of_held_story_with_answered_review_asks_again(ctx: Ctx, halloran: dict[str, int]) -> None:
    add_retell_review(ctx.conn)
    ctx.conn.execute("UPDATE stories SET status='private' WHERE id=11")
    await boxsync.sync(ctx, family(ctx))
    tick(ctx.box, 1, "yes")

    await boxsync.sync(ctx, family(ctx))

    assert ctx.conn.execute("SELECT status FROM stories WHERE id=10").fetchone()[0] == "private"
    ask = ctx.conn.execute("SELECT * FROM reviews WHERE box_line_key='privacy-story-10'").fetchone()
    assert ask["status"] == "open" and ask["decision_id"] is None
    assert ask["prompt"] == 'Keep "The \'55 flood" out of the family book? (p=1.00)'


async def test_pinecone_outage_does_not_block_family_files(
    ctx: Ctx, halloran: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    await boxsync.sync(ctx, family(ctx))
    db.kv_set(ctx.conn, "memory.reupsert:1", "[5]")
    fam = root_file(ctx.box, "family.md")
    family_edit(fam, text_of(fam) + "- Ruth (aunt)\n")

    async def down(ns: str, records: list[dict[str, Any]]) -> None:
        raise GatewayError("pinecone", 503, "unavailable")

    monkeypatch.setattr(ctx.pinecone, "upsert", down)
    with pytest.raises(GatewayError):
        await boxsync.sync(ctx, family(ctx))
    assert ctx.conn.execute("SELECT COUNT(*) FROM narrators WHERE name='Ruth'").fetchone()[0] == 1
    assert db.kv_get(ctx.conn, "memory.reupsert:1") == "[5]"


async def edit_family_md(ctx: Ctx, extra: str) -> boxsync.SyncReport:
    fam = root_file(ctx.box, "family.md")
    family_edit(fam, familyfile.family_template("Halloran") + extra)
    return await boxsync.sync(ctx, family(ctx))


def narrators(conn: sqlite3.Connection) -> list[tuple[Any, ...]]:
    rows = conn.execute("SELECT id, family_id, name, relation, phone_e164 FROM narrators ORDER BY id").fetchall()
    return [tuple(r) for r in rows]


async def test_family_md_rejects_phone_of_other_family(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.conn.execute("INSERT INTO families(id, slug, name) VALUES(2, 'other', 'Other')")
    ctx.conn.execute("INSERT INTO narrators(id, family_id, name, phone_e164) VALUES(5, 2, 'Otto', '+1 570 555 0177')")
    await boxsync.sync(ctx, family(ctx))
    before = narrators(ctx.conn)
    mallory = "- Mallory (cousin) 570-555-0177 — calls Sunday 16:00 America/New_York"
    walt = "- Walt (grandfather) +1 570 555 0177"

    report = await edit_family_md(ctx, f"{mallory}\n{walt}\n- Ruth (aunt) 570 555 0123\n")

    assert narrators(ctx.conn) == [*before, (6, 1, "Ruth", "aunt", "+15705550123")]
    assert report.unparsed_lines == [
        f"family.md: {mallory} (number already belongs to another family)",
        f"family.md: {walt} (number already belongs to another family)",
    ]
    assert report.narrators_upserted == 1


async def test_family_md_allows_shared_phone_in_family(ctx: Ctx, halloran: dict[str, int]) -> None:
    await boxsync.sync(ctx, family(ctx))
    report = await edit_family_md(
        ctx, "- Walt (grandfather) +1 570 555 0101\n- June (grandmother) +1 570 555 0101\n"
    )
    assert narrators(ctx.conn) == [
        (1, 1, "Walt", "grandfather", "+15705550101"),
        (2, 1, "June", "grandmother", "+15705550101"),
    ]
    assert report.unparsed_lines == [] and report.narrators_upserted == 1


async def test_family_md_same_phone_new_name_is_rename(ctx: Ctx, halloran: dict[str, int]) -> None:
    await boxsync.sync(ctx, family(ctx))
    await edit_family_md(ctx, "- Walter (grandfather) +1 570 555 0101\n- June (grandmother)\n")
    assert narrators(ctx.conn) == [
        (1, 1, "Walter", "grandfather", "+15705550101"),
        (2, 1, "June", "grandmother", "+15705550102"),
    ]
    await edit_family_md(ctx, "- Walter (grandfather) +1 570 555 0101\n- Walt (uncle) +1 570 555 0101\n- June\n")
    assert narrators(ctx.conn)[-1] == (3, 1, "Walt", "uncle", "+15705550101")
    assert len(narrators(ctx.conn)) == 3


def verified(conn: sqlite3.Connection) -> list[tuple[Any, ...]]:
    rows = conn.execute("SELECT name, phone_e164, phone_verified_at FROM narrators ORDER BY id").fetchall()
    return [tuple(r) for r in rows]


async def test_family_md_phone_change_resets_verification(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.conn.execute("UPDATE narrators SET phone_verified_at='2026-11-01T16:00:00Z'")
    await boxsync.sync(ctx, family(ctx))
    await edit_family_md(ctx, "- Walt (grandfather) +1 570 555 0101 — calls Sunday 11:00 America/New_York\n")
    assert verified(ctx.conn) == [
        ("Walt", "+15705550101", "2026-11-01T16:00:00Z"),
        ("June", "+15705550102", "2026-11-01T16:00:00Z"),
    ]

    await edit_family_md(ctx, "- Walt (grandfather) +1 570 555 0199\n- Walter (grandfather) +1 570 555 0102\n")

    assert verified(ctx.conn) == [
        ("Walt", "+15705550199", None),
        ("Walter", "+15705550102", "2026-11-01T16:00:00Z"),
    ]
    await edit_family_md(ctx, "- Ruth (aunt) +1 570 555 0123\n")
    assert verified(ctx.conn)[-1] == ("Ruth", "+15705550123", None)


WALT_LINE = "- Walt (grandfather) +1 570 555 0101 — calls Sunday 11:00 America/New_York"
JUNE_LINE = "- June (grandmother) +1 570 555 0102"


async def synced_walt_and_june(ctx: Ctx) -> None:
    await boxsync.sync(ctx, family(ctx))
    await edit_family_md(ctx, f"{WALT_LINE}\n{JUNE_LINE}\n")
    assert verified(ctx.conn)[0][1] == "+15705550101"


def wrong_number(ctx: Ctx) -> None:
    ctx.conn.execute("UPDATE narrators SET phone_e164=NULL, phone_verified_at=NULL WHERE id=1")
    db.kv_set(ctx.conn, ingest.denied_key(1), json.dumps({"phone": "+15705550101", "at": "2026-11-29T16:10:00Z"}))


async def test_unrelated_family_md_edit_keeps_denied_number_cleared(ctx: Ctx, halloran: dict[str, int]) -> None:
    await synced_walt_and_june(ctx)
    wrong_number(ctx)

    report = await edit_family_md(ctx, f"{WALT_LINE}\n{JUNE_LINE} — calls Saturday 15:00 America/New_York\n")

    assert verified(ctx.conn)[0] == ("Walt", None, None)
    assert db.kv_get(ctx.conn, ingest.denied_key(1)) is not None
    assert len(report.notes) == 1 and "wrong number" in report.notes[0]
    june = ctx.conn.execute("SELECT call_day, call_hour FROM narrators WHERE id=2").fetchone()
    assert tuple(june) == (5, 15)
    walt = ctx.conn.execute("SELECT call_day, call_hour, tz FROM narrators WHERE id=1").fetchone()
    assert tuple(walt) == (6, 11, "America/New_York")


async def test_editing_the_narrator_line_reenters_number(ctx: Ctx, halloran: dict[str, int]) -> None:
    await synced_walt_and_june(ctx)
    wrong_number(ctx)
    retyped = "- Walt (grandfather) +1 (570) 555-0101 — calls Sunday 11:00 America/New_York"

    report = await edit_family_md(ctx, f"{retyped}\n{JUNE_LINE}\n")

    assert verified(ctx.conn)[0] == ("Walt", "+15705550101", None)
    assert db.kv_get(ctx.conn, ingest.denied_key(1)) is None
    assert report.notes == []


async def test_editing_line_clears_pause(ctx: Ctx, halloran: dict[str, int]) -> None:
    await synced_walt_and_june(ctx)
    paused = {"phone": "+15705550101", "count": 3, "at": "2026-12-13T16:30:00Z"}
    db.kv_set(ctx.conn, ingest.paused_key(1), json.dumps(paused))

    unrelated = await edit_family_md(ctx, f"{WALT_LINE}\n- June (grandma) +1 570 555 0102\n")

    assert db.kv_get(ctx.conn, ingest.paused_key(1)) is not None
    [note] = unrelated.notes
    assert "Walt" in note and "3 Sundays in a row" in note and "family.md" in note
    assert verified(ctx.conn)[0] == ("Walt", "+15705550101", None)

    retyped = "- Walt (grandfather) +1 (570) 555-0101 — calls Sunday 11:00 America/New_York"
    edited = await edit_family_md(ctx, f"{retyped}\n- June (grandma) +1 570 555 0102\n")

    assert db.kv_get(ctx.conn, ingest.paused_key(1)) is None
    assert edited.notes == []


async def test_family_can_reenter_denied_number(ctx: Ctx, halloran: dict[str, int]) -> None:
    await boxsync.sync(ctx, family(ctx))
    ctx.conn.execute("UPDATE narrators SET phone_e164=NULL WHERE id=1")
    db.kv_set(ctx.conn, ingest.denied_key(1), json.dumps({"phone": "+15705550101", "at": "2026-11-29T16:10:00Z"}))

    waiting = await boxsync.sync(ctx, family(ctx))

    assert len(waiting.notes) == 1
    note = waiting.notes[0]
    assert "Walt" in note and "2026-11-29" in note and "wrong number" in note and "re-enter" in note
    assert "+1" not in note and "0101" not in note
    stored = json.loads(db.kv_get(ctx.conn, "boxsync.report:1") or "{}")
    assert stored["notes"] == waiting.notes

    again = await edit_family_md(ctx, "- Walt (grandfather) +1 570 555 0101\n")

    assert verified(ctx.conn)[0] == ("Walt", "+15705550101", None)
    assert again.notes == [] and again.unparsed_lines == []
    assert db.kv_get(ctx.conn, ingest.denied_key(1)) is None


async def test_family_md_rejects_reserved_relations(ctx: Ctx, halloran: dict[str, int]) -> None:
    await boxsync.sync(ctx, family(ctx))
    before = narrators(ctx.conn)
    report = await edit_family_md(ctx, "- Gus (guest)\n- Home (Household) +1 570 555 0199\n")
    assert narrators(ctx.conn) == before
    assert report.unparsed_lines == ["family.md: - Gus (guest)", "family.md: - Home (Household) +1 570 555 0199"]


HOME = "Stroudsburg, Pennsylvania"


def add_weather_claims(conn: sqlite3.Connection) -> None:
    """Claims on June's story 10 and on another family's story 20. A new Home re-checks 1, 2 and 9 only: weather
    claims that named no place and found no record."""
    conn.execute("INSERT INTO families(id, slug, name, box_folder_id, pinecone_ns) VALUES(2, 'other', 'Other', '99', 'other')")
    conn.execute("INSERT INTO stories(id, family_id, title) VALUES(20, 2, 'Their Thanksgiving')")
    conn.executemany(
        "INSERT INTO claims(id, story_id, telling_id, text, kind, when_text, where_text, route, route_p, status) "
        "VALUES(?, ?, 5, 'It rained so hard the power went out', 'weather', 'Thanksgiving 1971', ?, ?, ?, ?)",
        [
            (1, 10, None, "weather", 0.9, "done"),
            (2, 10, "  ", "weather", 0.9, "done"),  # a blank place is no place
            (3, 10, "Scranton, PA", "weather", 0.9, "done"),  # the narrator named a place
            (4, 10, None, "weather", 0.9, "done"),  # already has a record
            (5, 10, None, "web", 0.9, "done"),  # another route
            (6, 10, None, "weather", 0.4, "skipped"),  # the route was not confident enough
            (7, 10, None, "weather", 0.9, "pending"),  # research already waiting
            (8, 20, None, "weather", 0.9, "done"),  # another family's claim
            (9, 10, None, "weather", 0.9, "error"),  # research failed earlier
        ],
    )
    conn.execute("INSERT INTO evidence(claim_id, source, excerpt) VALUES(4, 'era5', 'rain')")


def claim_statuses(conn: sqlite3.Connection) -> dict[int, str]:
    return {int(r[0]): str(r[1]) for r in conn.execute("SELECT id, status FROM claims ORDER BY id")}


RECHECKED = [("research", {"claim_id": 1}), ("research", {"claim_id": 2}), ("research", {"claim_id": 9})]


async def test_new_home_rechecks_weather_claims_without_a_place_or_record(ctx: Ctx, halloran: dict[str, int]) -> None:
    await boxsync.sync(ctx, family(ctx))
    add_weather_claims(ctx.conn)
    before = claim_statuses(ctx.conn)

    report = await edit_family_md(ctx, f"- Walt (grandfather)\n\nHome: {HOME}\n")

    assert family(ctx).home_place == HOME
    assert report.research_queued == 3 and report.unparsed_lines == []
    assert queued(ctx.conn) == RECHECKED
    assert claim_statuses(ctx.conn) == {**before, 1: "pending", 2: "pending", 9: "pending"}
    assert ctx.conn.execute("SELECT error FROM claims WHERE id=9").fetchone()[0] is None
    assert ctx.conn.execute("SELECT home_place FROM families WHERE id=2").fetchone()[0] is None


async def test_unchanged_home_queues_nothing_and_a_repeat_sync_is_idempotent(ctx: Ctx, halloran: dict[str, int]) -> None:
    await boxsync.sync(ctx, family(ctx))
    add_weather_claims(ctx.conn)
    await edit_family_md(ctx, f"Home: {HOME}\n")
    statuses = claim_statuses(ctx.conn)

    again = await boxsync.sync(ctx, family(ctx))
    retyped = await edit_family_md(ctx, "- Ruth (aunt)\n\n  home :  Stroudsburg ,Pennsylvania\n")

    assert again.research_queued == 0 and retyped.research_queued == 0
    assert retyped.narrators_upserted == 1 and family(ctx).home_place == HOME
    assert queued(ctx.conn) == RECHECKED and claim_statuses(ctx.conn) == statuses

    moved = await edit_family_md(ctx, "Home: East Stroudsburg, Pennsylvania\n")

    assert moved.research_queued == 0 and queued(ctx.conn) == RECHECKED
    assert family(ctx).home_place == "East Stroudsburg, Pennsylvania"


async def test_changed_home_rechecks_claims_still_without_a_record(ctx: Ctx, halloran: dict[str, int]) -> None:
    await boxsync.sync(ctx, family(ctx))
    add_weather_claims(ctx.conn)
    await edit_family_md(ctx, "Home: Stroudsburg, Ohio\n")
    ctx.conn.execute("UPDATE jobs SET status='done'")
    ctx.conn.execute("UPDATE claims SET status='done' WHERE id IN (1, 2, 9)")
    ctx.conn.execute("INSERT INTO evidence(claim_id, source, excerpt) VALUES(2, 'era5', 'found this time')")

    report = await edit_family_md(ctx, f"Home: {HOME}\n")

    assert family(ctx).home_place == HOME and report.research_queued == 2
    assert queued(ctx.conn) == [("research", {"claim_id": 1}), ("research", {"claim_id": 9})]


async def test_home_line_removed_or_unusable_clears_the_home(ctx: Ctx, halloran: dict[str, int]) -> None:
    await boxsync.sync(ctx, family(ctx))
    add_weather_claims(ctx.conn)
    await edit_family_md(ctx, f"Home: {HOME}\n")
    ctx.conn.execute("DELETE FROM jobs")

    unusable = await edit_family_md(ctx, "Home: 12 Main Street, Stroudsburg, PA 18360\n")

    assert family(ctx).home_place is None and unusable.research_queued == 0
    assert unusable.unparsed_lines == ["family.md: Home: 12 Main Street, Stroudsburg, PA 18360"]
    notes = text_of(root_file(ctx.box, "review.md"))
    assert "Ibid could not use this line in family.md: Home: 12 Main Street, Stroudsburg, PA 18360" in notes

    await edit_family_md(ctx, f"Home: {HOME}\n")
    ctx.conn.execute("DELETE FROM jobs")
    removed = await edit_family_md(ctx, "- Walt (grandfather)\n")

    assert family(ctx).home_place is None and removed.research_queued == 0 and queued(ctx.conn) == []


async def test_home_added_in_box_footnotes_the_weather_after_the_next_sync(ctx: Ctx, halloran: dict[str, int]) -> None:
    await boxsync.sync(ctx, family(ctx))
    ctx.conn.execute(
        "INSERT INTO claims(id, story_id, telling_id, text, kind, when_text, route, route_p, status) "
        "VALUES(1, 10, 5, 'It rained so hard the power went out', 'weather', 'Thanksgiving 1971', 'weather', 0.9, 'done')"
    )
    ctx.jev.answers["verdict_e"] = ("supports", 0.95)
    await edit_family_md(ctx, f"Home: {HOME}\n")
    geo = {"results": [{"name": "Stroudsburg", "latitude": 40.98686, "longitude": -75.19463, "admin1": "Pennsylvania"}]}
    days = {"time": ["1971-11-24", "1971-11-25", "1971-11-26"], "precipitation_sum": [0.3, 47.2, 1.1],
            "snowfall_sum": [0.0, 0.0, 0.0], "temperature_2m_max": [6.1, 2.0, 3.4], "temperature_2m_min": [-1.0, 1.1, -0.5]}
    with respx.mock:
        respx.get("https://geocoding-api.open-meteo.com/v1/search").mock(return_value=httpx.Response(200, json=geo))
        respx.get("https://archive-api.open-meteo.com/v1/archive").mock(return_value=httpx.Response(200, json={"daily": days}))
        async with httpx.AsyncClient() as http:
            ctx.source_deps = SourceDeps(http=http)
            assert await worker.step(ctx)

    note = ctx.conn.execute("SELECT text FROM footnotes WHERE claim_id=1").fetchone()[0]
    assert f"{HOME} (the family's home in family.md)" in note and "47.2 mm" in note
    assert ctx.conn.execute("SELECT status FROM claims WHERE id=1").fetchone()[0] == "done"
    assert queued(ctx.conn) == [("chapter", {"story_id": 10})]


async def test_family_md_written_with_the_home_ibid_knows(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.conn.execute("UPDATE families SET home_place=? WHERE id=1", (HOME,))
    add_weather_claims(ctx.conn)

    report = await boxsync.sync(ctx, family(ctx))

    assert f"\nHome: {HOME}\n" in text_of(root_file(ctx.box, "family.md"))
    assert report.research_queued == 0 and queued(ctx.conn) == []
    assert family(ctx).home_place == HOME


def add_open_privacy(conn: sqlite3.Connection, review_id: int, story_id: int, p: float, title: str) -> int:
    dec = int(
        conn.execute(
            "INSERT INTO decisions(kind, subject_type, subject_id, p, action) VALUES('privacy', 'story', ?, ?, 'hold')",
            (story_id, p),
        ).lastrowid
        or 0
    )
    conn.execute(
        "INSERT INTO reviews(id, decision_id, prompt, box_line_key, status, candidate_story_id) VALUES(?,?,?,?,'open',?)",
        (review_id, dec, f'Keep "{title}" out of the family book? (p={p:.2f})', f"privacy-{dec}", story_id),
    )
    return dec


def add_duplicate_privacy(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO reviews(id, prompt, box_line_key, status, candidate_story_id) VALUES(4, ?, 'privacy-story-10', 'open', 10)",
        ('Keep "The \'55 flood" out of the family book? (p=1.00)',),
    )


def privacy_items(md: str) -> list[str]:
    return [line for line in md.split("\n") if line.startswith("Keep ")]


@pytest.mark.parametrize(("p_provisional", "kept"), [(0.7, 2), (0.9, 3), (0.8, 2)])
async def test_merge_folds_privacy_reviews_to_one(
    ctx: Ctx, halloran: dict[str, int], p_provisional: float, kept: int
) -> None:
    """kept: whose question survives the fold; it is re-filed under a new review id."""
    add_retell_review(ctx.conn)
    add_privacy_review(ctx.conn)
    ctx.conn.execute("UPDATE stories SET status='private' WHERE id=11")
    add_open_privacy(ctx.conn, 3, 11, p_provisional, "The flood again")
    await boxsync.sync(ctx, family(ctx))
    tick(ctx.box, 1, "yes")

    await boxsync.sync(ctx, family(ctx))

    rows = ctx.conn.execute(
        "SELECT id, candidate_story_id, status, prompt FROM reviews WHERE box_line_key LIKE 'privacy-%'"
    ).fetchall()
    assert [(r["candidate_story_id"], r["status"]) for r in rows] == [(10, "open")]
    assert rows[0]["id"] > 3
    retired = ctx.conn.execute("SELECT status FROM reviews WHERE id IN (2, 3) ORDER BY id").fetchall()
    assert [r[0] for r in retired] == ["no", "no"]
    p = 0.8 if kept == 2 else p_provisional
    assert rows[0]["prompt"] == f'Keep "The \'55 flood" out of the family book? (p={p:.2f})'
    assert ctx.conn.execute("SELECT status FROM stories WHERE id=10").fetchone()[0] == "private"
    assert privacy_items(text_of(root_file(ctx.box, "review.md"))) == [rows[0]["prompt"]]


async def test_release_blocked_while_other_privacy_review_open(ctx: Ctx, halloran: dict[str, int]) -> None:
    add_privacy_review(ctx.conn)
    add_duplicate_privacy(ctx.conn)
    ctx.conn.execute("INSERT INTO claims(id, story_id, text, status) VALUES(1, 10, 'x', 'skipped_private')")
    await boxsync.sync(ctx, family(ctx))
    assert len(privacy_items(text_of(root_file(ctx.box, "review.md")))) == 1
    ctx.conn.execute("DELETE FROM jobs")

    assert await reviews.resolve_review(ctx, family(ctx), 2, "no")

    assert ctx.conn.execute("SELECT status FROM stories WHERE id=10").fetchone()[0] == "private"
    statuses = ctx.conn.execute("SELECT id, status FROM reviews ORDER BY id").fetchall()
    assert [tuple(r) for r in statuses] == [(2, "no"), (4, "open")]
    assert ctx.conn.execute("SELECT status FROM claims WHERE id=1").fetchone()[0] == "skipped_private"
    assert queued(ctx.conn) == []


async def test_privacy_yes_beats_no_in_same_read(ctx: Ctx, halloran: dict[str, int]) -> None:
    dec = add_privacy_review(ctx.conn)
    add_duplicate_privacy(ctx.conn)
    await boxsync.sync(ctx, family(ctx))
    f = root_file(ctx.box, "review.md")
    family_edit(
        f,
        familyfile.REVIEW_HEADER
        + "\n<!-- ibid:review=2 -->\nKeep \"The '55 flood\" out of the family book? (p=0.80)\n- [ ] yes\n- [x] no\n"
        + "\n<!-- ibid:review=4 -->\nKeep “The ’55 flood” out of the family book? (p=1.00)\n- [x] yes\n- [ ] no\n",
    )
    ctx.conn.execute("DELETE FROM jobs")

    report = await boxsync.sync(ctx, family(ctx))

    assert report.reviews_resolved == 2
    statuses = ctx.conn.execute("SELECT id, status FROM reviews ORDER BY id").fetchall()
    assert [tuple(r) for r in statuses] == [(2, "yes"), (4, "yes")]
    assert ctx.conn.execute("SELECT status FROM stories WHERE id=10").fetchone()[0] == "private"
    assert ctx.conn.execute("SELECT action FROM decisions WHERE id=?", (dec,)).fetchone()[0] == "hold"
    assert queued(ctx.conn) == []


async def test_released_story_with_edited_placeholder_returns_to_book(
    ctx: Ctx, halloran: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[list[str]] = []

    def build(name: str, chapters: list[str]) -> bytes:
        built.append(list(chapters))
        return b"%PDF"

    monkeypatch.setattr(publishing.typeset, "build", build)
    ctx.ollama.queue(JUNE_FLOOD)
    await publishing.chapter(ctx, 10)
    add_privacy_review(ctx.conn)
    await publishing.chapter(ctx, 10)
    f = chapter_file(ctx.box, "010-the-55-flood.md")
    assert "<!-- ibid:story=10 held -->" in text_of(f)
    family_edit(f, text_of(f).replace("*This chapter is held for family review.*", "June wants this one back."))
    await boxsync.sync(ctx, family(ctx))
    assert db.kv_get(ctx.conn, "chapter.family_owned:10") == "1"
    tick(ctx.box, 2, "no")
    await boxsync.sync(ctx, family(ctx))
    assert ctx.conn.execute("SELECT status FROM stories WHERE id=10").fetchone()[0] == "active"

    await publishing.chapter(ctx, 10)

    text = text_of(f)
    assert "June wants this one back." in text and JUNE_FLOOD in text
    assert "held -->" not in text and text.rstrip().endswith("<!-- ibid:story=10 -->")
    await publishing.book(ctx, 1)
    assert built and any("June wants this one back." in c for c in built[-1])


async def test_removed_question_is_withdrawn(ctx: Ctx, halloran: dict[str, int]) -> None:
    await boxsync.sync(ctx, family(ctx))
    q = root_file(ctx.box, "questions.md")
    family_edit(
        q,
        familyfile.QUESTIONS_TEMPLATE
        + "- [ ] @Walt Who built the bridge?\n- [ ] What was your first car?\n- [ ] @June Who taught you to dance?\n"
        "- [ ] @June Where did you meet Walt?\n",
    )
    await boxsync.sync(ctx, family(ctx))
    ctx.conn.execute("INSERT INTO calls(id, narrator_id, direction, status) VALUES(7, 1, 'outbound', 'ingested')")
    ctx.conn.execute("UPDATE questions SET asked_call_id=7 WHERE narrator_id=1 AND text='Who built the bridge?'")
    ctx.conn.execute("INSERT INTO questions(narrator_id, text, source) VALUES(1, 'What did you do in the war?', 'agent')")
    family_edit(
        q,
        familyfile.QUESTIONS_TEMPLATE + "- [ ] @Walt Who taught you to dance?\n- [x] @June Where did you meet Walt?\n",
    )

    report = await boxsync.sync(ctx, family(ctx))

    rows = ctx.conn.execute("SELECT narrator_id, text, source, asked_call_id FROM questions ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [
        (1, "Who built the bridge?", "family", 7),
        (1, "What did you do in the war?", "agent", None),
        (1, "Who taught you to dance?", "family", None),
    ]
    assert report.questions_withdrawn == 4 and report.questions_added == 1


async def test_phoneless_narrator_not_required_for_asked_mark(ctx: Ctx, halloran: dict[str, int]) -> None:
    await boxsync.sync(ctx, family(ctx))
    await edit_family_md(ctx, "- Ruth (aunt)\n")
    q = root_file(ctx.box, "questions.md")
    family_edit(q, familyfile.QUESTIONS_TEMPLATE + "- [ ] What was your first car?\n")
    await boxsync.sync(ctx, family(ctx))
    assert ctx.conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 3
    ctx.conn.execute("INSERT INTO calls(id, narrator_id, direction, status) VALUES(7, 1, 'outbound', 'ingested')")
    ctx.conn.execute("UPDATE questions SET asked_call_id=7 WHERE narrator_id IN (1, 2)")

    await boxsync.sync(ctx, family(ctx))

    assert "- [x] What was your first car? (asked 2026-11-26)" in text_of(q)
    ctx.box.downloads.clear()
    await boxsync.sync(ctx, family(ctx))
    assert ctx.box.downloads == []


def add_inherited_privacy(conn: sqlite3.Connection) -> None:
    """P=11 is held because its candidate was private: review 3, no decision."""
    conn.execute("UPDATE stories SET status='private' WHERE id=11")
    conn.execute(
        "INSERT INTO reviews(id, decision_id, prompt, box_line_key, status, candidate_story_id) "
        "VALUES(3, NULL, ?, 'privacy-story-11', 'open', 11)",
        ('Keep "The flood again" out of the family book? (p=0.80)',),
    )


async def test_privacy_no_and_merge_same_read_keeps_survivor_private(ctx: Ctx, halloran: dict[str, int]) -> None:
    add_retell_review(ctx.conn)
    add_privacy_review(ctx.conn)
    add_inherited_privacy(ctx.conn)
    await boxsync.sync(ctx, family(ctx))
    tick(ctx.box, 2, "yes")
    tick(ctx.box, 1, "yes")
    tick(ctx.box, 3, "no")

    report = await boxsync.sync(ctx, family(ctx))

    assert report.reviews_resolved == 3
    assert ctx.conn.execute("SELECT status FROM stories WHERE id=10").fetchone()[0] == "private"
    story = ctx.conn.execute("SELECT status, merged_into FROM stories WHERE id=11").fetchone()
    assert tuple(story) == ("merged", 10)
    rows = ctx.conn.execute("SELECT id, status, candidate_story_id FROM reviews ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [(1, "yes", 10), (2, "yes", 10), (3, "no", 11)]
    assert privacy_items(text_of(root_file(ctx.box, "review.md"))) == []


async def test_privacy_no_after_earlier_yes_and_merge_keeps_survivor_private(
    ctx: Ctx, halloran: dict[str, int]
) -> None:
    add_retell_review(ctx.conn)
    add_privacy_review(ctx.conn)
    await boxsync.sync(ctx, family(ctx))
    tick(ctx.box, 2, "yes")
    await boxsync.sync(ctx, family(ctx))
    assert ctx.conn.execute("SELECT status FROM reviews WHERE id=2").fetchone()[0] == "yes"
    add_inherited_privacy(ctx.conn)
    await boxsync.sync(ctx, family(ctx))
    tick(ctx.box, 1, "yes")
    tick(ctx.box, 3, "no")

    await boxsync.sync(ctx, family(ctx))

    assert ctx.conn.execute("SELECT status FROM stories WHERE id=10").fetchone()[0] == "private"
    assert ctx.conn.execute("SELECT merged_into FROM stories WHERE id=11").fetchone()[0] == 10
    assert ctx.conn.execute("SELECT status FROM reviews WHERE id=3").fetchone()[0] == "no"


async def test_privacy_answer_on_stale_prompt_is_not_applied(
    ctx: Ctx, halloran: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_retell_review(ctx.conn)
    add_inherited_privacy(ctx.conn)
    await boxsync.sync(ctx, family(ctx))
    tick(ctx.box, 1, "yes")
    real = ctx.box.download

    async def racing_download(fid: str) -> bytes:
        data = await real(fid)
        if ctx.box.files[fid]["name"] == "review.md":
            family_edit(ctx.box.files[fid], data.decode() + "\nJune was typing here.\n")
        return data

    monkeypatch.setattr(ctx.box, "download", racing_download)
    await boxsync.sync(ctx, family(ctx))
    monkeypatch.setattr(ctx.box, "download", real)
    review = ctx.conn.execute("SELECT * FROM reviews WHERE candidate_story_id=10 AND status='open'").fetchone()
    assert review["id"] > 3 and review["box_line_key"] == "privacy-story-11"
    assert ctx.conn.execute("SELECT status FROM reviews WHERE id=3").fetchone()[0] == "no"
    assert 'Keep "The flood again"' in text_of(root_file(ctx.box, "review.md"))
    tick(ctx.box, 3, "no")

    await boxsync.sync(ctx, family(ctx))

    assert ctx.conn.execute("SELECT status FROM stories WHERE id=10").fetchone()[0] == "private"
    assert ctx.conn.execute("SELECT status FROM reviews WHERE id=?", (review["id"],)).fetchone()[0] == "open"
    md = text_of(root_file(ctx.box, "review.md"))
    assert privacy_items(md) == ['Keep "The \'55 flood" out of the family book? (p=0.80)']


async def test_review_yes_between_two_narrators_records_two_versions(ctx: Ctx, halloran: dict[str, int]) -> None:
    add_retell_review(ctx.conn)
    ctx.conn.execute("DELETE FROM disagreements")
    ctx.ollama.queue([{"field": "the weather", "version_a": "rain", "version_b": "snow"}])
    ctx.jev.answers.update({"two_versions_": 0.9})
    await boxsync.sync(ctx, family(ctx))
    tick(ctx.box, 1, "yes")

    await boxsync.sync(ctx, family(ctx))

    rows = ctx.conn.execute("SELECT story_a, field, version_a, version_b, telling_a, telling_b FROM disagreements").fetchall()
    assert [tuple(r) for r in rows] == [(10, "the weather", "rain", "snow", 5, 6)]
    assert ctx.conn.execute("SELECT story_id FROM tellings WHERE id=6").fetchone()[0] == 10


async def test_review_yes_merges_even_when_two_versions_fails(ctx: Ctx, halloran: dict[str, int]) -> None:
    add_retell_review(ctx.conn)
    ctx.conn.execute("DELETE FROM disagreements")
    await boxsync.sync(ctx, family(ctx))
    tick(ctx.box, 1, "yes")

    report = await boxsync.sync(ctx, family(ctx))  # no model reply queued: the check fails, the merge does not

    assert report.reviews_resolved == 1
    assert ctx.conn.execute("SELECT story_id FROM tellings WHERE id=6").fetchone()[0] == 10
    assert ctx.conn.execute("SELECT COUNT(*) FROM disagreements").fetchone()[0] == 0


async def test_review_yes_by_the_same_narrator_checks_no_versions(ctx: Ctx, halloran: dict[str, int]) -> None:
    add_retell_review(ctx.conn)
    ctx.conn.execute("DELETE FROM disagreements")
    ctx.conn.execute("UPDATE tellings SET narrator_id=2 WHERE id=6")
    await boxsync.sync(ctx, family(ctx))
    tick(ctx.box, 1, "yes")

    await boxsync.sync(ctx, family(ctx))

    assert ctx.ollama.calls == [] or all(c["schema"] is None for c in ctx.ollama.calls)
    assert ctx.conn.execute("SELECT COUNT(*) FROM disagreements").fetchone()[0] == 0
