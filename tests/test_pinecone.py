import json

import httpx

import pytest
import respx

from ibid.gateway import GATEWAY_BASE, GatewayClient
from ibid.providers.pinecone import Pinecone, PineconeSetupError

B = f"{GATEWAY_BASE}/pinecone/pc1"


@pytest.fixture
async def pc():
    async with GatewayClient(ids={"pinecone": "pc1"}) as gw:
        yield Pinecone(gw, "ibid")


@respx.mock
async def test_pinecone_search_filter_and_rerank_body(pc: Pinecone) -> None:
    route = respx.post(f"{B}/indexes/ibid/records/namespaces/fam/search").respond(
        200, json={"result": {"hits": [{"_id": "a", "_score": 0.9, "fields": {"text": "hi"}}]}}
    )
    hits = await pc.search("fam", "the farm", top_k=3, filter={"family_id": {"$eq": "f1"}})
    req = route.calls[0].request
    assert req.headers["x-pinecone-api-version"] == "2025-04"
    body = json.loads(req.content)
    assert body["query"] == {
        "inputs": {"text": "the farm"},
        "top_k": 3,
        "filter": {"family_id": {"$eq": "f1"}},
    }
    assert body["rerank"] == {
        "model": "bge-reranker-v2-m3",
        "rank_fields": ["text"],
        "top_n": 3,
        "parameters": {"truncate": "END"},
    }
    assert "story_id" in body["fields"]
    assert hits[0].id == "a" and hits[0].score == 0.9 and hits[0].fields == {"text": "hi"}


@respx.mock
async def test_pinecone_search_without_rerank_or_filter(pc: Pinecone) -> None:
    route = respx.post(f"{B}/indexes/ibid/records/namespaces/fam/search").respond(
        200, json={"result": {"hits": []}}
    )
    assert await pc.search("fam", "x", rerank=False) == []
    body = json.loads(route.calls[0].request.content)
    assert "rerank" not in body and "filter" not in body["query"]


@respx.mock
async def test_pinecone_upsert_is_ndjson(pc: Pinecone) -> None:
    route = respx.post(f"{B}/indexes/ibid/records/namespaces/fam/upsert").respond(200, json={})
    await pc.upsert("fam", [{"_id": "1", "text": "a"}, {"_id": "2", "text": "b"}])
    req = route.calls[0].request
    assert req.headers["content-type"] == "application/x-ndjson"
    lines = req.content.decode().strip().split("\n")
    assert [json.loads(x)["_id"] for x in lines] == ["1", "2"]


@respx.mock
async def test_pinecone_ensure_index_creates_when_absent(pc: Pinecone) -> None:
    respx.get(f"{B}/indexes").respond(200, json={"indexes": [{"name": "other"}]})
    route = respx.post(f"{B}/indexes/create-for-model").respond(201, json={})
    await pc.ensure_index()
    body = json.loads(route.calls[0].request.content)
    assert body["embed"] == {"model": "llama-text-embed-v2", "field_map": {"text": "text"}}
    assert body["name"] == "ibid"


@respx.mock
async def test_pinecone_ensure_index_skips_when_present(pc: Pinecone) -> None:
    respx.get(f"{B}/indexes").respond(200, json={"indexes": [{"name": "ibid"}]})
    route = respx.post(f"{B}/indexes/create-for-model").respond(201, json={})
    await pc.ensure_index()
    assert not route.called


@respx.mock
async def test_pinecone_ensure_index_denied_raises_setup_error(pc: Pinecone) -> None:
    respx.get(f"{B}/indexes").respond(200, json={"indexes": []})
    respx.post(f"{B}/indexes/create-for-model").respond(403, json={"error": "nope"})
    with pytest.raises(PineconeSetupError) as ei:
        await pc.ensure_index()
    assert "llama-text-embed-v2" in str(ei.value) and "'ibid'" in str(ei.value)


@respx.mock
async def test_search_survives_one_gateway_502(pc: Pinecone, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ibid.gateway.RETRY_DELAYS", (0.0, 0.0))
    ok = httpx.Response(200, json={"result": {"hits": [{"_id": "a", "_score": 0.9, "fields": {}}]}})
    route = respx.post(f"{B}/indexes/ibid/records/namespaces/fam/search").mock(side_effect=[httpx.Response(502), ok])
    assert [h.id for h in await pc.search("fam", "the farm")] == ["a"]
    assert route.call_count == 2


@respx.mock
async def test_upsert_is_not_retried(pc: Pinecone, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ibid.gateway.RETRY_DELAYS", (0.0, 0.0))
    route = respx.post(f"{B}/indexes/ibid/records/namespaces/fam/upsert").mock(side_effect=[httpx.Response(502), httpx.Response(200)])
    with pytest.raises(Exception):
        await pc.upsert("fam", [{"_id": "a", "text": "x"}])
    assert route.call_count == 1
