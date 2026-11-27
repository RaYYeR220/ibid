import json
import sqlite3
from typing import Any

import pytest

from ibid import db, jobs, worker
from ibid.context import Ctx
from ibid.pipeline import ingest, publishing
from ibid.pipeline.chapter import CHAPTERS_FOLDER, HELD_FOLDER
from ibid.providers.elevenlabs import Conversation, Turn
from tests.conftest import JUNE_FLOOD
from tests.fakes import FakeBox, signed_call

BARN = (
    "My father built the barn on Mill Road in the spring of 1951 and every Saturday night that "
    "summer the whole valley came out to dance there until the lamps ran dry."
)
WALT_FLOOD = "It was 1956 when the creek came up, and I watched it all from the bridge with my brother."


def files_in(box: FakeBox, folder_name: str) -> dict[str, dict[str, Any]]:
    ids = {i for i, (_, name) in box.folders.items() if name == folder_name}
    return {f["name"]: f for f in box.files.values() if f["folder"] in ids}


def root_files(box: FakeBox) -> dict[str, dict[str, Any]]:
    return {f["name"]: f for f in box.files.values() if f["folder"] == FakeBox.ROOT}


def queued(conn: sqlite3.Connection) -> list[tuple[str, dict[str, Any]]]:
    rows = conn.execute("SELECT kind, payload_json FROM jobs WHERE status='queued' ORDER BY id").fetchall()
    return [(r["kind"], json.loads(r["payload_json"])) for r in rows]


async def drain(ctx: Ctx) -> None:
    for _ in range(50):
        if not await worker.step(ctx):
            return
    raise AssertionError("job queue did not drain")


@pytest.fixture
def fake_pdf(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    built: list[list[str]] = []

    def build(name: str, chapters: list[str]) -> bytes:
        built.append(list(chapters))
        return f"%PDF {name} {len(built)}".encode()

    monkeypatch.setattr(publishing.typeset, "build", build)
    return built


def add_walt_telling(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO tellings(id, story_id, call_id, narrator_id, text) VALUES(6, 10, NULL, 1, ?)", (WALT_FLOOD,)
    )


async def test_private_story_published_held(ctx: Ctx, halloran: dict[str, int], fake_pdf: list) -> None:
    turns = [Turn("agent", "Tell me about the barn.", 0.0), Turn("user", BARN, 5.0)]
    ctx.elevenlabs.add(Conversation("conv_h", turns, signed_call(ctx, 1), None, "done"))
    ctx.jev.answers["privacy"] = 0.8
    ctx.ollama.queue([{"title": "The barn dance", "text": "...", "start_s": 4, "end_s": 6}], [], BARN)
    await ingest.ingest_conversation(ctx, "conv_h")
    await drain(ctx)
    held = files_in(ctx.box, HELD_FOLDER)
    assert list(held) == ["011-the-barn-dance.md"]
    assert "Saturday night" in held["011-the-barn-dance.md"]["data"].decode()
    assert files_in(ctx.box, CHAPTERS_FOLDER) == {}
    assert "Book.pdf" not in root_files(ctx.box)
    assert fake_pdf == []


async def test_disagreement_with_private_partner_dropped(ctx: Ctx, halloran: dict[str, int]) -> None:
    add_walt_telling(ctx.conn)
    ctx.conn.execute("INSERT INTO stories(id, family_id, title, status) VALUES(20, 1, 'Mother''s illness', 'private')")
    ctx.conn.execute("INSERT INTO tellings(id, story_id, narrator_id, text) VALUES(7, 20, 2, 'secret')")
    ctx.conn.executemany(
        "INSERT INTO disagreements(story_a, story_b, field, version_a, version_b, p, telling_a, telling_b) "
        "VALUES(?,?,?,?,?,?,?,?)",
        [
            (10, None, "the year", "1955", "1956", 0.9, 5, 6),
            (10, 20, "the doctor", "Dr. Moss", "Dr. Kell", 0.9, 5, 7),
            (20, 10, "the hospital", "St. Luke's", "Pocono", 0.9, 7, 6),
        ],
    )
    ctx.ollama.queue(WALT_FLOOD)
    await publishing.chapter(ctx, 10)
    md = files_in(ctx.box, CHAPTERS_FOLDER)["010-the-55-flood.md"]["data"].decode()
    assert "June remembers the year as 1955. Walt remembers it as 1956. Both kept." in md
    assert "doctor" not in md and "Moss" not in md and "hospital" not in md and "Luke" not in md
    assert "*June & Walt · told 2 times*" in md


async def test_disagreement_with_active_partner_kept(ctx: Ctx, halloran: dict[str, int]) -> None:
    add_walt_telling(ctx.conn)
    ctx.conn.execute("INSERT INTO stories(id, family_id, title, status) VALUES(20, 1, 'The bridge', 'active')")
    ctx.conn.execute("INSERT INTO tellings(id, story_id, narrator_id, text) VALUES(7, 20, 1, 'bridge')")
    ctx.conn.execute(
        "INSERT INTO disagreements(story_a, story_b, field, version_a, version_b, p, telling_a, telling_b) "
        "VALUES(20, 10, 'the month', 'July', 'August', 0.9, 7, 5)"
    )
    ctx.ollama.queue(WALT_FLOOD)
    await publishing.chapter(ctx, 10)
    md = files_in(ctx.box, CHAPTERS_FOLDER)["010-the-55-flood.md"]["data"].decode()
    assert "Walt remembers the month as July. June remembers it as August." in md


async def test_chapter_footnote_links_source(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.conn.execute(
        "INSERT INTO claims(id, story_id, telling_id, text, kind, status) VALUES(1, 10, 5, 'the creek took the bridge', 'newspaper', 'done')"
    )
    ctx.conn.execute(
        "INSERT INTO evidence(id, claim_id, source, url, title, published, excerpt) "
        "VALUES(1, 1, 'loc', 'https://chroniclingamerica.loc.gov/x', 'Pocono Record', '1955-08-19', 'Bridge lost.')"
    )
    ctx.conn.execute(
        "INSERT INTO footnotes(claim_id, evidence_id, verdict, p, text) "
        "VALUES(1, 1, 'supports', 0.9, 'Pocono Record, 1955-08-19: Bridge lost.')"
    )
    ctx.ollama.queue(JUNE_FLOOD)
    await publishing.chapter(ctx, 10)
    md = files_in(ctx.box, CHAPTERS_FOLDER)["010-the-55-flood.md"]["data"].decode()
    assert "all afternoon.[^1]" in md
    assert (
        "[^1]: Pocono Record, 1955-08-19: Bridge lost. [Chronicling America](https://chroniclingamerica.loc.gov/x)"
        in md
    )
    assert queued(ctx.conn) == [("book", {"family_id": 1})]


async def test_chapter_human_edit_does_not_retry_and_enqueues_boxsync(
    ctx: Ctx, halloran: dict[str, int]
) -> None:
    ctx.ollama.queue(JUNE_FLOOD)
    first = jobs.enqueue(ctx.conn, "chapter", {"story_id": 10})
    await worker.step(ctx)
    assert ctx.conn.execute("SELECT status FROM jobs WHERE id=?", (first,)).fetchone()[0] == "done"
    path = files_in(ctx.box, CHAPTERS_FOLDER)["010-the-55-flood.md"]
    path["data"] = b"# The '55 flood\n\nJune's own edit.\n"
    path["version"] += 1
    ctx.conn.execute("UPDATE jobs SET status='done'")

    again = jobs.enqueue(ctx.conn, "chapter", {"story_id": 10})
    await worker.step(ctx)

    job = ctx.conn.execute("SELECT * FROM jobs WHERE id=?", (again,)).fetchone()
    assert (job["status"], job["attempts"]) == ("done", 1)
    assert path["data"] == b"# The '55 flood\n\nJune's own edit.\n"
    note = db.kv_get(ctx.conn, "chapter.blocked:10")
    assert note is not None and "chapters/010-the-55-flood.md" in note
    assert ("boxsync", {"family_id": 1}) in queued(ctx.conn)
    assert len(ctx.ollama.calls) == 1


async def test_chapter_success_clears_blocked_note(ctx: Ctx, halloran: dict[str, int]) -> None:
    db.kv_set(ctx.conn, "chapter.blocked:10", "old reason")
    ctx.ollama.queue(JUNE_FLOOD)
    await publishing.chapter(ctx, 10)
    assert db.kv_get(ctx.conn, "chapter.blocked:10") is None


async def test_book_job_writes_dated_copy_when_book_edited(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.ollama.queue(JUNE_FLOOD)
    await publishing.chapter(ctx, 10)
    await publishing.book(ctx, 1)
    book = root_files(ctx.box)["Book.pdf"]
    assert book["data"].startswith(b"%PDF")
    row = ctx.conn.execute("SELECT * FROM box_files WHERE path=?", (publishing.book_key(1, "Book.pdf"),)).fetchone()
    assert row is not None and row["etag"] == "1"

    book["data"] = b"%PDF annotated by the family"
    book["version"] += 1
    await publishing.book(ctx, 1)

    files = root_files(ctx.box)
    assert files["Book.pdf"]["data"] == b"%PDF annotated by the family"
    dated = files["Book-2026-11-26.pdf"]
    assert dated["data"].startswith(b"%PDF") and dated["version"] == 1

    await publishing.book(ctx, 1)
    files = root_files(ctx.box)
    assert set(files) == {"Book.pdf", "Book-2026-11-26.pdf"}
    assert files["Book-2026-11-26.pdf"]["version"] == 2
    assert files["Book.pdf"]["data"] == b"%PDF annotated by the family"


async def test_book_job_versions_own_copy(ctx: Ctx, halloran: dict[str, int], fake_pdf: list) -> None:
    ctx.ollama.queue(JUNE_FLOOD)
    await publishing.chapter(ctx, 10)
    await publishing.book(ctx, 1)
    await publishing.book(ctx, 1)
    files = root_files(ctx.box)
    assert set(files) == {"Book.pdf"}
    assert files["Book.pdf"]["version"] == 2 and files["Book.pdf"]["data"] == b"%PDF Halloran 2"
    assert len(fake_pdf) == 2 and len(fake_pdf[0]) == 1 and fake_pdf[0][0].startswith("# The '55 flood")


async def test_book_job_removed_book_gets_dated_copy(ctx: Ctx, halloran: dict[str, int], fake_pdf: list) -> None:
    ctx.ollama.queue(JUNE_FLOOD)
    await publishing.chapter(ctx, 10)
    await publishing.book(ctx, 1)
    book_id = next(i for i, f in ctx.box.files.items() if f["name"] == "Book.pdf")
    del ctx.box.files[book_id]
    await publishing.book(ctx, 1)
    assert set(root_files(ctx.box)) == {"Book-2026-11-26.pdf"}


async def test_book_job_never_overwrites_foreign_book(ctx: Ctx, halloran: dict[str, int], fake_pdf: list) -> None:
    await ctx.box.upload(FakeBox.ROOT, "Book.pdf", b"a family scan")
    ctx.ollama.queue(JUNE_FLOOD)
    await publishing.chapter(ctx, 10)
    await publishing.book(ctx, 1)
    files = root_files(ctx.box)
    assert files["Book.pdf"]["data"] == b"a family scan"
    assert "Book-2026-11-26.pdf" in files


async def test_book_reads_family_edits_sorted_and_skips_non_markdown(
    ctx: Ctx, halloran: dict[str, int], fake_pdf: list
) -> None:
    folder = await ctx.box.ensure_folder(FakeBox.ROOT, CHAPTERS_FOLDER)
    await ctx.box.upload(folder, "Recipes.md", b"# Recipes\n\nsecond")
    await ctx.box.upload(folder, "010-a.md", b"# A\n\nfirst, as June rewrote it")
    await ctx.box.upload(folder, "notes.txt", b"not a chapter")
    await publishing.book(ctx, 1)
    assert fake_pdf == [["# A\n\nfirst, as June rewrote it", "# Recipes\n\nsecond"]]


async def test_book_skips_private_and_merged_story_files(ctx: Ctx, halloran: dict[str, int], fake_pdf: list) -> None:
    ctx.conn.executemany(
        "INSERT INTO stories(id, family_id, title, status) VALUES(?, 1, ?, ?)",
        [(20, "Mother's illness", "private"), (30, "The old flood", "merged"), (31, "Elsewhere", "active")],
    )
    ctx.conn.execute("INSERT INTO families(id, slug, name) VALUES(9, 'other', 'Other')")
    ctx.conn.execute("INSERT INTO stories(id, family_id, title, status) VALUES(90, 9, 'Not ours', 'active')")
    folder = await ctx.box.ensure_folder(FakeBox.ROOT, CHAPTERS_FOLDER)
    keep = "# The '55 flood\n\nkept\n\n<!-- ibid:story=10 sha=abc -->\n"
    await ctx.box.upload(folder, "010-the-55-flood.md", keep.encode())
    await ctx.box.upload(folder, "020-mothers-illness.md", b"# Mother\n\nJune's edit\n\n<!-- ibid:story=20 sha=x -->\n")
    await ctx.box.upload(folder, "030-the-old-flood.md", b"# The old flood\n\ntrailer removed by hand")
    await ctx.box.upload(folder, "031-renamed.md", b"# Moved\n\n<!-- ibid:story=20 sha=y -->\n")
    await ctx.box.upload(folder, "040-ghost.md", b"# Ghost\n\nno such story")
    await ctx.box.upload(folder, "090-not-ours.md", b"# Not ours\n\n<!-- ibid:story=90 sha=z -->\n")
    await publishing.book(ctx, 1)
    assert fake_pdf == [[keep, "# Ghost\n\nno such story"]]


async def test_book_includes_family_written_chapter(ctx: Ctx, halloran: dict[str, int], fake_pdf: list) -> None:
    ctx.conn.execute("UPDATE stories SET status='private' WHERE id=10")
    folder = await ctx.box.ensure_folder(FakeBox.ROOT, CHAPTERS_FOLDER)
    await ctx.box.upload(folder, "010-the-55-flood.md", b"# Flood\n\n<!-- ibid:story=10 sha=a -->\n")
    await ctx.box.upload(folder, "Grandma's recipes.md", b"# Grandma's recipes\n\nTwo cups of flour.")
    await publishing.book(ctx, 1)
    assert fake_pdf == [["# Grandma's recipes\n\nTwo cups of flour."]]
    assert "Book.pdf" in root_files(ctx.box)


async def test_book_rebuilt_without_chapters_once_a_book_exists(
    ctx: Ctx, halloran: dict[str, int], fake_pdf: list
) -> None:
    ctx.ollama.queue(JUNE_FLOOD)
    await publishing.chapter(ctx, 10)
    await publishing.book(ctx, 1)
    ctx.conn.execute("UPDATE stories SET status='private' WHERE id=10")
    await publishing.book(ctx, 1)
    assert len(fake_pdf) == 2 and fake_pdf[1] == []
    assert root_files(ctx.box)["Book.pdf"]["version"] == 2


def merge_10_into(ctx: Ctx, status: str = "active") -> None:
    ctx.conn.execute("INSERT INTO stories(id, family_id, title, status) VALUES(11, 1, 'The big flood', ?)", (status,))
    ctx.conn.execute("UPDATE stories SET status='merged', merged_into=11 WHERE id=10")
    ctx.conn.execute("DELETE FROM jobs")


async def test_merged_story_public_copy_replaced_with_placeholder(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.ollama.queue(JUNE_FLOOD)
    await publishing.chapter(ctx, 10)
    merge_10_into(ctx)
    await publishing.chapter(ctx, 10)
    md = files_in(ctx.box, CHAPTERS_FOLDER)["010-the-55-flood.md"]["data"].decode()
    assert md == "# The '55 flood\n\n*Merged into \"The big flood\".*\n\n<!-- ibid:story=10 held -->\n"
    assert publishing.typeset.is_held(md)
    assert queued(ctx.conn) == [("book", {"family_id": 1})]
    assert len(ctx.ollama.calls) == 1
    row = ctx.conn.execute("SELECT sha1 FROM box_files WHERE path='chapters/010-the-55-flood.md'").fetchone()
    assert row["sha1"] == FakeBox._sha1(md.encode())


async def test_merged_into_private_story_does_not_name_it(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.ollama.queue(JUNE_FLOOD)
    await publishing.chapter(ctx, 10)
    merge_10_into(ctx, status="private")
    await publishing.chapter(ctx, 10)
    md = files_in(ctx.box, CHAPTERS_FOLDER)["010-the-55-flood.md"]["data"].decode()
    assert "big flood" not in md and "*Merged into another chapter.*" in md


async def test_merged_story_edited_copy_is_noted_not_retried(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.ollama.queue(JUNE_FLOOD)
    await publishing.chapter(ctx, 10)
    f = files_in(ctx.box, CHAPTERS_FOLDER)["010-the-55-flood.md"]
    f["data"], f["version"] = b"# June's version", f["version"] + 1
    merge_10_into(ctx)
    jid = jobs.enqueue(ctx.conn, "chapter", {"story_id": 10})
    await worker.step(ctx)
    assert ctx.conn.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()[0] == "done"
    assert f["data"] == b"# June's version"
    assert "010-the-55-flood.md" in (db.kv_get(ctx.conn, "chapter.blocked:10") or "")
    assert ("boxsync", {"family_id": 1}) in queued(ctx.conn)


async def test_merged_story_never_published_is_quiet(ctx: Ctx, halloran: dict[str, int]) -> None:
    merge_10_into(ctx)
    await publishing.chapter(ctx, 10)
    assert ctx.box.files == {} and db.kv_get(ctx.conn, "chapter.blocked:10") is None


async def test_book_without_chapters_does_nothing(ctx: Ctx, halloran: dict[str, int], fake_pdf: list) -> None:
    await publishing.book(ctx, 1)
    assert fake_pdf == [] and root_files(ctx.box) == {}


async def test_chapter_body_is_cached_but_fallback_is_retried(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.conn.execute("UPDATE tellings SET text=? WHERE id=5", ("um the creek uh took the bridge in 1955 " * 3,))
    await publishing.chapter(ctx, 10)
    assert db.kv_get(ctx.conn, "chapter.body:5") is None
    ctx.ollama.queue("the creek took the bridge in 1955 " * 3)
    await publishing.chapter(ctx, 10)
    assert db.kv_get(ctx.conn, "chapter.body:5") == ("the creek took the bridge in 1955 " * 3).strip()
    await publishing.chapter(ctx, 10)
    assert len(ctx.ollama.calls) == 2


async def test_family_corrections_not_rendered_as_told_again(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.conn.execute("INSERT INTO details(story_id, telling_id, text) VALUES(10, 5, 'The Henry house floated.')")
    ctx.conn.execute(
        "INSERT INTO details(story_id, text, source) VALUES(10, 'month: July 1955 (the chapter said August 1955)', 'family')"
    )
    ctx.ollama.queue(JUNE_FLOOD)
    await publishing.chapter(ctx, 10)
    md = files_in(ctx.box, CHAPTERS_FOLDER)["010-the-55-flood.md"]["data"].decode()
    assert "### Told again\n\n- The Henry house floated." in md and "July" not in md


async def test_book_passes_the_family_label_to_the_title_page(
    ctx: Ctx, halloran: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    labels: list[str | None] = []

    def build(name: str, chapters: list[str], clippings: object = None, label: str | None = None) -> bytes:
        labels.append(label)
        return b"%PDF"

    monkeypatch.setattr(publishing.typeset, "build", build)
    folder = await ctx.box.ensure_folder(FakeBox.ROOT, CHAPTERS_FOLDER)
    await ctx.box.upload(folder, "Recipes.md", b"# Recipes\n\nsecond")
    ctx.conn.execute("UPDATE families SET label='Fictional demo family' WHERE id=1")
    await publishing.book(ctx, 1)
    assert labels == ["Fictional demo family"]


async def test_book_keeps_family_files_with_a_numeric_name(ctx: Ctx, halloran: dict[str, int], fake_pdf: list) -> None:
    ctx.conn.execute("INSERT INTO families(id, slug, name) VALUES(9, 'other', 'Other')")
    ctx.conn.execute("INSERT INTO stories(id, family_id, title, status) VALUES(90, 9, 'Not ours', 'active')")
    ctx.conn.execute("INSERT INTO stories(id, family_id, title, status) VALUES(20, 1, 'Held', 'private')")
    folder = await ctx.box.ensure_folder(FakeBox.ROOT, CHAPTERS_FOLDER)
    files = {
        "1955-flood.md": "# 1955\n\nThe year the creek rose.",
        "090-a-note.md": "# Our note\n\nWritten by June.",
        "99999999999999999999999-huge.md": "# Huge\n\nA long number.",
        "020-held.md": "# Held\n\nno trailer, private story",
        "100-bad-trailer.md": "# Bad\n\n<!-- ibid:story=99999999999999999999999 sha=x -->\n",
    }
    for name, text in files.items():
        await ctx.box.upload(folder, name, text.encode())
    await publishing.book(ctx, 1)
    assert fake_pdf == [[files["090-a-note.md"], files["1955-flood.md"], files["99999999999999999999999-huge.md"]]]
