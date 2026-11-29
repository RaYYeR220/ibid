from dataclasses import dataclass
from typing import Literal


@dataclass
class Family:
    id: int
    slug: str
    name: str
    box_folder_id: str | None = None
    pinecone_ns: str | None = None
    public: bool = False
    label: str | None = None
    home_place: str | None = None


@dataclass
class Narrator:
    id: int
    family_id: int
    name: str
    relation: str | None = None
    phone_e164: str | None = None
    tz: str | None = None
    call_day: int | None = None
    call_hour: int | None = None
    voice_hint: str | None = None
    phone_verified_at: str | None = None


@dataclass
class Call:
    id: int
    narrator_id: int | None
    el_conversation_id: str | None
    direction: str
    status: str
    started_at: str | None = None
    ended_at: str | None = None
    transcript_path: str | None = None
    audio_path: str | None = None


@dataclass
class Story:
    id: int
    family_id: int
    title: str
    summary: str | None = None
    status: Literal["active", "private", "merged"] = "active"
    created_call_id: int | None = None
    merged_into: int | None = None


@dataclass
class Telling:
    id: int
    story_id: int
    text: str
    call_id: int | None = None
    narrator_id: int | None = None
    start_s: float | None = None
    end_s: float | None = None


@dataclass
class Claim:
    id: int
    story_id: int
    text: str
    telling_id: int | None = None
    kind: Literal["weather", "newspaper", "web", "place", "price"] | None = None
    when_text: str | None = None
    where_text: str | None = None
    route: str | None = None
    route_p: float | None = None
    status: str | None = None
    error: str | None = None


@dataclass
class Evidence:
    id: int
    claim_id: int
    source: str
    url: str | None = None
    title: str | None = None
    published: str | None = None
    excerpt: str | None = None
    image_path: str | None = None
    raw_json: str | None = None


@dataclass
class Footnote:
    id: int
    claim_id: int
    verdict: Literal["supports", "contradicts", "context"]
    text: str
    evidence_id: int | None = None
    p: float | None = None


@dataclass
class Decision:
    id: int
    kind: str
    action: Literal["auto", "ask", "skip", "hold"]
    subject_type: str | None = None
    subject_id: int | None = None
    request_json: str | None = None
    response_json: str | None = None
    p: float | None = None
    confidence: float | None = None
    created_at: str | None = None
