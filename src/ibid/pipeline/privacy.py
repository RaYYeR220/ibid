import sqlite3
from dataclasses import dataclass

from ibid.config import Thresholds
from ibid.providers.jev import Jev

QUESTION = (
    "Would a reasonable narrator want this kept out of a book the whole family reads "
    "(health, money, conflict, grief details)?"
)


@dataclass(frozen=True)
class PrivacyDecision:
    held: bool
    p: float
    decision_id: int


def prompt(title: str, p: float) -> str:
    return f'Keep "{" ".join(title.split())}" out of the family book? (p={p:.2f})'


def held_p(conn: sqlite3.Connection, story_id: int) -> float:
    """p of the privacy decision that held a story; 1.0 when it was held without one."""
    row = conn.execute(
        "SELECT d.p FROM reviews r JOIN decisions d ON d.id = r.decision_id WHERE r.candidate_story_id=? "
        "AND r.box_line_key LIKE 'privacy-%' AND d.p IS NOT NULL ORDER BY r.id DESC LIMIT 1",
        (story_id,),
    ).fetchone()
    return 1.0 if row is None else float(row[0])


SUPERSEDED_PREFIX = "superseded-"


def retire(conn: sqlite3.Connection, review_id: int) -> None:
    """Close an unanswered review the family may have been shown, keeping its row: its id stays taken (SQLite
    reuses the highest id once that row is deleted), so a tick under it on an older review.md binds to nothing,
    now or after later inserts. The key loses its prefix, so no privacy or same-story query matches it."""
    conn.execute(
        "UPDATE reviews SET status='no', resolved_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'), "
        "box_line_key=? || COALESCE(box_line_key, '') WHERE id=? AND status='open'",
        (SUPERSEDED_PREFIX, review_id),
    )


def rotate(conn: sqlite3.Connection, review_id: int, story_id: int, prompt: str) -> int:
    """Re-file an open privacy question under a new review id (about story_id, worded as prompt) and retire the
    old row. Done whenever the content the question holds back changes: a tick under the old id, on a
    review.md written before the change, then binds to nothing instead of releasing content the family
    never saw the question about. Returns the new id."""
    row = conn.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
    if row is None:
        raise LookupError(f"review {review_id} not found")
    cur = conn.execute(
        "INSERT INTO reviews(decision_id, prompt, box_line_key, status, telling_id, candidate_story_id) "
        "VALUES(?,?,?,'open',?,?)",
        (row["decision_id"], prompt, row["box_line_key"], row["telling_id"], story_id),
    )
    retire(conn, review_id)
    return int(cur.lastrowid or 0)


def rotate_open(conn: sqlite3.Connection, story_id: int) -> list[int]:
    """New ids for every open privacy question about story_id (its held content just changed)."""
    rows = conn.execute(
        "SELECT id, prompt FROM reviews WHERE candidate_story_id=? AND status='open' AND box_line_key LIKE 'privacy-%' "
        "ORDER BY id",
        (story_id,),
    ).fetchall()
    return [rotate(conn, int(r["id"]), story_id, str(r["prompt"])) for r in rows]


async def gate(
    jev: Jev, thresholds: Thresholds, title: str, text: str, subject: tuple[str, int]
) -> PrivacyDecision:
    result = await jev.noul("privacy", QUESTION, {"title": title, "text": text}, subject)
    held = result.p >= thresholds.privacy_hold
    jev.record_action(result.decision_id, "hold" if held else "auto")
    return PrivacyDecision(held, result.p, result.decision_id)
