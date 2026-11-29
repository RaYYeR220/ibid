import sqlite3
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel

from ibid.config import Thresholds
from ibid.models import Narrator
from ibid.pipeline.memory import Candidate
from ibid.pipeline.segment import StoryUnit
from ibid.providers.jev import Jev, NoulResult
from ibid.providers.ollama import Ollama

MAX_TELLINGS = 3
MAX_CONFLICTS = 5


@dataclass(frozen=True)
class RetellDecision:
    kind: Literal["merge", "ask", "new"]
    story_id: int | None
    p: float
    decision_id: int | None
    candidate_story_id: int | None = None
    review_id: int | None = None

    def __post_init__(self) -> None:
        if self.kind == "merge" and self.story_id is None:
            raise ValueError("a merge decision needs story_id")
        if self.kind != "merge" and self.story_id is not None:
            raise ValueError("story_id is set only for merge")
        if self.kind == "ask" and self.review_id is None:
            raise ValueError("an ask decision needs review_id")
        if self.kind != "ask" and self.review_id is not None:
            raise ValueError("review_id is set only for ask")


@dataclass(frozen=True)
class Disagreement:
    field: str
    version_a: str
    version_b: str
    p: float
    decision_id: int


class DetailsOut(BaseModel):
    details: list[str]


class ConflictOut(BaseModel):
    field: str
    version_a: str
    version_b: str


def _noul(result: object) -> NoulResult:
    assert isinstance(result, NoulResult)
    return result


RETELL_QUESTION = (
    "Is the new telling about the same real-life event as candidate {sid}? Retellings may differ in wording, "
    "order, numbers and details. Different family members often remember one event differently and contradict "
    "each other about the weather, the place or who was there: when the occasion, the date and the people match, "
    "a disagreement in the details is still the same event. A different occasion that only shares a theme, a place "
    "or the people is not the same event."
)


def retell_question(sid: str) -> str:
    """The instructions of the retell question for one candidate; the retell eval asks exactly this."""
    return RETELL_QUESTION.format(sid=sid)


def _story_state(conn: sqlite3.Connection, story_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT title, summary FROM stories WHERE id=?", (story_id,)).fetchone()
    if row is None:
        raise LookupError(f"story {story_id} not found")
    texts = conn.execute(
        "SELECT text FROM tellings WHERE story_id=? ORDER BY id LIMIT ?", (story_id, MAX_TELLINGS)
    ).fetchall()
    return {"title": row["title"], "summary": row["summary"], "tellings": [t["text"] for t in texts]}


def review_prompt(narrator: str, new_title: str, candidate_title: str, p: float) -> str:
    """The question in review.md: whose telling, which story it may join, and Jev's p. The family has to see what
    is being compared to answer it."""
    told = f"{narrator}'s \"{new_title}\"" if new_title.strip() else f"{narrator}'s new telling"
    return f'Is {told} the same story as "{candidate_title}"? (p={p:.2f})'


async def decide(
    conn: sqlite3.Connection,
    jev: Jev,
    thresholds: Thresholds,
    unit: StoryUnit,
    candidates: list[Candidate],
    narrator: Narrator,
    call_id: int,
) -> RetellDecision:
    if not candidates:
        return RetellDecision("new", None, 0.0, None)
    states = {f"s{c.story_id}": _story_state(conn, c.story_id) for c in candidates}
    state = {"new_telling": {"narrator": narrator.name, "text": unit.text}, "candidates": states}
    questions = {
        f"retell_s{c.story_id}": {
            "type": "noul",
            "instructions": retell_question(f"s{c.story_id}"),
        }
        for c in candidates
    }
    results = await jev.ask_many(questions, state, ("call", call_id))
    answers = {c.story_id: _noul(results[f"retell_s{c.story_id}"]) for c in candidates}
    best_id = max(answers, key=lambda sid: answers[sid].p)
    best = answers[best_id]
    for sid, res in answers.items():
        if sid != best_id:
            jev.record_action(res.decision_id, "skip")
    if best.p >= thresholds.retell_auto:
        jev.record_action(best.decision_id, "auto")
        return RetellDecision("merge", best_id, best.p, best.decision_id, candidate_story_id=best_id)
    if best.p >= thresholds.retell_ask:
        title = states[f"s{best_id}"]["title"]
        cur = conn.execute(
            "INSERT INTO reviews(decision_id, prompt, box_line_key, status, candidate_story_id) "
            "VALUES(?,?,?,?,?)",
            (
                best.decision_id,
                review_prompt(narrator.name, unit.title, title, best.p),
                f"review-{best.decision_id}",
                "open",
                best_id,
            ),
        )
        jev.record_action(best.decision_id, "ask")
        return RetellDecision(
            "ask", None, best.p, best.decision_id, candidate_story_id=best_id, review_id=int(cur.lastrowid or 0)
        )
    jev.record_action(best.decision_id, "skip")
    return RetellDecision("new", None, best.p, best.decision_id)


def link_review(conn: sqlite3.Connection, review_id: int, telling_id: int) -> None:
    conn.execute("UPDATE reviews SET telling_id=? WHERE id=?", (telling_id, review_id))


async def new_details(
    ollama: Ollama, model: str, unit: StoryUnit, earlier_tellings: list[str]
) -> list[str]:
    earlier = "\n\n".join(f"Earlier telling {i + 1}:\n{t}" for i, t in enumerate(earlier_tellings))
    messages = [
        {
            "role": "system",
            "content": "List the facts in the NEW telling that are absent from the earlier tellings. "
            "Never restate or paraphrase a fact that already appears in an earlier telling as new. "
            "Return an empty list if there is nothing new.",
        },
        {"role": "user", "content": f"{earlier}\n\nNEW telling:\n{unit.text}"},
    ]
    out = await ollama.chat_json(messages, model, DetailsOut)
    return [d.strip() for d in out.details if d.strip()]


async def two_versions(
    ollama: Ollama,
    jev: Jev,
    model: str,
    thresholds: Thresholds,
    telling_a: str,
    narrator_a: Narrator,
    telling_b: str,
    narrator_b: Narrator,
    call_id: int,
) -> list[Disagreement]:
    if narrator_a.id == narrator_b.id:
        return []
    messages = [
        {
            "role": "system",
            "content": "Two different people told the same event. List up to "
            f"{MAX_CONFLICTS} facts on which their accounts differ (field, what A says, what B says). "
            "Return an empty list if they do not differ.",
        },
        {
            "role": "user",
            "content": f"A ({narrator_a.name}):\n{telling_a}\n\nB ({narrator_b.name}):\n{telling_b}",
        },
    ]
    found = (await ollama.chat_json(messages, model, list[ConflictOut]))[:MAX_CONFLICTS]
    if not found:
        return []
    questions = {
        f"two_versions_{i}": {
            "type": "noul",
            "instructions": f"Do telling_a and telling_b genuinely disagree about conflicts.c{i}?",
        }
        for i, c in enumerate(found)
    }
    state = {
        "telling_a": {"narrator": narrator_a.name, "text": telling_a},
        "telling_b": {"narrator": narrator_b.name, "text": telling_b},
        "conflicts": {
            f"c{i}": {"field": c.field, "version_a": c.version_a, "version_b": c.version_b}
            for i, c in enumerate(found)
        },
    }
    results = await jev.ask_many(questions, state, ("call", call_id))
    kept: list[Disagreement] = []
    for i, c in enumerate(found):
        r = _noul(results[f"two_versions_{i}"])
        if r.p >= thresholds.two_versions:
            jev.record_action(r.decision_id, "auto")
            kept.append(Disagreement(c.field, c.version_a, c.version_b, r.p, r.decision_id))
        else:
            jev.record_action(r.decision_id, "skip")
    return kept
