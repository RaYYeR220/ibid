import json

import httpx
import pytest
import respx

from ibid.gateway import GATEWAY_BASE, GatewayClient
from ibid.providers.apify import Apify, ApifyRunFailed

B = f"{GATEWAY_BASE}/apify/ap1"


async def no_sleep(_: float) -> None:
    return None


@pytest.fixture
async def apify():
    async with GatewayClient(ids={"apify": "ap1"}) as gw:
        yield Apify(gw, sleep=no_sleep)


def run_doc(status: str) -> dict:
    return {"data": {"id": "r1", "status": status, "defaultDatasetId": "d1"}}


@respx.mock
async def test_apify_polls_until_succeeded(apify: Apify) -> None:
    start = respx.post(f"{B}/v2/actors/apify~rag-web-browser/runs").respond(201, json=run_doc("READY"))
    poll = respx.get(f"{B}/v2/actor-runs/r1").mock(
        side_effect=[
            httpx.Response(200, json=run_doc("RUNNING")),
            httpx.Response(200, json=run_doc("RUNNING")),
            httpx.Response(200, json=run_doc("SUCCEEDED")),
        ]
    )
    items = respx.get(f"{B}/v2/datasets/d1/items").respond(200, json=[{"url": "u"}])
    out = await apify.run("apify/rag-web-browser", {"query": "x"})
    assert out == [{"url": "u"}]
    assert poll.call_count == 3
    assert json.loads(start.calls[0].request.content) == {"query": "x"}
    p = items.calls[0].request.url.params
    assert p["clean"] == "true" and p["format"] == "json"


@respx.mock
async def test_apify_failed_run_raises(apify: Apify) -> None:
    respx.post(f"{B}/v2/actors/a~b/runs").respond(201, json=run_doc("RUNNING"))
    respx.get(f"{B}/v2/actor-runs/r1").respond(200, json=run_doc("FAILED"))
    with pytest.raises(ApifyRunFailed) as ei:
        await apify.run("a/b", {})
    assert ei.value.status == "FAILED" and ei.value.run_id == "r1"


@respx.mock
async def test_apify_timeout_raises(apify: Apify) -> None:
    respx.post(f"{B}/v2/actors/a~b/runs").respond(201, json=run_doc("RUNNING"))
    respx.get(f"{B}/v2/actor-runs/r1").respond(200, json=run_doc("RUNNING"))
    with pytest.raises(ApifyRunFailed) as ei:
        await apify.run("a/b", {}, poll_s=3.0, max_wait_s=9.0)
    assert ei.value.status == "RUNNING"
