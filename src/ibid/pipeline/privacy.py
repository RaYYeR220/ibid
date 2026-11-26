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


async def gate(
    jev: Jev, thresholds: Thresholds, title: str, text: str, subject: tuple[str, int]
) -> PrivacyDecision:
    result = await jev.noul("privacy", QUESTION, {"title": title, "text": text}, subject)
    held = result.p >= thresholds.privacy_hold
    jev.record_action(result.decision_id, "hold" if held else "auto")
    return PrivacyDecision(held, result.p, result.decision_id)
