from dataclasses import dataclass

from pydantic import BaseModel

from ibid.providers.ollama import Ollama

KINDS = ("weather", "newspaper", "web", "place", "price")
MAX_CLAIMS = 6


@dataclass(frozen=True)
class ClaimDraft:
    text: str
    kind: str
    when_text: str | None
    where_text: str | None


class ClaimOut(BaseModel):
    text: str
    kind: str
    when_text: str | None = None
    where_text: str | None = None


def _clean(value: str | None) -> str | None:
    value = (value or "").strip()
    return value or None


async def extract(
    ollama: Ollama, model: str, story_text: str, narrator_name: str, home_place: str | None
) -> list[ClaimDraft]:
    home = home_place or "unknown"
    system = (
        "List the checkable claims in the story: dated weather, named public events with a date, "
        "prices with a year, named places, sports results. Private family facts and feelings are not claims. "
        f"At most {MAX_CLAIMS} claims. For each give: text (a short paraphrase of the claim), "
        f"kind (one of {', '.join(KINDS)}), when_text (ISO YYYY-MM-DD or YYYY-MM, or a holiday form like "
        "'Thanksgiving 1971'; null if unknown), where_text (like 'City, ST'; null if unknown). "
        f"When the narrator clearly means their home, use their home place: {home}. "
        "Return an empty list if there is nothing checkable."
    )
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": f"Narrator: {narrator_name}\n\nStory:\n{story_text}"},
    ]
    out = await ollama.chat_json(messages, model, list[ClaimOut])
    drafts = [
        ClaimDraft(c.text.strip(), c.kind, _clean(c.when_text), _clean(c.where_text))
        for c in out
        if c.kind in KINDS and c.text.strip()
    ]
    return drafts[:MAX_CLAIMS]
