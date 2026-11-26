import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from ibid import boxsync, calltoken, db, jobs, schedule, worker
from ibid.context import Ctx
from ibid.pipeline import ingest
from ibid.pipeline.rows import load_family, load_narrator
from ibid.providers.elevenlabs import Conversation, Turn
from ibid.voice import agentcfg, calls
from ibid.voice import context as voice_context
from tests.fakes import FakeClock, call_token

WALT = "+15705550101"
BARN = (
    "My father built the barn on Mill Road in the spring of 1951 and every Saturday night that "
    "summer the whole valley came out to dance there until the lamps ran dry."
)
SUNDAY_16Z = datetime(2026, 11, 29, 16, 0, tzinfo=UTC)


@pytest.fixture
def wired(ctx: Ctx, halloran: dict[str, int], clock: FakeClock) -> Ctx:
    """Walt is on the Sunday 11:00 New York schedule and the agent and number are set up."""
    clock.now = SUNDAY_16Z
    ctx.conn.execute("UPDATE narrators SET tz='America/New_York', call_day=6, call_hour=11 WHERE id=1")
    db.kv_set(ctx.conn, calls.AGENT_KEY, "agent_1")
    db.kv_set(ctx.conn, calls.PHONE_NUMBER_KEY, "pn_1")
    return ctx


def verify(ctx: Ctx, narrator_id: int = 1) -> None:
    ctx.conn.execute("UPDATE narrators SET phone_verified_at='2026-11-01T16:00:00Z' WHERE id=?", (narrator_id,))


def add_public_family(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO families(id, slug, name, box_folder_id, pinecone_ns, public) "
        "VALUES(2, 'guestbook', 'Guestbook', NULL, 'guestbook', 1)"
    )


def placed(ctx: Ctx, narrator_id: int) -> dict[str, Any]:
    return json.loads(db.kv_get(ctx.conn, schedule.placed_key(narrator_id)) or "{}")


async def test_outbound_call_issues_token_and_vars(wired: Ctx, clock: FakeClock) -> None:
    ctx = wired
    verify(ctx)
    conv_id = await calls.place_outbound(ctx, 1, int(SUNDAY_16Z.timestamp()))

    assert conv_id == "conv_out_1"
    [call] = ctx.elevenlabs.outbound
    assert (call["agent_id"], call["phone_number_id"], call["to"]) == ("agent_1", "pn_1", WALT)
    sent = call["vars"]
    assert set(sent) == set(agentcfg.PLACEHOLDERS)
    key = calltoken.derive_key(ctx.secrets.init)
    now = int(clock.now.timestamp())
    assert calltoken.verify(key, sent["ibid_call"], now) == 1
    assert calltoken.verify(ctx.secrets.init, sent["ibid_call"], now) is None
    assert calltoken.read(key, sent["ibid_call"]).expires <= now + calls.CALL_TOKEN_TTL_S
    assert (sent["narrator_name"], sent["family_name"], sent["verify_name"]) == ("Walt", "Halloran", "0")
    assert sent["opening"].startswith("Hi Walt, it's Ibid")
    assert ctx.secrets.init not in json.dumps(sent) and ctx.secrets.llm not in json.dumps(sent)
    assert placed(ctx, 1) == {"at": SUNDAY_16Z.isoformat(), "conv_id": "conv_out_1"}
    assert schedule.due(ctx.conn, SUNDAY_16Z) == []


async def test_outbound_verify_name_flag_for_unverified_phone(wired: Ctx) -> None:
    await calls.place_outbound(wired, 1, int(SUNDAY_16Z.timestamp()))
    sent = wired.elevenlabs.outbound[0]["vars"]
    assert (sent["narrator_name"], sent["verify_name"]) == ("Walt", "1")
    assert sent["opening"] == "Hi, is this Walt? This is Ibid, calling for the Halloran family."


async def test_outbound_job_runs_in_worker_and_never_calls_twice(wired: Ctx) -> None:
    ctx = wired
    payload = {"narrator_id": 1, "due_unix": int(SUNDAY_16Z.timestamp())}
    jobs.enqueue(ctx.conn, jobs.OUTBOUND, payload, dedupe_key="outbound:1:2026-11-29")
    assert await worker.step(ctx)
    jobs.enqueue(ctx.conn, jobs.OUTBOUND, payload, dedupe_key="outbound:1:2026-11-29")
    assert await worker.step(ctx)

    assert len(ctx.elevenlabs.outbound) == 1
    statuses = [r[0] for r in ctx.conn.execute("SELECT status FROM jobs ORDER BY id")]
    assert statuses == ["done", "done"]


async def test_outbound_skips_stale_or_unreachable_and_fails_without_agent(wired: Ctx, clock: FakeClock) -> None:
    ctx = wired
    late = int((SUNDAY_16Z - timedelta(seconds=calls.MAX_LATE_S + 60)).timestamp())
    assert await calls.place_outbound(ctx, 1, late) is None
    ctx.conn.execute("UPDATE narrators SET phone_e164=NULL WHERE id=2")
    assert await calls.place_outbound(ctx, 2, int(SUNDAY_16Z.timestamp())) is None
    assert ctx.elevenlabs.outbound == []

    db.kv_delete(ctx.conn, calls.PHONE_NUMBER_KEY)
    with pytest.raises(calls.NotConfigured):
        await calls.place_outbound(ctx, 1, int(SUNDAY_16Z.timestamp()))
    assert db.kv_get(ctx.conn, schedule.placed_key(1)) is None


def outbound_conv(ctx: Ctx, conv_id: str, answer: str, verify_name: str = "1") -> Conversation:
    token = call_token(ctx, 1)
    turns = [
        Turn("agent", "Hi, is this Walt? This is Ibid, calling for the Halloran family.", 0.0),
        Turn("user", answer, 3.0),
        Turn("agent", "Lovely. What do you remember about the barn?", 6.0),
        Turn("user", BARN, 9.0),
    ]
    variables = {"ibid_call": token, "narrator_name": "Walt", "family_name": "Halloran", "verify_name": verify_name}
    conv = Conversation(
        conv_id, turns, variables, WALT, "done", int(ctx.clock().timestamp()) - 600, direction="outbound"
    )
    ctx.elevenlabs.add(conv)
    return conv


def units() -> list[dict[str, Any]]:
    return [{"title": "The barn dance", "text": "...", "start_s": 8.0, "end_s": 10.0}]


def phone_row(ctx: Ctx, narrator_id: int = 1) -> sqlite3.Row:
    return ctx.conn.execute("SELECT phone_e164, phone_verified_at FROM narrators WHERE id=?", (narrator_id,)).fetchone()


async def test_confirm_identity_verifies_phone(wired: Ctx) -> None:
    ctx = wired
    outbound_conv(ctx, "conv_yes", "Yes, this is Walt speaking.")
    ctx.jev.answers.update({ingest.IDENTITY_QUESTION: 0.95, "privacy": 0.1})
    ctx.ollama.queue(units(), [])

    call_id = await ingest.ingest_conversation(ctx, "conv_yes")

    call = ctx.conn.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
    assert (call["narrator_id"], call["status"], call["direction"]) == (1, "ingested", "outbound")
    assert call["started_at"] == (SUNDAY_16Z - timedelta(seconds=600)).strftime("%Y-%m-%dT%H:%M:%SZ")
    row = phone_row(ctx)
    assert row["phone_e164"] == WALT and row["phone_verified_at"] == "2026-11-29T16:00:00Z"
    asked = ctx.jev.calls[0]
    question = asked["questions"][ingest.IDENTITY_QUESTION]
    assert question == {"type": "noul", "instructions": ingest.IDENTITY_INSTRUCTIONS}
    assert ingest.IDENTITY_INSTRUCTIONS == (
        "Did the person who answered confirm that they are the person named in state.expected_name?"
    )
    assert asked["state"]["expected_name"] == "Walt"
    assert [t["role"] for t in asked["state"]["turns"]] == ["agent", "user", "agent", "user"]
    assert asked["subject"] == ("call", call_id)
    action = ctx.conn.execute("SELECT action FROM decisions WHERE kind=?", (ingest.IDENTITY_QUESTION,)).fetchone()
    assert action[0] == "auto"
    assert ctx.conn.execute("SELECT COUNT(*) FROM stories WHERE created_call_id=?", (call_id,)).fetchone()[0] == 1


async def test_confirm_identity_unsure_ingests_and_stays_unverified(wired: Ctx) -> None:
    ctx = wired
    outbound_conv(ctx, "conv_mm", "Who's asking?")
    ctx.jev.answers.update({ingest.IDENTITY_QUESTION: 0.5, "privacy": 0.1})
    ctx.ollama.queue(units(), [])

    call_id = await ingest.ingest_conversation(ctx, "conv_mm")

    row = ctx.conn.execute("SELECT narrator_id, status FROM calls WHERE id=?", (call_id,)).fetchone()
    assert tuple(row) == (1, "ingested")
    assert tuple(phone_row(ctx)) == (WALT, None)


async def test_confirm_identity_denial_clears_phone_and_parks(wired: Ctx) -> None:
    ctx = wired
    conv = outbound_conv(ctx, "conv_no", "No, there's no Walt here. This is Bob.")
    ref = calltoken.ref(conv.dynamic_vars["ibid_call"])
    added = ctx.conn.execute(
        "INSERT INTO questions(narrator_id, text, source) VALUES(1, 'Who built the barn?', 'family')"
    )
    question_id = int(added.lastrowid or 0)
    db.kv_set(ctx.conn, voice_context.asked_key(ref), json.dumps([question_id]))
    ctx.jev.answers[ingest.IDENTITY_QUESTION] = 0.05
    stories_before = ctx.conn.execute("SELECT COUNT(*) FROM stories").fetchone()[0]

    call_id = await ingest.ingest_conversation(ctx, "conv_no")

    call = ctx.conn.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
    assert (call["narrator_id"], call["status"]) == (None, "parked")
    assert call["transcript_path"] is None and call["audio_path"] is None
    assert not (ctx.data_dir / "calls" / "conv_no.json").exists()
    assert not (ctx.data_dir / "calls" / "conv_no.mp3").exists()
    assert tuple(phone_row(ctx)) == (None, None)
    denied = json.loads(db.kv_get(ctx.conn, ingest.denied_key(1)) or "{}")
    assert denied["phone"] == WALT and denied["at"]
    assert db.kv_get(ctx.conn, ingest.parked_key("conv_no"))
    assert ctx.conn.execute("SELECT asked_call_id FROM questions WHERE id=?", (question_id,)).fetchone()[0] is None
    assert ctx.conn.execute("SELECT COUNT(*) FROM stories").fetchone()[0] == stories_before
    assert ctx.ollama.calls == [] and ctx.pinecone.upserts == []
    request = ctx.conn.execute("SELECT request_json, action FROM decisions WHERE kind=?", (ingest.IDENTITY_QUESTION,))
    stored, action = request.fetchone()
    assert "Bob" not in stored and BARN not in stored and action == "hold"
    assert schedule.due(ctx.conn, SUNDAY_16Z + timedelta(days=7)) == []

    assert await ingest.ingest_conversation(ctx, "conv_no") == call_id
    report = await boxsync.sync(ctx, load_family(ctx.conn, 1))
    assert len(report.notes) == 1 and "Walt" in report.notes[0] and "family.md" in report.notes[0]
    assert WALT not in report.notes[0]


async def test_inbound_unverified_number_parks(ctx: Ctx, halloran: dict[str, int]) -> None:
    add_public_family(ctx.conn)
    guest = calltoken.issue_guest(calltoken.derive_key(ctx.secrets.init), int(ctx.clock().timestamp()))
    for conv_id, variables in (("conv_in", {}), ("conv_in_g", {"ibid_call": guest})):
        turns = [Turn("agent", "Hi, I'm Ibid.", 0.0), Turn("user", BARN, 3.0)]
        ctx.elevenlabs.add(Conversation(conv_id, turns, variables, "+1 570 555 0101", "done", direction="inbound"))

        call_id = await ingest.ingest_conversation(ctx, conv_id)

        call = ctx.conn.execute("SELECT narrator_id, status FROM calls WHERE id=?", (call_id,)).fetchone()
        assert tuple(call) == (None, "parked")
        assert "not verified" in (db.kv_get(ctx.conn, ingest.parked_key(conv_id)) or "")
    assert ctx.conn.execute("SELECT COUNT(*) FROM narrators WHERE relation='guest'").fetchone()[0] == 0
    assert ctx.ollama.calls == []


def test_public_conversation_strips_dynamic_vars(ctx: Ctx) -> None:
    token = call_token(ctx, 1)
    conv = Conversation(
        "conv_p",
        [Turn("agent", "Hi Walt", 0.0), Turn("user", "Hello", 2.5)],
        {"ibid_call": token, "narrator_name": "Walt"},
        WALT,
        "done",
        1790000000,
        direction="outbound",
    )
    public = calls.public_conversation(conv)
    dumped = json.dumps(public)
    assert token not in dumped and WALT not in dumped
    assert "dynamic_vars" not in public and "caller" not in public
    assert public == {
        "id": "conv_p",
        "status": "done",
        "start_unix": 1790000000,
        "transcript": [{"role": "agent", "text": "Hi Walt", "t_s": 0.0}, {"role": "user", "text": "Hello", "t_s": 2.5}],
    }


def test_kv_prune_removes_old_brain_rows(ctx: Ctx, clock: FakeClock) -> None:
    conn = ctx.conn
    now = clock.now

    def stamp(age: timedelta) -> str:
        return db.kv_stamp(now - age)

    rows = {
        "brain.steer:old": timedelta(days=2, minutes=1),
        "brain.steer:new": timedelta(days=1),
        "brain.asked:old": timedelta(days=3),
        "brain.asked:new": timedelta(hours=1),
        "outbound.placed:1": timedelta(days=31),
        "outbound.placed:2": timedelta(days=10),
        "call.parked:conv_x": timedelta(days=90),
        "phone.denied:1": timedelta(days=90),
    }
    for key, age in rows.items():
        conn.execute("INSERT INTO kv(key, value, updated_at) VALUES(?, '1', ?)", (key, stamp(age)))

    assert worker.prune_kv(conn, now) == 3

    left = {r[0] for r in conn.execute("SELECT key FROM kv")}
    assert left == {
        "brain.steer:new", "brain.asked:new", "outbound.placed:2", "call.parked:conv_x", "phone.denied:1",
    }


def test_prune_runs_once_per_hour_of_runtime(ctx: Ctx, clock: FakeClock) -> None:
    conn = ctx.conn

    def stale(key: str) -> None:
        old = db.kv_stamp(clock.now - timedelta(days=5))
        conn.execute("INSERT INTO kv(key, value, updated_at) VALUES(?, '1', ?)", (key, old))

    stale("brain.steer:a")
    first = worker.maybe_prune(ctx, None)
    assert first == clock.now and db.kv_get(conn, "brain.steer:a") is None
    stale("brain.steer:b")
    clock.advance(1800)
    assert worker.maybe_prune(ctx, first) == first and db.kv_get(conn, "brain.steer:b") is not None
    clock.advance(1801)
    assert worker.maybe_prune(ctx, first) == clock.now and db.kv_get(conn, "brain.steer:b") is None


def test_brain_holds_family_details_until_an_unverified_number_is_confirmed(ctx: Ctx, halloran: dict[str, int]) -> None:
    family = load_family(ctx.conn, 1)
    walt = load_narrator(ctx.conn, 1)
    pending = voice_context.Caller("narrator", "ref", family, walt)
    assert voice_context.identity_pending(pending)
    assert voice_context.IDENTITY_NOTE in voice_context.render(pending, [], [], None)

    verify(ctx)
    confirmed = voice_context.Caller("narrator", "ref", family, load_narrator(ctx.conn, 1))
    assert not voice_context.identity_pending(confirmed)
    assert voice_context.IDENTITY_NOTE not in voice_context.render(confirmed, [], [], None)
    household = voice_context.Caller("household", "ref", family, walt)
    assert voice_context.IDENTITY_NOTE not in voice_context.render(household, [], [], None)
