"""A privacy question whose held content changed gets a new review id, so a tick on an older review.md
(answering the question about the old content) binds to nothing."""

import sqlite3
from typing import Any

from ibid import familyfile
from ibid.context import Ctx
from ibid.pipeline import ingest, privacy, reviews
from ibid.pipeline.rows import load_family
from ibid.providers.elevenlabs import Conversation, Turn
from ibid.providers.pinecone import Hit
from tests.fakes import signed_call

FLOOD = (
    "The flood came in August 1955 when the Brodhead Creek rose over the bridge and we watched "
    "the Henry house float past from the bridge while it rained eighty millimetres in one day."
)
TITLE = "The 1955 flood"


def two_private_stories(conn: sqlite3.Connection, p_target: float = 0.6, p_provisional: float = 0.9) -> None:
    """S (10): June's private story; P (11): Walt's provisional private story with the same title, and an
    open same-story review linking P's telling to S."""
    c = conn.execute
    c("INSERT INTO families(id, slug, name, box_folder_id, pinecone_ns, public) VALUES(1,'h','H','0','h',0)")
    c("INSERT INTO narrators(id, family_id, name) VALUES(1,1,'Walt'),(2,1,'June')")
    c(
        "INSERT INTO calls(id, narrator_id, el_conversation_id, direction, status) "
        "VALUES(1,1,'c1','outbound','ingested'),(2,2,'c2','outbound','ingested')"
    )
    c(f"INSERT INTO stories(id, family_id, title, status) VALUES(10,1,'{TITLE}','private'),(11,1,'{TITLE}','private')")
    c(
        "INSERT INTO tellings(id, story_id, call_id, narrator_id, text) "
        "VALUES(5,10,2,2,'june private'),(6,11,1,1,'walt private')"
    )
    c(
        "INSERT INTO decisions(id, kind, subject_type, subject_id, p) "
        "VALUES(100,'privacy','story',10,?),(101,'privacy','story',11,?),(102,'retell_s10','call',1,0.7)",
        (p_target, p_provisional),
    )
    c(
        "INSERT INTO reviews(id, decision_id, prompt, box_line_key, status, candidate_story_id) "
        "VALUES(1,100,?,'privacy-100','open',10)",
        (privacy.prompt(TITLE, p_target),),
    )
    c(
        "INSERT INTO reviews(id, decision_id, prompt, box_line_key, status, candidate_story_id) "
        "VALUES(2,101,?,'privacy-101','open',11)",
        (privacy.prompt(TITLE, p_provisional),),
    )
    c(
        "INSERT INTO reviews(id, decision_id, prompt, box_line_key, status, candidate_story_id, telling_id) "
        f"VALUES(3,102,'Is this the same story as \"{TITLE}\"? (p=0.70)','review-102','open',10,6)"
    )


def status(conn: sqlite3.Connection, story_id: int) -> str:
    return str(conn.execute("SELECT status FROM stories WHERE id=?", (story_id,)).fetchone()[0])


async def merge_then_answer_stale(ctx: Ctx, stale_review: int) -> str:
    fam = load_family(ctx.conn, 1)
    stale = familyfile.render_review(reviews.open_reviews(ctx.conn, fam))
    shown = familyfile.review_prompts(stale)
    await reviews.apply_answers(ctx, fam, {3: "yes"}, {3: shown[3]})
    assert status(ctx.conn, 11) == "merged" and status(ctx.conn, 10) == "private"
    await reviews.apply_answers(ctx, fam, {stale_review: "no"}, shown)
    return stale


async def test_stale_no_on_a_moved_privacy_question_releases_nothing(ctx: Ctx) -> None:
    two_private_stories(ctx.conn)
    await merge_then_answer_stale(ctx, 2)
    assert status(ctx.conn, 10) == "private"
    [(fresh_id, prompt)] = reviews.open_reviews(ctx.conn, load_family(ctx.conn, 1))
    assert fresh_id > 3
    assert prompt == privacy.prompt(TITLE, 0.9)
    old = ctx.conn.execute("SELECT id, status, box_line_key FROM reviews WHERE id IN (1, 2) ORDER BY id").fetchall()
    assert [(r["id"], r["status"]) for r in old] == [(1, "no"), (2, "no")]
    assert all(r["box_line_key"].startswith(privacy.SUPERSEDED_PREFIX) for r in old)
    later = ctx.conn.execute("INSERT INTO reviews(prompt, status) VALUES('x', 'no')").lastrowid
    assert later is not None and later > fresh_id


async def test_stale_no_on_the_survivors_own_question_releases_nothing(ctx: Ctx) -> None:
    two_private_stories(ctx.conn, p_target=0.9, p_provisional=0.6)
    await merge_then_answer_stale(ctx, 1)
    assert status(ctx.conn, 10) == "private"
    [(fresh_id, _)] = reviews.open_reviews(ctx.conn, load_family(ctx.conn, 1))
    assert fresh_id > 3


async def test_fresh_question_after_a_merge_can_still_release(ctx: Ctx) -> None:
    two_private_stories(ctx.conn)
    await merge_then_answer_stale(ctx, 2)
    fam = load_family(ctx.conn, 1)
    current = familyfile.render_review(reviews.open_reviews(ctx.conn, fam))
    answered = current.replace("- [ ] no", "- [x] no")
    await reviews.apply_answers(ctx, fam, familyfile.parse_review(answered), familyfile.review_prompts(answered))
    assert status(ctx.conn, 10) == "active"


def units(title: str) -> list[dict[str, Any]]:
    return [{"title": title, "text": "...", "start_s": 4, "end_s": 6}]


async def test_ingest_merge_into_private_story_rotates_its_privacy_question(
    ctx: Ctx, halloran: dict[str, int]
) -> None:
    ctx.conn.execute("UPDATE stories SET status='private' WHERE id=10")
    ctx.conn.execute("INSERT INTO decisions(id, kind, subject_type, subject_id, p) VALUES(70,'privacy','story',10,0.7)")
    prompt = privacy.prompt("The '55 flood", 0.7)
    ctx.conn.execute(
        "INSERT INTO reviews(id, decision_id, prompt, box_line_key, status, candidate_story_id) "
        "VALUES(4, 70, ?, 'privacy-70', 'open', 10)",
        (prompt,),
    )
    fam = load_family(ctx.conn, 1)
    stale = familyfile.render_review(reviews.open_reviews(ctx.conn, fam))
    turns = [Turn("agent", "Tell me more about that.", 0.0), Turn("user", FLOOD, 5.0)]
    ctx.elevenlabs.add(Conversation("conv_m", turns, signed_call(ctx, 2), None, "done"))
    ctx.pinecone.by_query = {FLOOD: [Hit("telling-5", 0.8, {"story_id": 10})]}
    ctx.jev.answers.update({"retell_": 0.95})
    ctx.ollama.queue(units("The flood again"), {"details": []}, [])
    await ingest.ingest_conversation(ctx, "conv_m")
    assert ctx.conn.execute("SELECT COUNT(*) FROM tellings WHERE story_id=10").fetchone()[0] == 2

    [(fresh_id, fresh_prompt)] = reviews.open_reviews(ctx.conn, fam)
    assert fresh_id != 4 and fresh_prompt == prompt
    row = ctx.conn.execute("SELECT * FROM reviews WHERE id=?", (fresh_id,)).fetchone()
    assert (row["decision_id"], row["box_line_key"], row["candidate_story_id"]) == (70, "privacy-70", 10)

    await reviews.apply_answers(ctx, fam, {4: "no"}, familyfile.review_prompts(stale))
    assert status(ctx.conn, 10) == "private"


def test_same_prompt_ignores_unicode_compatibility_forms() -> None:
    prompt = privacy.prompt("The first car", 0.6)
    assert familyfile.same_prompt("Keep “The ﬁrst car” out of the family book? （p=０.60）", prompt)
    assert not familyfile.same_prompt("Keep “The last car” out of the family book? (p=0.60)", prompt)
