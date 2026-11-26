import json
from typing import Any

from ibid import calltoken, db
from ibid.context import Ctx
from ibid.voice import context, steer
from ibid.voice.context import Queued, Recalled
from tests.fakes import call_token

TURNS = [
    ("user", "Hello."),
    ("assistant", "Hi Walt. How are you today?"),
    ("user", "Fine, fine."),
    ("assistant", "Last time you told me about the flood."),
    ("user", "Oh yes, the creek."),
    ("assistant", "What happened to the bridge?"),
    ("user", "It went right down the water."),
    ("assistant", "Goodness."),
    ("user", "We stood on the hill and watched it go."),
]
FLOOD = Recalled(10, "The '55 flood", "The creek took the bridge.", ("The Henry house floated past.",))


def messages() -> list[dict[str, Any]]:
    return [{"role": "system", "content": "rules"}, *({"role": r, "content": t} for r, t in TURNS)]


def walt(ctx: Ctx) -> context.Caller:
    return context.resolve(ctx, call_token(ctx, 1))


def queued(*texts: str) -> list[Queued]:
    return [Queued((i,), t) for i, t in enumerate(texts, start=100)]


async def test_steer_writes_kv_and_failure_is_ignored(ctx: Ctx, halloran: dict[str, int]) -> None:
    caller = walt(ctx)
    ctx.jev.answers.update({"next_question": ("q2", 0.7), "wrap_up": 0.3})
    note = await steer.run(ctx, caller, messages(), queued("What was your first car?", "Who taught you to swim?"), None)

    stored = json.loads(db.kv_get(ctx.conn, context.steer_key(caller.ref)) or "{}")
    assert note == stored
    assert stored["next_question"] == "Who taught you to swim?" and stored["question_ids"] == [101]
    assert stored["wrap_up_p"] == 0.3
    assert len(ctx.jev.calls) == 1
    call = ctx.jev.calls[0]
    assert set(call["questions"]) == {"next_question", "wrap_up"}
    assert call["questions"]["wrap_up"] == {"type": "noul", "instructions": steer.WRAP_UP_QUESTION}
    assert call["subject"] == ("narrator", 1)
    assert call["state"]["candidates"] == {"q1": "What was your first car?", "q2": "Who taught you to swim?"}
    rows = ctx.conn.execute("SELECT kind, action FROM decisions ORDER BY id").fetchall()
    assert [(r[0], r[1]) for r in rows] == [("next_question", "auto"), ("wrap_up", "skip")]
    assert caller.ref not in json.dumps(call) and "ibid_call" not in json.dumps(call)

    ctx.jev.answers.clear()
    assert await steer.run(ctx, caller, messages(), queued("What was your first car?"), None) is None
    assert json.loads(db.kv_get(ctx.conn, context.steer_key(caller.ref)) or "{}") == stored


async def test_steer_state_holds_last_six_turns(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.jev.answers.update({"wrap_up": 0.1})
    await steer.run(ctx, walt(ctx), messages(), [], None)
    state = ctx.jev.calls[0]["state"]
    assert [t["text"] for t in state["turns"]] == [t for _, t in TURNS[-6:]]
    assert [t["speaker"] for t in state["turns"]][:2] == ["ibid", "narrator"]
    assert set(ctx.jev.calls[0]["questions"]) == {"wrap_up"}


async def test_steer_stay_leaves_no_suggestion(ctx: Ctx, halloran: dict[str, int]) -> None:
    caller = walt(ctx)
    ctx.jev.answers.update({"next_question": (steer.STAY, 0.6), "wrap_up": 0.8})
    await steer.run(ctx, caller, messages(), queued("What was your first car?"), None)
    stored = json.loads(db.kv_get(ctx.conn, context.steer_key(caller.ref)) or "{}")
    assert stored["next_question"] is None and stored["question_ids"] == []
    assert stored["wrap_up_p"] == 0.8
    rows = ctx.conn.execute("SELECT kind, action FROM decisions ORDER BY id").fetchall()
    assert [(r[0], r[1]) for r in rows] == [("next_question", "skip"), ("wrap_up", "auto")]


async def test_steer_followups_fill_after_family_questions(ctx: Ctx, halloran: dict[str, int]) -> None:
    caller = walt(ctx)
    family = queued("Q one?", "Q two?", "Q three?", "Q four?")
    ctx.ollama.queue({"questions": ["Where was the Henry house?", "q one", "Who was with you on the hill?"]})
    ctx.jev.answers.update({"next_question": ("q5", 0.6), "wrap_up": 0.1})
    await steer.run(ctx, caller, messages(), family, FLOOD)

    criteria = ctx.jev.calls[0]["questions"]["next_question"]["criteria"]
    assert list(criteria) == ["q1", "q2", "q3", "q4", "q5", steer.STAY]
    assert criteria["q5"] == "Where was the Henry house?"
    stored = json.loads(db.kv_get(ctx.conn, context.steer_key(caller.ref)) or "{}")
    assert stored["next_question"] == "Where was the Henry house?" and stored["question_ids"] == []
    asked = ctx.ollama.calls[0]
    assert asked["model"] == ctx.settings.models.extract
    sent = json.dumps(asked["messages"])
    assert "The Henry house floated past." in sent and "We stood on the hill" in sent

    ctx.ollama.calls.clear()
    ctx.jev.calls.clear()
    await steer.run(ctx, caller, messages(), queued("1?", "2?", "3?", "4?", "5?", "6?"), FLOOD)
    assert ctx.ollama.calls == []
    assert len(ctx.jev.calls[0]["questions"]["next_question"]["criteria"]) == 6


async def test_steer_followup_failure_still_steers(ctx: Ctx, halloran: dict[str, int]) -> None:
    caller = walt(ctx)
    ctx.ollama.queue("no json here", "still none")
    ctx.jev.answers.update({"next_question": ("q1", 0.6), "wrap_up": 0.1})
    note = await steer.run(ctx, caller, messages(), queued("What was your first car?"), FLOOD)
    assert note is not None and note["next_question"] == "What was your first car?"
    assert list(ctx.jev.calls[0]["questions"]["next_question"]["criteria"]) == ["q1", steer.STAY]


async def test_steer_guest_subject_is_public_family(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.conn.execute(
        "INSERT INTO families(id, slug, name, pinecone_ns, public) VALUES(2, 'guestbook', 'Guestbook', 'guestbook', 1)"
    )
    guest = calltoken.issue_guest(calltoken.derive_key(ctx.secrets.init), int(ctx.clock().timestamp()))
    caller = context.resolve(ctx, guest)
    assert caller.mode == "guest" and caller.ref == calltoken.ref(guest)
    ctx.jev.answers.update({"wrap_up": 0.1})
    await steer.run(ctx, caller, messages(), [], None)
    assert ctx.jev.calls[0]["subject"] == ("family", 2)
    assert ctx.jev.calls[0]["state"]["turns"][-1]["speaker"] == "caller"


async def test_steer_without_a_call_ref_does_nothing(ctx: Ctx, halloran: dict[str, int]) -> None:
    caller = context.resolve(ctx, None)
    assert caller.mode == "guest" and caller.ref is None
    ctx.jev.answers.update({"wrap_up": 0.9})
    assert await steer.run(ctx, caller, messages(), [], None) is None
    assert ctx.jev.calls == []
    assert ctx.conn.execute("SELECT COUNT(*) FROM kv WHERE key LIKE 'brain.%'").fetchone()[0] == 0


async def test_steer_skips_already_asked(ctx: Ctx, halloran: dict[str, int]) -> None:
    caller = walt(ctx)
    assert caller.ref is not None
    db.kv_set(ctx.conn, context.asked_key(caller.ref), json.dumps([100]))
    ctx.jev.answers.update({"next_question": ("q1", 0.7), "wrap_up": 0.1})
    note = await steer.run(ctx, caller, messages(), queued("What was your first car?", "Who taught you to swim?"), None)
    question = ctx.jev.calls[0]["questions"]["next_question"]
    assert question["criteria"]["q1"] == "Who taught you to swim?" and "q2" not in question["criteria"]
    assert "already asked" in question["instructions"]
    assert note is not None and note["next_question"] == "Who taught you to swim?"

