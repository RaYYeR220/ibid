from dataclasses import dataclass

from pydantic import BaseModel

from ibid.models import Narrator
from ibid.providers.elevenlabs import Turn
from ibid.providers.ollama import Ollama

MIN_WORDS = 25

INSTRUCTION = (
    "Split this interview transcript into story units. A story unit is one real-life episode "
    "told by the narrator. The text of a unit is the narrator's own words for that episode, "
    "joined in order; light cleanup of fillers is allowed, never add content that was not said. "
    "Lines marked INTERVIEWER are context only: do not include them in unit text. "
    "Give each unit a short title and the start and end time in seconds of the lines it covers. "
    "Skip small talk and interviewer-only chatter."
)


class StoryUnitOut(BaseModel):
    title: str
    text: str
    start_s: float
    end_s: float


@dataclass(frozen=True)
class StoryUnit:
    title: str
    text: str
    start_s: float
    end_s: float


def _is_narrator(turn: Turn) -> bool:
    return turn.role == "user"


def _render(transcript: list[Turn], narrator: Narrator) -> str:
    lines = []
    for t in transcript:
        who = f"NARRATOR ({narrator.name})" if _is_narrator(t) else "INTERVIEWER"
        lines.append(f"[{t.t_s:.1f}s] {who}: {t.text}")
    return "\n".join(lines)


async def split(
    ollama: Ollama, model: str, transcript: list[Turn], narrator: Narrator
) -> list[StoryUnit]:
    if not any(_is_narrator(t) and t.text.strip() for t in transcript):
        return []
    messages = [
        {"role": "system", "content": INSTRUCTION},
        {"role": "user", "content": _render(transcript, narrator)},
    ]
    out = await ollama.chat_json(messages, model, list[StoryUnitOut])
    units: list[StoryUnit] = []
    for u in out:
        spoken = [
            t.text.strip()
            for t in transcript
            if _is_narrator(t) and t.text.strip() and u.start_s <= t.t_s <= u.end_s
        ]
        text = " ".join(spoken)
        if len(text.split()) >= MIN_WORDS:
            units.append(StoryUnit(u.title.strip(), text, u.start_s, u.end_s))
    return units
