"""Guests land in the dedicated public 'guestbook' family, never in another public family."""

import sqlite3
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from ibid import boxsync, calltoken, db, familyfile, server, worker
from ibid.context import Ctx
from ibid.gateway import current_family
from ibid.pipeline import ingest, publishing
from ibid.pipeline import book as typeset
from ibid.pipeline.rows import load_family
from ibid.providers.elevenlabs import Conversation, Turn
from ibid.providers.pinecone import Hit
from ibid.routes.families import subject_family
from ibid.voice import brain, calls, context, steer
from tests.fakes import TEST_SECRETS, FakeOllama, content_chunk

BARN = (
    "My father built the barn on Mill Road in the spring of 1951 and every Saturday night that "
    "summer the whole valley came out to dance there until the lamps ran dry."
)
ADMIN = {"Authorization": f"Bearer {TEST_SECRETS.admin}"}


def public_hallorans(conn: sqlite3.Connection) -> None:
    """The Hallorans are public (id 1, created first), as the fictional demo family is."""
    conn.execute("UPDATE families SET public=1 WHERE id=1")


def add_guestbook(conn: sqlite3.Connection, folder: str | None = "0") -> None:
    conn.execute(
        "INSERT INTO families(id, slug, name, box_folder_id, pinecone_ns, public, label) "
        "VALUES(2, 'guestbook', 'Guestbook', ?, 'guestbook', 1, 'Stories from callers to the public demo line')",
        (folder,),
    )


def guest_token(ctx: Ctx) -> str:
    return calltoken.issue_guest(calltoken.derive_key(ctx.secrets.init), int(ctx.clock().timestamp()))


def units(title: str) -> list[dict[str, Any]]:
    return [{"title": title, "text": "...", "start_s": 4, "end_s": 6}]


def guest_conversation(conv_id: str, token: str) -> Conversation:
    turns = [Turn("agent", "Tell me about a Thanksgiving.", 0.0), Turn("user", BARN, 5.0)]
    return Conversation(conv_id, turns, {"ibid_call": token}, None, "done")


@pytest.fixture
async def client(ctx: Ctx, halloran: dict[str, int]) -> AsyncIterator[httpx.AsyncClient]:
    app = server.create_app(ctx)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ibid.test") as c:
            yield c
    finally:
        if ctx.writer is not None:
            ctx.writer.close()


async def test_session_needs_the_guestbook_not_any_public_family(ctx: Ctx, client: httpx.AsyncClient) -> None:
    public_hallorans(ctx.conn)
    db.kv_set(ctx.conn, calls.AGENT_KEY, "agent_1")
    resp = await client.get("/api/call/session")
    assert resp.status_code == 404 and "guestbook" in resp.json()["error"]
    add_guestbook(ctx.conn)
    assert (await client.get("/api/call/session")).status_code == 200


def test_el_init_guest_token_resolves_to_the_guestbook(ctx: Ctx, halloran: dict[str, int]) -> None:
    public_hallorans(ctx.conn)
    add_guestbook(ctx.conn)
    answer = calls.init_response(ctx, calls.InitRequest(caller_id="+19995550000"))
    token = answer["dynamic_variables"]["ibid_call"]
    caller = context.resolve(ctx, token)
    assert caller.mode == "guest" and caller.ref is not None
    assert caller.family is not None and caller.family.slug == "guestbook"
    assert context.resolve(ctx, None).family is not None and context.resolve(ctx, None).family.slug == "guestbook"


def test_brain_guest_without_a_guestbook_has_no_family(ctx: Ctx, halloran: dict[str, int]) -> None:
    public_hallorans(ctx.conn)
    assert context.resolve(ctx, guest_token(ctx)).family is None
    assert context.resolve(ctx, None).family is None


async def test_brain_guest_turn_attributed_to_the_guestbook(ctx: Ctx, halloran: dict[str, int]) -> None:
    public_hallorans(ctx.conn)
    add_guestbook(ctx.conn)
    server.prepare(ctx)
    ctx.conn.execute("PRAGMA busy_timeout=200")
    observed: list[int | None] = []

    class Spy(FakeOllama):
        async def stream_chat(self, messages, model, tools=None):  # type: ignore[no-untyped-def]
            observed.append(current_family.get())
            async for c in super().stream_chat(messages, model, tools):
                yield c

    try:
        spy = Spy()
        spy.queue(content_chunk("Hi"))
        ctx.ollama = spy  # type: ignore[assignment]
        req = brain.ChatRequest(
            messages=[{"role": "system", "content": f"p [[ibid_call={guest_token(ctx)}]]"}, {"role": "user", "content": "hi"}]
        )
        _ = [c async for c in brain.reply(ctx, req)]
        await brain.drain(ctx)
        assert observed == [2]
    finally:
        if ctx.writer is not None:
            ctx.writer.close()


def test_live_view_only_for_guestbook_guests(ctx: Ctx, halloran: dict[str, int]) -> None:
    public_hallorans(ctx.conn)
    add_guestbook(ctx.conn)
    hallorans = load_family(ctx.conn, 1)
    guestbook = load_family(ctx.conn, 2)
    assert context.is_public_guest(context.Caller("guest", "ref", guestbook))
    assert not context.is_public_guest(context.Caller("guest", "ref", hallorans))
    assert brain.is_public_guest is context.is_public_guest
    assert steer.is_public_guest is context.is_public_guest


async def test_ingest_guest_lands_in_the_guestbook(ctx: Ctx, halloran: dict[str, int]) -> None:
    public_hallorans(ctx.conn)
    add_guestbook(ctx.conn)
    ctx.elevenlabs.add(guest_conversation("conv_g", guest_token(ctx)))
    ctx.jev.answers["privacy"] = 0.1
    ctx.ollama.queue(units("The barn dance"), [])
    call_id = await ingest.ingest_conversation(ctx, "conv_g")
    guest = ctx.conn.execute(
        "SELECT n.* FROM calls c JOIN narrators n ON n.id=c.narrator_id WHERE c.id=?", (call_id,)
    ).fetchone()
    assert (guest["name"], guest["relation"], guest["family_id"]) == ("Guest", "guest", 2)
    story = ctx.conn.execute("SELECT family_id FROM stories WHERE created_call_id=?", (call_id,)).fetchone()
    assert story["family_id"] == 2
    assert worker.job_family(ctx.conn, {"conv_id": "conv_g"}) == 2


async def test_ingest_guest_without_a_guestbook_never_falls_back(ctx: Ctx, halloran: dict[str, int]) -> None:
    public_hallorans(ctx.conn)
    ctx.elevenlabs.add(guest_conversation("conv_g", guest_token(ctx)))
    with pytest.raises(LookupError, match="no guestbook family"):
        await ingest.ingest_conversation(ctx, "conv_g")
    assert ctx.conn.execute("SELECT COUNT(*) FROM narrators WHERE relation='guest'").fetchone()[0] == 0
    assert ctx.conn.execute("SELECT COUNT(*) FROM stories WHERE family_id=1").fetchone()[0] == 1


def test_unfiled_calls_are_attributed_to_nobody(ctx: Ctx, halloran: dict[str, int]) -> None:
    public_hallorans(ctx.conn)
    ctx.conn.execute(
        "INSERT INTO calls(id, narrator_id, el_conversation_id, direction, status) "
        "VALUES(7, NULL, 'conv_null', 'browser', 'ingested')"
    )
    ctx.conn.execute(
        "INSERT INTO decisions(id, kind, subject_type, subject_id, p) VALUES(50, 'privacy', 'call', 7, 0.1)"
    )
    assert worker.job_family(ctx.conn, {"conv_id": "conv_null"}) is None
    row = ctx.conn.execute(f"SELECT {subject_family('d')} AS f FROM decisions d WHERE d.id=50").fetchone()
    assert row["f"] is None


async def test_guestbook_retellings_are_always_new(ctx: Ctx, halloran: dict[str, int]) -> None:
    add_guestbook(ctx.conn)
    ctx.conn.execute("INSERT INTO narrators(id, family_id, name, relation) VALUES(30, 2, 'Guest', 'guest')")
    ctx.conn.execute(
        "INSERT INTO calls(id, narrator_id, el_conversation_id, direction, status) VALUES(30, 30, 'c30', 'browser', 'ingested')"
    )
    ctx.conn.execute("INSERT INTO stories(id, family_id, title, status) VALUES(40, 2, 'The barn dance', 'active')")
    ctx.conn.execute("INSERT INTO tellings(id, story_id, call_id, narrator_id, text) VALUES(40, 40, 30, 30, ?)", (BARN,))
    ctx.pinecone.by_ns = {"guestbook": [Hit("telling-40", 0.99, {"story_id": 40})]}
    ctx.elevenlabs.add(guest_conversation("conv_g2", guest_token(ctx)))
    ctx.jev.answers["privacy"] = 0.1
    ctx.ollama.queue(units("The barn dance"), [])
    call_id = await ingest.ingest_conversation(ctx, "conv_g2")
    story = ctx.conn.execute("SELECT id FROM stories WHERE created_call_id=?", (call_id,)).fetchone()
    assert story is not None and story["id"] != 40
    assert ctx.conn.execute("SELECT COUNT(*) FROM tellings WHERE story_id=40").fetchone()[0] == 1
    assert ctx.conn.execute("SELECT COUNT(*) FROM disagreements").fetchone()[0] == 0
    assert ctx.conn.execute("SELECT COUNT(*) FROM decisions WHERE kind LIKE 'retell%'").fetchone()[0] == 0
    assert ctx.pinecone.searches == []


async def test_anonymous_family_view_hides_guest_and_household_narrators(
    ctx: Ctx, client: httpx.AsyncClient
) -> None:
    add_guestbook(ctx.conn)
    ctx.conn.execute(
        "INSERT INTO narrators(id, family_id, name, relation) VALUES"
        "(30, 2, 'Guest', 'guest'), (31, 2, 'Guestbook household', 'household'), (32, 2, 'Host', 'host')"
    )
    anon = (await client.get("/api/families/guestbook")).json()["narrators"]
    assert [n["name"] for n in anon] == ["Host"]
    admin = (await client.get("/api/families/guestbook", headers=ADMIN)).json()["narrators"]
    assert [n["id"] for n in admin] == [30, 31, 32]


def test_guestbook_book_and_family_file_have_their_own_title(ctx: Ctx, halloran: dict[str, int]) -> None:
    add_guestbook(ctx.conn)
    guestbook = load_family(ctx.conn, 2)
    assert publishing.book_title(guestbook) == publishing.GUESTBOOK_TITLE
    assert publishing.book_title(load_family(ctx.conn, 1)) is None
    template = boxsync.family_file_template(guestbook)
    assert "Guestbook family" not in template and "The Guestbook" not in template
    assert familyfile.parse_family(template).narrators == []
    assert boxsync.family_file_template(load_family(ctx.conn, 1)) == familyfile.family_template("Halloran")


def test_book_title_override_reaches_the_pdf_source(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def fake_compile(path: str) -> bytes:
        from pathlib import Path

        seen.append(Path(path).read_text(encoding="utf-8"))
        return b"%PDF"

    monkeypatch.setattr(typeset.typst, "compile", fake_compile)
    typeset.build("Guestbook", ["# A\n\nwords\n"], label="L", title="The Ibid guestbook")
    assert 'title: "The Ibid guestbook"' in seen[0]
    typeset.build("Halloran", ["# A\n\nwords\n"])
    assert "title: none" in seen[1]


async def test_boxsync_reads_no_narrators_from_the_guestbook_family_file(ctx: Ctx, halloran: dict[str, int]) -> None:
    add_guestbook(ctx.conn)
    guestbook = load_family(ctx.conn, 2)
    folder = await boxsync.ensure_family_folder(ctx, guestbook)
    item = folder.files[familyfile.FAMILY_FILE]
    text = "# Guestbook\n\n- Mallory (aunt) +1 570 555 0101 — calls Sunday 16:00 America/New_York\n"
    await ctx.box.upload_version(item.id, text.encode("utf-8"))
    report = await boxsync.sync(ctx, guestbook)
    assert report.narrators_upserted == 0 and report.unparsed_lines == []
    assert ctx.conn.execute("SELECT COUNT(*) FROM narrators WHERE family_id=2").fetchone()[0] == 0


async def test_guestbook_family_file_has_no_home(ctx: Ctx, halloran: dict[str, int]) -> None:
    add_guestbook(ctx.conn)
    ctx.conn.execute("UPDATE families SET home_place='Scranton, Pennsylvania' WHERE id=2")
    guestbook = load_family(ctx.conn, 2)
    assert boxsync.family_file_template(guestbook) == familyfile.GUESTBOOK_TEMPLATE
    ctx.conn.execute("UPDATE families SET home_place=NULL WHERE id=2")
    ctx.conn.execute("INSERT INTO stories(id, family_id, title) VALUES(20, 2, 'A guest Thanksgiving')")
    ctx.conn.execute(
        "INSERT INTO claims(id, story_id, text, kind, when_text, route, route_p, status) "
        "VALUES(1, 20, 'It snowed', 'weather', 'Thanksgiving 1971', 'weather', 0.9, 'done')"
    )
    folder = await boxsync.ensure_family_folder(ctx, guestbook)
    item = folder.files[familyfile.FAMILY_FILE]
    await ctx.box.upload_version(item.id, b"# Guestbook\n\nHome: Stroudsburg, Pennsylvania\n")
    report = await boxsync.sync(ctx, load_family(ctx.conn, 2))
    assert load_family(ctx.conn, 2).home_place is None
    assert report.research_queued == 0 and report.unparsed_lines == []
    assert ctx.conn.execute("SELECT status FROM claims WHERE id=1").fetchone()[0] == "done"
    assert ctx.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_book_with_title_compiles() -> None:
    pdf = typeset.build("Guestbook", ["# A\n\nwords\n"], label="Stories from callers", title=publishing.GUESTBOOK_TITLE)
    assert pdf.startswith(b"%PDF")


def stale_guestbook_narrator(conn: sqlite3.Connection) -> None:
    """A narrator row left in the guestbook from before its family.md stopped being read: verified number,
    weekly call slot."""
    conn.execute(
        "INSERT INTO narrators(id, family_id, name, relation, phone_e164, phone_verified_at, tz, call_day, call_hour) "
        "VALUES(40, 2, 'Mallory', 'aunt', '+15705550199', '2026-11-01T16:00:00Z', 'America/New_York', 6, 11)"
    )


async def test_guestbook_narrator_phone_never_matches(ctx: Ctx, halloran: dict[str, int]) -> None:
    from ibid.pipeline.rows import match_phone

    add_guestbook(ctx.conn)
    stale_guestbook_narrator(ctx.conn)
    assert match_phone(ctx.conn, "+1 570 555 0199").kind == "none"
    answer = calls.init_response(ctx, calls.InitRequest(caller_id="+15705550199"))
    assert answer["dynamic_variables"]["narrator_name"] == calls.GUEST_NAME
    turns = [Turn("agent", "Hello?", 0.0), Turn("user", BARN, 5.0)]
    ctx.elevenlabs.add(Conversation("conv_ph", turns, {}, "+15705550199", "done", direction="inbound"))
    ctx.jev.answers["privacy"] = 0.1
    ctx.ollama.queue(units("The barn dance"), [])
    call_id = await ingest.ingest_conversation(ctx, "conv_ph")
    row = ctx.conn.execute(
        "SELECT n.id, n.relation FROM calls c JOIN narrators n ON n.id=c.narrator_id WHERE c.id=?", (call_id,)
    ).fetchone()
    assert row["id"] != 40 and row["relation"] == "guest"


async def test_guestbook_narrators_never_scheduled(ctx: Ctx, halloran: dict[str, int], clock: Any) -> None:
    from datetime import UTC, datetime

    from ibid import schedule

    add_guestbook(ctx.conn)
    stale_guestbook_narrator(ctx.conn)
    sunday_11_new_york = datetime(2026, 11, 29, 16, 0, tzinfo=UTC)
    clock.now = sunday_11_new_york
    assert schedule.due(ctx.conn, sunday_11_new_york) == []
    db.kv_set(ctx.conn, calls.AGENT_KEY, "agent_1")
    db.kv_set(ctx.conn, calls.PHONE_NUMBER_KEY, "pn_1")
    assert await calls.place_outbound(ctx, 40, int(sunday_11_new_york.timestamp())) is None
    assert ctx.elevenlabs.outbound == []


def test_family_commands_clear_guestbook_phones(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from ibid import cli
    from ibid.config import get_settings

    data = tmp_path / "data"
    monkeypatch.setenv("IBID_DATA", str(data))
    get_settings.cache_clear()
    try:
        assert cli.main(["init"]) == 0
        conn = db.connect(data / "ibid.db")
        try:
            conn.execute(
                "INSERT INTO narrators(id, family_id, name, relation, phone_e164, phone_verified_at, tz, call_day, "
                "call_hour) VALUES(40, 1, 'Mallory', 'aunt', '+15705550199', '2026-11-01', 'America/New_York', 6, 11)"
            )
        finally:
            conn.close()
        for args in (["init"], ["family", "add", "guestbook", "Guestbook", "--public"], ["init"]):
            assert cli.main(args) == 0
            conn = db.connect(data / "ibid.db")
            try:
                row = conn.execute("SELECT * FROM narrators WHERE id=40").fetchone()
            finally:
                conn.close()
            fields = ("phone_e164", "phone_verified_at", "tz", "call_day", "call_hour")
            assert [row[f] for f in fields] == [None] * 5 and row["name"] == "Mallory"
    finally:
        get_settings.cache_clear()
