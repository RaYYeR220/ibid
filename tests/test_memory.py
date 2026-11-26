import pytest

from ibid.config import Thresholds
from ibid.models import Family
from ibid.pipeline import memory
from ibid.providers.pinecone import Hit
from tests.fakes import FakePinecone

TH = Thresholds()
FAMILY = Family(id=2, slug="ross", name="Ross", pinecone_ns="fam-2")


async def test_remember_upserts_record() -> None:
    pc = FakePinecone()
    await memory.remember(pc, FAMILY, "text", 7, 9, 3)
    ns, records = pc.upserts[0]
    assert ns == "fam-2"
    assert records == [
        {"_id": "telling-9", "text": "text", "story_id": 7, "telling_id": 9, "narrator_id": 3, "family_id": 2}
    ]


async def test_candidates_collapse_to_distinct_stories() -> None:
    hits = [
        Hit("telling-1", 0.6, {"story_id": 1}),
        Hit("telling-2", 0.9, {"story_id": 1}),
        Hit("telling-3", 0.5, {"story_id": 2}),
        Hit("telling-4", 0.2, {"story_id": 3}),
        Hit("telling-5", 0.8, {"story_id": 4}),
    ]
    pc = FakePinecone(hits)
    got = await memory.candidates(pc, FAMILY, "q", TH, exclude_story=4)
    assert [(c.story_id, c.score) for c in got] == [(1, 0.9), (2, 0.5)]
    assert pc.searches[0]["top_k"] == memory.FETCH_TELLINGS and pc.searches[0]["rerank"] is True


async def test_candidates_requires_namespace() -> None:
    with pytest.raises(ValueError):
        await memory.candidates(FakePinecone(), Family(id=1, slug="x", name="X"), "q", TH)


async def test_candidates_not_crowded_by_one_story() -> None:
    hits = [Hit(f"telling-{i}", 0.9 - i * 0.01, {"story_id": 1}) for i in range(6)]
    hits.append(Hit("telling-9", 0.5, {"story_id": 2}))
    got = await memory.candidates(FakePinecone(hits), FAMILY, "q", TH)
    assert [c.story_id for c in got] == [1, 2]


async def test_candidates_capped_to_configured_story_count() -> None:
    hits = [Hit(f"telling-{i}", 0.9 - i * 0.01, {"story_id": i}) for i in range(8)]
    got = await memory.candidates(FakePinecone(hits), FAMILY, "q", Thresholds(retell_candidate_stories=3))
    assert len(got) == 3
