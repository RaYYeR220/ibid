"""Notes from Ibid reach the family (review.md) and the operator (admin API); a parked call can be filed."""

import json
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from ibid import boxsync, db, familyfile, jobs, server, worker
from ibid.context import Ctx
from ibid.models import Family
from ibid.pipeline import ingest
from ibid.pipeline.rows import denied_key, load_family, paused_key
from ibid.providers.elevenlabs import Conversation, Turn
from tests.fakes import TEST_SECRETS, FakeBox, call_token

ADMIN = {"Authorization": f"Bearer {TEST_SECRETS.admin}"}
WALT = "+15705550101"
BARN = (
    "My father built the barn on Mill Road in the spring of 1951 and every Saturday night that "
    "summer the whole valley came out to dance there until the lamps ran dry."
)


def family(ctx: Ctx, family_id: int = 1) -> Family:
    return load_family(ctx.conn, family_id)


def root_file(box: FakeBox, name: str, folder: str = FakeBox.ROOT) -> dict[str, Any]:
    return next(f for f in box.files.values() if f["folder"] == folder and f["name"] == name)


def text_of(f: dict[str, Any]) -> str:
    return f["data"].decode("utf-8")


def edit(f: dict[str, Any], text: str) -> None:
    f["data"] = text.encode("utf-8")
    f["version"] += 1


def notes_section(md: str) -> list[str]:
    _, _, tail = md.partition(familyfile.NOTES_HEADING)
    return [line[2:] for line in tail.splitlines() if line.startswith("- ")]


def other_family(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO families(id, slug, name, box_folder_id, pinecone_ns) VALUES(3, 'smiths', 'Smith', '500', 'smiths')"
    )
    conn.execute("INSERT INTO narrators(id, family_id, name, phone_e164) VALUES(30, 3, 'Ann', '+15705550300')")
    conn.execute("INSERT INTO stories(id, family_id, title) VALUES(31, 3, 'Ann story')")


def park(conn: sqlite3.Connection, conv_id: str, reason: str, family_id: int | None, started: str) -> None:
    conn.execute(
        "INSERT INTO calls(narrator_id, el_conversation_id, direction, status, started_at) VALUES(NULL, ?, 'inbound', 'parked', ?)",
        (conv_id, started),
    )
    db.kv_set(conn, ingest.parked_key(conv_id), reason)
    db.kv_set(conn, ingest.parked_for_key(conv_id), json.dumps({"family_id": family_id, "narrator_id": None}))


async def test_review_md_carries_family_scoped_notes(ctx: Ctx, halloran: dict[str, int]) -> None:
    other_family(ctx.conn)
    await boxsync.sync(ctx, family(ctx))
    fam = root_file(ctx.box, "family.md")
    edit(
        fam,
        text_of(fam)
        + "- Mallory (aunt) +1 570 555 0300\n"
        + "- [x] yes *bold* <b>\n"
        + "- Bob --> <x>\n",
    )
    db.kv_set(ctx.conn, denied_key(2), json.dumps({"phone": WALT, "at": "2026-11-20T16:00:00Z"}))
    db.kv_set(ctx.conn, paused_key(1), json.dumps({"phone": WALT, "count": 3}))
    park(ctx.conn, "conv_mine", ingest.UNVERIFIED_NOTE, 1, "2026-11-21T15:00:00Z")
    park(ctx.conn, "conv_theirs", ingest.UNVERIFIED_NOTE, 3, "2026-11-22T15:00:00Z")
    park(ctx.conn, "conv_nobody", "the caller's number belongs to narrators in 2 families", None, "2026-11-23T15:00:00Z")
    db.kv_set(ctx.conn, "chapter.blocked:10", "a person has edited or created chapters/010-the-55-flood.md; Ibid will not overwrite it")
    db.kv_set(ctx.conn, "chapter.blocked:31", "a person has edited or created chapters/031-ann-story.md")
    db.kv_set(ctx.conn, "book.blocked:1", "a person has edited or created Book-2026-11-26.pdf; Ibid will not overwrite it")
    db.kv_set(ctx.conn, "book.blocked:3", "smith book")

    await boxsync.sync(ctx, family(ctx))
    md = text_of(root_file(ctx.box, "review.md"))
    await boxsync.sync(ctx, family(ctx))
    assert text_of(root_file(ctx.box, "review.md")) == md

    notes = notes_section(md)
    joined = "\n".join(notes)
    assert len(notes) == len(set(notes))
    assert any("Mallory" in n and "another family" in n for n in notes)
    tail = md.partition(familyfile.NOTES_HEADING)[2]
    assert "<!--" not in tail and "-->" not in tail and "<b>" not in tail and "<x>" not in tail
    assert "\\[x\\] yes" in joined and "\\*bold\\*" in joined and "Bob" in joined
    assert any("June" in n and "wrong number" in n for n in notes)
    assert any("Walt" in n and "stopped calling" in n for n in notes)
    assert any("2026-11-21" in n and "set aside" in n for n in notes)
    assert "2026-11-22" not in joined and "2026-11-23" not in joined
    assert any("010-the-55-flood.md" in n for n in notes) and "031-ann-story" not in joined
    assert any("Book-2026-11-26.pdf" in n for n in notes) and "smith book" not in joined
    assert WALT not in joined
    answers = familyfile.parse_review(md)
    assert all(a is None for a in answers.values())
    assert all("Mallory" not in p and "Bob" not in p for p in familyfile.review_prompts(md).values())


def test_a_note_can_never_be_read_as_an_answer() -> None:
    md = familyfile.render_review([(5, 'Keep "X" out of the family book? (p=0.70)')], ["- [x] no", "[x] yes"])
    assert familyfile.parse_review(md) == {5: None}
    assert familyfile.review_prompts(md) == {5: 'Keep "X" out of the family book? (p=0.70)'}
    ticked = md.replace("(p=0.70)\n- [ ] yes\n- [ ] no", "(p=0.70)\n- [ ] yes\n- [x] no")
    assert familyfile.parse_review(ticked) == {5: "no"}


def test_no_notes_section_without_notes() -> None:
    assert familyfile.NOTES_HEADING not in familyfile.render_review([(1, "q")])
    assert familyfile.render_review([(1, "q")]) == familyfile.render_review([(1, "q")], [])


# operator API


class Client(httpx.AsyncClient):
    ctx: Ctx


@pytest.fixture
async def client(ctx: Ctx, halloran: dict[str, int]) -> AsyncIterator[Client]:
    app = server.create_app(ctx)
    try:
        async with Client(transport=httpx.ASGITransport(app=app), base_url="http://ibid.test") as c:
            c.ctx = ctx
            yield c
    finally:
        if ctx.writer is not None:
            ctx.writer.close()


async def test_admin_notes_lists_parked_blocked_and_uncertain(client: Client) -> None:
    ctx = client.ctx
    park(ctx.conn, "conv_p", ingest.UNVERIFIED_NOTE, 1, "2026-11-21T15:00:00Z")
    db.kv_set(ctx.conn, "chapter.blocked:10", "edited")
    db.kv_set(ctx.conn, "book.blocked:1", "book edited")
    db.kv_set(ctx.conn, "outbound.uncertain:1", json.dumps({"at": "2026-11-22T16:00:00Z", "error": "ReadTimeout"}))
    assert (await client.get("/api/admin/notes")).status_code == 404
    body = (await client.get("/api/admin/notes", headers=ADMIN)).json()
    [parked] = body["parked_calls"]
    assert (parked["conv_id"], parked["family"], parked["reason"]) == ("conv_p", "halloran", ingest.UNVERIFIED_NOTE)
    assert parked["started_at"] == "2026-11-21T15:00:00Z"
    assert body["blocked_chapters"] == [{"story_id": 10, "family": "halloran", "title": "The '55 flood", "reason": "edited"}]
    assert body["blocked_books"] == [{"family": "halloran", "reason": "book edited"}]
    [uncertain] = body["uncertain_outbound"]
    assert (uncertain["narrator_id"], uncertain["family"], uncertain["at"]) == (1, "halloran", "2026-11-22T16:00:00Z")
    assert any("set aside" in n for n in body["family_notes"]["halloran"])


def wrong_number_call(ctx: Ctx) -> None:
    ctx.conn.execute("UPDATE narrators SET tz='America/New_York', call_day=6, call_hour=11 WHERE id=1")
    turns = [
        Turn("agent", "Hi, is this Walt? This is Ibid, calling for the Halloran family.", 0.0),
        Turn("user", "No, wrong number, there is no Walt here.", 3.0),
        Turn("agent", "Sorry. Do you remember the barn?", 6.0),
        Turn("user", BARN, 9.0),
    ]
    variables = {"ibid_call": call_token(ctx, 1), "verify_name": "1"}
    started = int(ctx.clock().timestamp()) - 600
    ctx.elevenlabs.add(Conversation("conv_w", turns, variables, WALT, "done", started, direction="outbound"))
    ctx.jev.answers.update({ingest.IDENTITY_QUESTION: 0.05, ingest.WRONG_NUMBER_QUESTION: 0.95, "privacy": 0.1})


async def test_unpark_files_the_call_under_the_chosen_narrator(client: Client) -> None:
    ctx = client.ctx
    wrong_number_call(ctx)
    call_id = await ingest.ingest_conversation(ctx, "conv_w")
    assert ctx.conn.execute("SELECT status FROM calls WHERE id=?", (call_id,)).fetchone()[0] == "parked"
    identity_checks = len(ctx.jev.calls)
    url = "/api/admin/calls/conv_w/unpark"

    assert (await client.post(url, json={"narrator_id": 2})).status_code == 404
    assert (await client.post(url, headers=ADMIN, json={"narrator_id": 99})).status_code == 400
    assert (await client.post(url, headers=ADMIN, json={})).status_code == 400
    assert (await client.post("/api/admin/calls/conv_none/unpark", headers=ADMIN, json={"narrator_id": 2})).status_code == 404
    resp = await client.post(url, headers=ADMIN, json={"narrator_id": 2})
    assert resp.status_code == 202
    assert (await client.post(url, headers=ADMIN, json={"narrator_id": 2})).status_code == 409

    row = ctx.conn.execute("SELECT narrator_id, status FROM calls WHERE id=?", (call_id,)).fetchone()
    assert tuple(row) == (2, "unparked")
    assert db.kv_get(ctx.conn, ingest.parked_key("conv_w")) is None
    [job] = jobs.due(ctx.conn, datetime.now(UTC))
    assert (job.kind, job.payload) == (jobs.INGEST, {"conv_id": "conv_w", "narrator_id": 2})
    assert worker.job_family(ctx.conn, job.payload) == 1

    ctx.ollama.queue([{"title": "The barn dance", "text": "...", "start_s": 8.0, "end_s": 10.0}], [])
    assert await worker.step(ctx)
    row = ctx.conn.execute("SELECT narrator_id, status FROM calls WHERE id=?", (call_id,)).fetchone()
    assert tuple(row) == (2, "ingested")
    assert len(ctx.jev.calls) == identity_checks + 1
    assert ctx.jev.calls[-1]["questions"].keys() == {"privacy"}
    story = ctx.conn.execute("SELECT family_id FROM stories WHERE created_call_id=?", (call_id,)).fetchone()
    assert story["family_id"] == 1
