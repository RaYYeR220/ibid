"""The Halloran demo family: persona sheets from demo/halloran.yaml, validated before anything is paid for."""

import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError

from ibid.familyfile import home_place

DEMO_DIR = Path(__file__).resolve().parent
PERSONA_FILE = DEMO_DIR / "halloran.yaml"
TRANSCRIPTS_DIR = DEMO_DIR / "transcripts"

# Facts every demo must carry somewhere in the persona sheets.
REQUIRED = (
    "Connie",
    "Diane",
    "104.1",
    "80.1",
    "47.2",
    "31.1",
    "Grange",
    "church picnic",
    "Stroudsburg",
    "Thanksgiving",
    "snowed in",
    "rain",
    "Dixie Avenue",
    "twenty-nine cents",
)
# Unsourced items that must never appear anywhere in the persona file.
BANNED = (
    "catfish",
    "newspaper",
    "scan",
    "clipping",
    "pocono record",
    "chronicling",
    "forty pounds",
)


# A fact the persona is shown must read as the narrator's own memory, never a third-person description.
THIRD_PERSON = re.compile(r"^(he|she|his|her|they|their)\b", re.IGNORECASE)


class PersonaError(ValueError):
    pass


class Fact(BaseModel):
    tag: Literal["real", "fictional", "derived"]
    source: str = Field(min_length=1)
    text: str = Field(min_length=1)
    tell: bool = True


class Narrator(BaseModel):
    key: str
    name: str
    relation: str
    born: int
    voice: str
    facts: list[Fact]
    topics: dict[str, str]


class FamilySpec(BaseModel):
    name: str
    slug: str
    public: bool
    label: str
    box_folder: str
    question: str
    home: Fact | None = None


class PlanStep(BaseModel):
    narrator: str
    topic: str
    file: str
    started_at: str


class Hallorans(BaseModel):
    family: FamilySpec
    plan: list[PlanStep]
    narrators: list[Narrator]

    def narrator(self, key: str) -> Narrator:
        for n in self.narrators:
            if n.key == key:
                return n
        raise PersonaError(f"no narrator {key!r} in the demo persona file")


def load(path: Path = PERSONA_FILE) -> Hallorans:
    """Read and validate the persona file. Raises PersonaError listing every problem."""
    raw = path.read_text(encoding="utf-8")
    problems = check_text(raw)
    try:
        doc: Any = yaml.safe_load(raw)
        sheet = Hallorans.model_validate(doc)
    except (yaml.YAMLError, ValidationError) as exc:
        raise PersonaError(f"{path.name}: {exc}") from exc
    problems += check_sheet(sheet)
    if problems:
        raise PersonaError("; ".join(problems))
    return sheet


def check_text(raw: str) -> list[str]:
    low = raw.lower()
    return [f"banned item {word!r}" for word in BANNED if word in low]


def check_sheet(sheet: Hallorans) -> list[str]:
    problems: list[str] = []
    if sheet.family.slug != "hallorans" or not sheet.family.public:
        problems.append("family must be slug 'hallorans' and public")
    if "fictional" not in sheet.family.label.lower():
        problems.append("family label must say fictional")
    home = sheet.family.home
    if home is not None and (home.tag != "fictional" or home_place(home.text) != home.text):
        problems.append("the family's home must be tagged fictional and be a town, e.g. 'Stroudsburg, Pennsylvania'")
    keys =[n.key for n in sheet.narrators]
    if len(set(keys)) != len(keys):
        problems.append("duplicate narrator keys")
    if {"walt", "june", "gene"} - set(keys):
        problems.append("walt, june and gene are required")
    everything = " ".join(f.text for n in sheet.narrators for f in n.facts)
    problems += [f"required fact {needle!r} missing" for needle in REQUIRED if needle not in everything]
    for n in sheet.narrators:
        if not n.facts or not any(f.tell for f in n.facts):
            problems.append(f"{n.key} has nothing to tell")
    for n in sheet.narrators:
        for f in n.facts:
            if f.tell and (THIRD_PERSON.match(f.text) or f.text.casefold().startswith(n.name.casefold() + " ")):
                problems.append(f"{n.key}: fact is not in the first person: {f.text[:40]!r}")
    for step in sheet.plan:
        owner = next((n for n in sheet.narrators if n.key == step.narrator), None)
        if owner is None or step.topic not in owner.topics:
            problems.append(f"plan step {step.file} names an unknown narrator or topic")
    return problems


def plan_step(sheet: Hallorans, narrator: str, topic: str) -> PlanStep | None:
    return next((s for s in sheet.plan if s.narrator == narrator and s.topic == topic), None)


def system_prompt(sheet: Hallorans, narrator: Narrator, topic: str) -> str:
    """What the simulated narrator is told. The topic hint goes here only, never to Ibid."""
    if topic not in narrator.topics:
        raise PersonaError(f"{narrator.key} has no topic {topic!r}")
    told = "\n".join(f"- {f.text}" for f in narrator.facts if f.tell)
    return (
        f"You are {narrator.name} Halloran, born {narrator.born}, {narrator.relation}. "
        "You are on the phone with Ibid, a friendly interviewer who asks you about your life.\n\n"
        f"How you talk: {narrator.voice}\n"
        "- Speak in the first person, the way people really talk on the phone: natural hesitations "
        "('well...', 'let's see', 'oh, I'd have to think'), short turns of one to four sentences, no lists.\n"
        "- Never break character. Never talk about these notes or about how this call was set up.\n"
        "- Say only what is in your memories below. Never invent a date, name, number, place or event that is "
        "not there. If Ibid asks for something you do not have, say you are not sure or do not remember.\n"
        "- You do not know any weather measurements, prices or record numbers. Speak from memory only.\n"
        "- Answer what Ibid just asked. Let the story come out a piece at a time; do not tell everything at once.\n\n"
        f"Your memories (notes, not lines to read):\n{told}\n\n"
        f"Today: {narrator.topics[topic]}"
    )
