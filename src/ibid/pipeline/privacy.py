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


async def gate(
    jev: Jev, thresholds: Thresholds, title: str, text: str, subject: tuple[str, int]
) -> PrivacyDecision:
    result = await jev.noul("privacy", QUESTION, {"title": title, "text": text}, subject)
    held = result.p >= thresholds.privacy_hold
    jev.record_action(result.decision_id, "hold" if held else "auto")
    return PrivacyDecision(held, result.p, result.decision_id)
