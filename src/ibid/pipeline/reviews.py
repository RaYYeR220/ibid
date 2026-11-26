"""Apply the family's answers to Ibid's open questions: same story (merge) and privacy (hold or release)."""

import json
import logging
import re
import sqlite3

from ibid import db, jobs
from ibid.context import Ctx
from ibid.db import transaction
from ibid.familyfile import Answer
from ibid.models import Family
from ibid.pipeline import privacy
from ibid.pipeline.rows import survivor

log = logging.getLogger(__name__)

_PROMPT_P = re.compile(r"\(p=([0-9]*\.?[0-9]+)\)\s*$")
OPEN_REVIEWS = (
    "SELECT r.* FROM reviews r JOIN stories s ON s.id = r.candidate_story_id "
    "WHERE s.family_id=? AND r.status='open' AND (r.box_line_key LIKE 'privacy-%' "
    "OR (r.box_line_key LIKE 'review-%' AND r.telling_id IS NOT NULL))"
)


def reupsert_key(family_id: int) -> str:
    return f"memory.reupsert:{family_id}"


def open_reviews(conn: sqlite3.Connection, family: Family) -> list[tuple[int, str]]:
    rows = conn.execute(OPEN_REVIEWS + " ORDER BY r.id", (family.id,)).fetchall()
    return [(int(r["id"]), str(r["prompt"])) for r in rows]


def _open_review(conn: sqlite3.Connection, family: Family, review_id: int) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(OPEN_REVIEWS + " AND r.id=?", (family.id, review_id)).fetchone()
    return row


async def resolve_review(ctx: Ctx, family: Family, review_id: int, answer: Answer) -> bool:
    """Apply the family's yes/no to one of its open reviews; False when it is not theirs, not open,
    or cannot be applied. Moved tellings are re-filed in Pinecone by the next sync."""
    review = _open_review(ctx.conn, family, review_id)
    return review is not None and await _resolve(ctx, family, review, answer)


async def _resolve(ctx: Ctx, family: Family, review: sqlite3.Row, answer: Answer) -> bool:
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
