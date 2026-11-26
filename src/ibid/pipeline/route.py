from dataclasses import dataclass

from ibid.config import Thresholds
from ibid.models import Claim
from ibid.providers.jev import Jev

CRITERIA = {
    "weather": "a statement about weather on a specific date and place, 1940 or later",
    "newspaper": "a dated public event in the United States before 1964 that local newspapers would have reported",
    "web": "a dated public event, sports result or widely documented fact",
    "place": "whether a named business, building or place existed or still exists",
    "price": "what something cost in a specific year",
    "skip": "nothing a public record could confirm",
}


@dataclass(frozen=True)
class RouteResult:
    label: str
    confidence: float
    decision_id: int
    act: bool


def acts(label: str, confidence: float, thresholds: Thresholds) -> bool:
    return label != "skip" and confidence >= thresholds.route_confidence


async def choose(
    jev: Jev, thresholds: Thresholds, claim: Claim, subject: tuple[str, int]
) -> RouteResult:
    state = {"claim": claim.text, "when": claim.when_text, "where": claim.where_text}
    res = await jev.choice(
        "route",
        "Which public record, if any, could confirm or contradict state.claim?",
        CRITERIA,
        state,
        subject,
    )
    act = acts(res.label, res.confidence, thresholds)
    jev.record_action(res.decision_id, "auto" if act else "skip")
    return RouteResult(res.label, res.confidence, res.decision_id, act)
