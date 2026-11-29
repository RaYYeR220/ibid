"""Apply the family's answers to Ibid's open questions: same story (merge) and privacy (hold or release)."""

import json
import logging
import re
import sqlite3

from ibid import db, jobs
from ibid.context import Ctx
from ibid.db import transaction
from ibid.familyfile import Answer, same_prompt
from ibid.models import Family
from ibid.pipeline import privacy, retell
from ibid.pipeline.rows import load_narrator, survivor

log = logging.getLogger(__name__)

_PROMPT_P = re.compile(r"\(p=([0-9]*\.?[0-9]+)\)\s*$")
OPEN_REVIEWS = (
    "SELECT r.* FROM reviews r JOIN stories s ON s.id = r.candidate_story_id "
    "WHERE s.family_id=? AND r.status='open' AND (r.box_line_key LIKE 'privacy-%' "
    "OR (r.box_line_key LIKE 'review-%' AND r.telling_id IS NOT NULL))"
)


def reupsert_key(family_id: int) -> str:
    return f"memory.reupsert:{family_id}"


def _is_privacy(review: sqlite3.Row) -> bool:
    return str(review["box_line_key"] or "").startswith("privacy-")


def _story_of(conn: sqlite3.Connection, review: sqlite3.Row) -> int:
    return survivor(conn, int(review["candidate_story_id"])) or int(review["candidate_story_id"])


def _review_p(conn: sqlite3.Connection, review: sqlite3.Row) -> float:
    """p of the decision behind a review, else the p printed in its prompt, else 1.0."""
    if review["decision_id"] is not None:
        row = conn.execute("SELECT p FROM decisions WHERE id=?", (review["decision_id"],)).fetchone()
        if row is not None and row[0] is not None:
            return float(row[0])
    m = _PROMPT_P.search(str(review["prompt"]))
    return float(m.group(1)) if m else 1.0


def _open_privacy(conn: sqlite3.Connection, story_id: int) -> list[sqlite3.Row]:
    rows: list[sqlite3.Row] = conn.execute(
        "SELECT * FROM reviews WHERE candidate_story_id=? AND status='open' AND box_line_key LIKE 'privacy-%' "
        "ORDER BY id",
        (story_id,),
    ).fetchall()
    return rows


def open_reviews(conn: sqlite3.Connection, family: Family) -> list[tuple[int, str]]:
    """Open reviews to show the family, at most one privacy question per story (the highest p)."""
    rows = conn.execute(OPEN_REVIEWS + " ORDER BY r.id", (family.id,)).fetchall()
    best: dict[int, sqlite3.Row] = {}
    for r in rows:
        if _is_privacy(r):
            story = _story_of(conn, r)
            if story not in best or _review_p(conn, r) > _review_p(conn, best[story]):
                best[story] = r
    shown = {int(r["id"]) for r in best.values()}
    return [(int(r["id"]), str(r["prompt"])) for r in rows if not _is_privacy(r) or int(r["id"]) in shown]


def _open_review(conn: sqlite3.Connection, family: Family, review_id: int) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(OPEN_REVIEWS + " AND r.id=?", (family.id, review_id)).fetchone()
    return row


async def apply_answers(
    ctx: Ctx, family: Family, answers: dict[int, Answer | None], shown: dict[int, str] | None = None
) -> int:
    """Apply one read of the family's answers; returns how many reviews were resolved.

    An answer counts only for the question the family was shown: with shown (the prompt line read
    under each marker), a review whose prompt has changed since is left open. Privacy answers go
    before any merge, keep-private first, so each binds to the story named in its prompt; then
    same-story answers. When one read says yes and no to privacy questions about one story, yes wins
    and all of them close as yes.
    """
    conn = ctx.conn
    given: dict[int, Answer] = {}
    rows: dict[int, sqlite3.Row] = {}
    for review_id, answer in answers.items():
        row = _open_review(conn, family, review_id) if answer is not None else None
        if row is None or answer is None:
            continue
        if shown is not None and not same_prompt(shown.get(review_id, ""), str(row["prompt"])):
            log.info("review %s left open: the family answered an older version of its question", review_id)
            continue
        given[review_id], rows[review_id] = answer, row
    by_story: dict[int, list[int]] = {}
    for review_id, row in rows.items():
        if _is_privacy(row):
            by_story.setdefault(_story_of(conn, row), []).append(review_id)
    resolved = 0
    settled: set[int] = set()
    for ids in by_story.values():
        if {given[i] for i in ids} == {"yes", "no"}:
            with transaction(conn):
                for review_id in ids:
                    _close(ctx, rows[review_id], "yes", "hold")
            resolved += len(ids)
            settled.update(ids)
    def order(review_id: int) -> tuple[int, int]:
        if _is_privacy(rows[review_id]):
            return (0 if given[review_id] == "yes" else 1, review_id)
        return (2, review_id)

    rest = sorted((i for i in rows if i not in settled), key=order)
    for review_id in rest:
        if await resolve_review(ctx, family, review_id, given[review_id]):
            resolved += 1
    return resolved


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
    """The family said the story may go in the book: make it active, research it, write its chapter.

    While another privacy question about the same story is still open, only this one closes."""
    conn = ctx.conn
    story_id = survivor(conn, int(review["candidate_story_id"]))
    with transaction(conn):
        if story_id is None:
            _close(ctx, review, "no", "skip")
            return
        others = any(
            int(r["id"]) != int(review["id"])
            for sid in {story_id, int(review["candidate_story_id"])}
            for r in _open_privacy(conn, sid)
        )
        if others:
            _close(ctx, review, "no", "hold")
            return
        conn.execute("UPDATE stories SET status='active' WHERE id=? AND status='private'", (story_id,))
        claims = [
            int(r[0])
            for r in conn.execute(
                "SELECT id FROM claims WHERE story_id=? AND status='skipped_private' ORDER BY id", (story_id,)
            )
        ]
        conn.execute("UPDATE claims SET status='pending' WHERE story_id=? AND status='skipped_private'", (story_id,))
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
    other_telling, versions = await _two_versions(ctx, int(review["telling_id"]), target)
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
        conn.executemany(
            "INSERT INTO disagreements(story_a, story_b, field, version_a, version_b, p, telling_a, telling_b) "
            "VALUES(?,NULL,?,?,?,?,?,?)",
            [(target, d.field, d.version_a, d.version_b, d.p, other_telling, review["telling_id"]) for d in versions],
        )
        if "private" in (stories[provisional]["status"], stories[target]["status"]):
            _carry_privacy(conn, stories[provisional], stories[target])
        _close(ctx, review, "yes", "auto")
        _queue_reupsert(conn, family, moved)
        for story_id in (target, provisional):
            jobs.enqueue(conn, jobs.CHAPTER, {"story_id": story_id}, dedupe_key=f"chapter:{story_id}")
    return True


async def _two_versions(
    ctx: Ctx, telling_id: int, target: int
) -> tuple[int | None, list[retell.Disagreement]]:
    """The family said two tellings are one story: when two different people told them, look for where their
    accounts differ, as an automatic merge does. Best effort: the merge is the family's decision and goes
    ahead whatever this finds; a pair already compared is not compared again."""
    conn = ctx.conn
    new = conn.execute("SELECT id, text, narrator_id, call_id FROM tellings WHERE id=?", (telling_id,)).fetchone()
    if new is None or new["narrator_id"] is None:
        return None, []
    other = conn.execute(
        "SELECT id, text, narrator_id FROM tellings WHERE story_id=? AND narrator_id IS NOT NULL AND narrator_id<>? "
        "ORDER BY id DESC LIMIT 1",
        (target, new["narrator_id"]),
    ).fetchone()
    if other is None:
        return None, []
    compared = conn.execute(
        "SELECT 1 FROM disagreements WHERE (telling_a=? AND telling_b=?) OR (telling_a=? AND telling_b=?)",
        (other["id"], new["id"], new["id"], other["id"]),
    ).fetchone()
    if compared is not None:
        return None, []
    try:
        found = await retell.two_versions(
            ctx.ollama, ctx.jev, ctx.settings.models.extract, ctx.thresholds,
            other["text"], load_narrator(conn, int(other["narrator_id"])),
            new["text"], load_narrator(conn, int(new["narrator_id"])),
            int(new["call_id"] or 0),
        )
    except Exception as exc:
        log.warning("two versions not checked for tellings %s and %s: %s", other["id"], new["id"], exc)
        return None, []
    return int(other["id"]), found


def _carry_privacy(conn: sqlite3.Connection, provisional: sqlite3.Row, target: sqlite3.Row) -> None:
    """Privacy is sticky across a merge: held content keeps the merged story held until the family answers.

    The open privacy questions of both stories fold into one: the highest p (a tie keeps the
    surviving story's own); the others are retired, being unanswered. The one kept gets a new review id:
    the story it holds back now has more in it, so an answer ticked on a review.md written before the
    merge binds to nothing and the family is asked again.
    """
    target_id = int(target["id"])
    p = privacy.held_p(conn, int(provisional["id"]))
    asking = [*_open_privacy(conn, target_id), *_open_privacy(conn, int(provisional["id"]))]
    if asking:
        keep = max(
            asking,
            key=lambda r: (_review_p(conn, r), int(r["candidate_story_id"]) == target_id, -int(r["id"])),
        )
        for r in asking:
            if r["id"] != keep["id"]:
                privacy.retire(conn, int(r["id"]))
        prompt = str(keep["prompt"])
        if int(keep["candidate_story_id"]) != target_id:
            prompt = privacy.prompt(str(target["title"]), _review_p(conn, keep))
        privacy.rotate(conn, int(keep["id"]), target_id, prompt)
    if target["status"] != "active":
        return
    conn.execute("UPDATE stories SET status='private' WHERE id=?", (target_id,))
    if not asking:
        conn.execute(
            "INSERT INTO reviews(decision_id, prompt, box_line_key, status, candidate_story_id) "
            "VALUES(NULL, ?, ?, 'open', ?)",
            (privacy.prompt(str(target["title"]), p), f"privacy-story-{target_id}", target_id),
        )


def _queue_reupsert(conn: sqlite3.Connection, family: Family, telling_ids: list[int]) -> None:
    current = set(json.loads(db.kv_get(conn, reupsert_key(family.id)) or "[]"))
    db.kv_set(conn, reupsert_key(family.id), json.dumps(sorted(current | set(telling_ids))))
