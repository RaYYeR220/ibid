import re
from dataclasses import dataclass
from typing import Literal

from ibid.config import Thresholds
from ibid.models import Claim
from ibid.providers.jev import ChoiceResult, Jev
from ibid.sources import LOOKUPS, Found, SourceDeps

VERDICT_CRITERIA = {
    "supports": "the evidence confirms what the claim says",
    "contradicts": "the evidence directly states something incompatible with the claim",
    "unrelated": "the evidence does not bear on the claim",
}
NO_SUPPORT_SOURCES = {"loc_search"}
MAX_EXCERPT = 220
MIN_EXCERPT = 60
_ABBREV = re.compile(r"[\(\"“]?[A-Z][A-Za-z]{0,3}\.?")
SOURCE_NAMES = {
    "era5": "ERA5 reanalysis",
    "loc": "Chronicling America",
    "loc_search": "Chronicling America search",
    "web": "Web source",
    "places": "Google Maps listing",
    "bls_cpi": "BLS CPI-U",
}
CONTEXT_UNRELATED_BELOW = 0.5
_BANNED = re.compile(r"\b(wrong|incorrect|false)", re.IGNORECASE)

Verdict = Literal["supports", "contradicts", "context"]


@dataclass(frozen=True)
class FootnoteDraft:
    verdict: Verdict
    p: float
    text: str
    found_index: int
    decision_id: int


def _sentences(text: str) -> list[str]:
    parts: list[str] = []
    start = 0
    for m in re.finditer(r"[.!?]+\s+", text):
        before = text[start : m.start()].split(" ")[-1]
        if m.group().startswith(".") and _ABBREV.fullmatch(before):
            continue
        parts.append(text[start : m.start() + 1].strip())
        start = m.end()
    if text[start:].strip():
        parts.append(text[start:].strip())
    return parts


def _trim(excerpt: str) -> str:
    text = " ".join(excerpt.split())
    out = ""
    for sentence in _sentences(text):
        out = f"{out} {sentence}".strip()
        if len(out) >= MIN_EXCERPT:
            break
    if len(out) <= MAX_EXCERPT:
        return out
    cut = out[:MAX_EXCERPT]
    if not out[MAX_EXCERPT].isspace():
        head, sep, _ = cut.rpartition(" ")
        cut = head if sep else cut
    return cut.rstrip(" ,;:")


def _cite(title: str, published: str | None) -> str:
    return f"{title}, {published}" if published else title


def footnote_text(claim: Claim, found: Found, verdict: Verdict, narrator_name: str) -> str:
    excerpt = _trim(found.excerpt)
    title = found.title
    if _BANNED.search(title):
        title = SOURCE_NAMES.get(found.source, "Public record")
    if not excerpt or _BANNED.search(excerpt):
        return f"{_cite(title, found.published)}."
    if verdict == "contradicts":
        who = "The narrator" if _BANNED.search(narrator_name) else narrator_name
        return f"The record says: {excerpt.rstrip('.!?')}. {who} remembers it differently."
    return f"{_cite(title, found.published)}: {excerpt}"


def _p_unrelated(res: ChoiceResult) -> float:
    return res.probabilities.get("unrelated", 0.0)


async def judge(
    jev: Jev,
    thresholds: Thresholds,
    claim: Claim,
    found: list[Found],
    subject: tuple[str, int],
    narrator_name: str = "The narrator",
) -> FootnoteDraft | None:
    if not found:
        return None
    state = {
        "claim": claim.text,
        "evidence": {
            f"e{i}": {"source": f.source, "title": f.title, "published": f.published, "excerpt": f.excerpt}
            for i, f in enumerate(found)
        },
    }
    questions = {
        f"verdict_e{i}": {
            "type": "choice",
            "instructions": f"Does evidence.e{i} support the claim, contradict it, or is it unrelated to it?",
            "criteria": VERDICT_CRITERIA,
        }
        for i in range(len(found))
    }
    raw = await jev.ask_many(questions, state, subject)
    results: list[ChoiceResult] = []
    for i in range(len(found)):
        r = raw[f"verdict_e{i}"]
        assert isinstance(r, ChoiceResult)
        results.append(r)

    def label_p(i: int) -> tuple[str, float]:
        r = results[i]
        if found[i].source in NO_SUPPORT_SOURCES or r.label not in ("supports", "contradicts"):
            return "unrelated", 0.0
        return r.label, r.probabilities.get(r.label, 0.0)

    eligible = [i for i in range(len(found)) if label_p(i)[0] != "unrelated"]
    supporting = [i for i in eligible if label_p(i)[0] == "supports"]
    contradicting = [i for i in eligible if label_p(i)[0] == "contradicts"]
    pick: tuple[int, Verdict, float] | None = None
    strong = [i for i in supporting if label_p(i)[1] >= thresholds.verdict_supports]
    if strong:
        best = max(strong, key=lambda i: label_p(i)[1])
        pick = (best, "supports", label_p(best)[1])
    elif not supporting:
        strong = [i for i in contradicting if label_p(i)[1] >= thresholds.verdict_contradicts]
        if strong:
            best = max(strong, key=lambda i: label_p(i)[1])
            pick = (best, "contradicts", label_p(best)[1])
    if pick is None:
        i = min(
            range(len(found)),
            key=lambda k: (results[k].label == "contradicts", _p_unrelated(results[k])),
        )
        if _p_unrelated(results[i]) >= CONTEXT_UNRELATED_BELOW:
            for r in results:
                jev.record_action(r.decision_id, "skip")
            return None
        pick = (i, "context", 1.0 - _p_unrelated(results[i]))
    idx, verdict, p = pick
    for i, r in enumerate(results):
        jev.record_action(r.decision_id, "auto" if i == idx else "skip")
    text = footnote_text(claim, found[idx], verdict, narrator_name)
    return FootnoteDraft(verdict, p, text, idx, results[idx].decision_id)


async def check_claim(
    jev: Jev,
    thresholds: Thresholds,
    claim: Claim,
    label: str,
    deps: SourceDeps,
    subject: tuple[str, int],
    narrator_name: str = "The narrator",
) -> tuple[list[Found], FootnoteDraft | None]:
    found = await LOOKUPS[label](claim, deps)
    return found, await judge(jev, thresholds, claim, found, subject, narrator_name)
