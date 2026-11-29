import json
import sqlite3

import httpx
import pytest
import respx
from pydantic import BaseModel

from ibid.gateway import GATEWAY_BASE, GatewayClient
from ibid.providers.ollama import LLMFormatError, Ollama

URL = f"{GATEWAY_BASE}/ollama/oc1/v1/chat/completions"


class Out(BaseModel):
    a: int


def completion(text: str) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": text, "reasoning": "hmm"}}]}


@pytest.fixture
async def ollama(conn: sqlite3.Connection):
    async with GatewayClient(conn=conn, ids={"ollama": "oc1"}) as gw:
        yield Ollama(gw)


@respx.mock
async def test_chat_returns_content_and_sends_no_stream(ollama: Ollama) -> None:
    route = respx.post(URL).respond(200, json=completion("hello"))
    assert await ollama.chat([{"role": "user", "content": "hi"}], "m1") == "hello"
    body = json.loads(route.calls[0].request.content)
    assert body["stream"] is False
    assert body["model"] == "m1"


@respx.mock
async def test_chat_json_extracts_fenced_json(ollama: Ollama) -> None:
    fenced = 'Sure:\n```json\n{"a":1}\n```\nDone'
    route = respx.post(URL).respond(200, json=completion(fenced))
    out = await ollama.chat_json([{"role": "user", "content": "x"}], "m1", Out)
    assert out == Out(a=1)
    body = json.loads(route.calls[0].request.content)
    assert "response_format" not in body
    assert '"a"' in body["messages"][-1]["content"]


@respx.mock
async def test_chat_json_retries_once_then_raises(ollama: Ollama) -> None:
    route = respx.post(URL).mock(
        side_effect=[
            httpx.Response(200, json=completion("not json")),
            httpx.Response(200, json=completion('{"a":"x"}')),
        ]
    )
    with pytest.raises(LLMFormatError) as ei:
        await ollama.chat_json([{"role": "user", "content": "x"}], "m1", Out)
    assert route.call_count == 2
    assert ei.value.raw == '{"a":"x"}'
    second = json.loads(route.calls[1].request.content)["messages"]
    assert second[-2] == {"role": "assistant", "content": "not json"}
    assert second[-1]["role"] == "user"


@respx.mock
async def test_chat_json_recovers_on_retry(ollama: Ollama) -> None:
    respx.post(URL).mock(
        side_effect=[
            httpx.Response(200, json=completion("nope")),
            httpx.Response(200, json=completion('{"a": 2}')),
        ]
    )
    assert (await ollama.chat_json([], "m1", Out)).a == 2


@respx.mock
async def test_chat_json_handles_braces_in_strings(ollama: Ollama) -> None:
    class S(BaseModel):
        s: str

    respx.post(URL).respond(200, json=completion('pre {"s": "a}b"} post {"s": "z"}'))
    assert (await ollama.chat_json([], "m1", S)).s == "a}b"


@respx.mock
async def test_stream_chat_yields_chunks(ollama: Ollama) -> None:
    sse = (
        'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"b"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"c"}}]}\n\n'
        "data: [DONE]\n\n"
    )
    route = respx.post(URL).respond(200, content=sse, headers={"content-type": "text/event-stream"})
    chunks = [c async for c in ollama.stream_chat([{"role": "user", "content": "x"}], "m1")]
    assert [c["choices"][0]["delta"]["content"] for c in chunks] == ["a", "b", "c"]
    assert json.loads(route.calls[0].request.content)["stream"] is True


@respx.mock
async def test_chat_json_skips_invalid_leading_fragment(ollama: Ollama) -> None:
    route = respx.post(URL).respond(200, json=completion('see [1]: {"a":1}'))
    assert (await ollama.chat_json([], "m1", Out)).a == 1
    assert route.call_count == 1


@respx.mock
async def test_chat_json_skips_empty_object_prefix(ollama: Ollama) -> None:
    route = respx.post(URL).respond(200, json=completion('{} then {"a":2}'))
    assert (await ollama.chat_json([], "m1", Out)).a == 2
    assert route.call_count == 1


@respx.mock
async def test_stream_chat_turns_reasoning_down_only_for_the_models_it_is_told(conn: sqlite3.Connection) -> None:
    sse = 'data: {"choices":[{"delta":{"content":"a"}}]}\n\ndata: [DONE]\n\n'
    route = respx.post(URL).respond(200, content=sse, headers={"content-type": "text/event-stream"})
    async with GatewayClient(conn=conn, ids={"ollama": "oc1"}) as gw:
        ollama = Ollama(gw, reasoning={"brain-m": "none"})
        [c async for c in ollama.stream_chat([], "brain-m")]
        [c async for c in ollama.stream_chat([], "other-m")]
    assert json.loads(route.calls[0].request.content)["reasoning_effort"] == "none"
    assert "reasoning_effort" not in json.loads(route.calls[1].request.content)


def test_ctx_turns_reasoning_down_for_the_voice_brain() -> None:
    from ibid.config import Settings

    assert Settings().models.brain_reasoning == "none"
