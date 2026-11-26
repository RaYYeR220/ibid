from dataclasses import dataclass

from ibid.models import Family
from ibid.providers.pinecone import Pinecone

TOP_K = 5
MIN_SCORE = 0.35


@dataclass(frozen=True)
class Candidate:
    story_id: int
    score: float


def _ns(family: Family) -> str:
    if not family.pinecone_ns:
        raise ValueError(f"family {family.slug} has no pinecone namespace")
    return family.pinecone_ns


async def remember(
    pinecone: Pinecone,
    family: Family,
    unit_text: str,
    story_id: int,
    telling_id: int,
    narrator_id: int,
) -> None:
    record = {
        "_id": f"telling-{telling_id}",
        "text": unit_text,
        "story_id": story_id,
        "telling_id": telling_id,
        "narrator_id": narrator_id,
        "family_id": family.id,
    }
    await pinecone.upsert(_ns(family), [record])


async def candidates(
    pinecone: Pinecone, family: Family, text: str, exclude_story: int | None = None
) -> list[Candidate]:
    hits = await pinecone.search(_ns(family), text, top_k=TOP_K, rerank=True)
    best: dict[int, float] = {}
    for h in hits:
        raw = h.fields.get("story_id")
        if raw is None or h.score < MIN_SCORE:
            continue
        sid = int(raw)
        if sid == exclude_story:
            continue
        best[sid] = max(best.get(sid, h.score), h.score)
    return [Candidate(s, sc) for s, sc in sorted(best.items(), key=lambda kv: -kv[1])]
