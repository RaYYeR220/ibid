import json

import httpx
import pytest
import respx

from ibid.gateway import GATEWAY_BASE, GatewayClient
from ibid.providers.elevenlabs import ElevenLabs, ElevenLabsCallFailed, Turn

E = f"{GATEWAY_BASE}/elevenlabs/el1"


@pytest.fixture
async def el():
    async with GatewayClient(ids={"elevenlabs": "el1"}) as gw:
        yield ElevenLabs(gw)


@respx.mock
async def test_upsert_creates_then_patches(el: ElevenLabs) -> None:
    create = respx.post(f"{E}/v1/convai/agents/create").respond(200, json={"agent_id": "a1"})
    patch = respx.patch(f"{E}/v1/convai/agents/a1").respond(200, json={"agent_id": "a1"})
    assert await el.upsert_agent({"name": "x"}, None) == "a1"
    assert json.loads(create.calls[0].request.content) == {"name": "x"}
    assert await el.upsert_agent({"name": "y"}, "a1") == "a1"
    assert patch.called


@respx.mock
async def test_signed_url(el: ElevenLabs) -> None:
    route = respx.get(f"{E}/v1/convai/conversation/get-signed-url").respond(
        200, json={"signed_url": "wss://x"}
    )
    assert await el.signed_url("a1") == "wss://x"
    assert route.calls[0].request.url.params["agent_id"] == "a1"


@respx.mock
async def test_outbound_call_body(el: ElevenLabs) -> None:
    route = respx.post(f"{E}/v1/convai/twilio/outbound-call").respond(
        200, json={"success": True, "message": "ok", "conversation_id": "c9", "callSid": "s"}
    )
    cid = await el.outbound_call("a1", "pn1", "+15550001", {"name": "Nana"})
    assert cid == "c9"
    assert json.loads(route.calls[0].request.content) == {
        "agent_id": "a1",
        "agent_phone_number_id": "pn1",
        "to_number": "+15550001",
        "conversation_initiation_client_data": {"dynamic_variables": {"name": "Nana"}},
    }


@respx.mock
async def test_outbound_call_failure(el: ElevenLabs) -> None:
    body = {"success": False, "message": "busy", "conversation_id": None}
    respx.post(f"{E}/v1/convai/twilio/outbound-call").respond(200, json=body)
    with pytest.raises(ElevenLabsCallFailed):
        await el.outbound_call("a1", "pn1", "+15550001", {})


@respx.mock
async def test_outbound_call_success_without_conversation_id(el: ElevenLabs) -> None:
    body = {"success": True, "message": "ok", "conversation_id": None}
    respx.post(f"{E}/v1/convai/twilio/outbound-call").respond(200, json=body)
    assert await el.outbound_call("a1", "pn1", "+15550001", {}) is None


@respx.mock
async def test_list_conversations_paginates(el: ElevenLabs) -> None:
    def page(request: httpx.Request) -> httpx.Response:
        p = request.url.params
        assert p["agent_id"] == "a1" and p["call_start_after_unix"] == "100"
        if "cursor" not in p:
            return httpx.Response(
                200,
                json={
                    "conversations": [
                        {"conversation_id": "c1", "status": "done", "start_time_unix_secs": 150}
                    ],
                    "has_more": True,
                    "next_cursor": "n2",
                },
            )
        assert p["cursor"] == "n2"
        return httpx.Response(
            200,
            json={
                "conversations": [
                    {"conversation_id": "c2", "status": "processing", "start_time_unix_secs": 200}
                ],
                "has_more": False,
                "next_cursor": None,
            },
        )

    respx.get(f"{E}/v1/convai/conversations").mock(side_effect=page)
    got = await el.list_conversations("a1", 100)
    assert [(c.id, c.status, c.start_unix) for c in got] == [
        ("c1", "done", 150),
        ("c2", "processing", 200),
    ]


@respx.mock
async def test_get_conversation_maps_transcript(el: ElevenLabs) -> None:
    respx.get(f"{E}/v1/convai/conversations/c1").respond(
        200,
        json={
            "conversation_id": "c1",
            "status": "done",
            "transcript": [
                {"role": "agent", "message": "Hello", "time_in_call_secs": 0},
                {"role": "user", "message": None, "time_in_call_secs": 2},
                {"role": "user", "message": "Hi there", "time_in_call_secs": 4},
            ],
            "metadata": {
                "start_time_unix_secs": 1790000000,
                "phone_call": {"type": "twilio", "external_number": "+15550001", "direction": "outbound"},
            },
            "conversation_initiation_client_data": {"dynamic_variables": {"name": "Nana"}},
        },
    )
    conv = await el.get_conversation("c1")
    assert conv.transcript == [Turn("agent", "Hello", 0), Turn("user", "Hi there", 4)]
    assert conv.dynamic_vars == {"name": "Nana"}
    assert conv.caller == "+15550001" and conv.status == "done" and conv.id == "c1"
    assert conv.start_unix == 1790000000
    assert conv.direction == "outbound"


@respx.mock
async def test_get_conversation_without_phone(el: ElevenLabs) -> None:
    respx.get(f"{E}/v1/convai/conversations/c2").respond(
        200, json={"conversation_id": "c2", "status": "initiated", "transcript": []}
    )
    conv = await el.get_conversation("c2")
    assert conv.caller is None and conv.transcript == [] and conv.dynamic_vars == {}
    assert conv.start_unix is None and conv.direction is None


@respx.mock
async def test_audio_and_numbers(el: ElevenLabs) -> None:
    respx.get(f"{E}/v1/convai/conversations/c1/audio").respond(200, content=b"\x00mp3")
    respx.get(f"{E}/v1/convai/phone-numbers").respond(
        200, json=[{"phone_number_id": "pn1", "phone_number": "+1555"}]
    )
    assert await el.get_audio("c1") == b"\x00mp3"
    assert (await el.phone_numbers())[0]["phone_number_id"] == "pn1"


@respx.mock
async def test_assign_number_body(el: ElevenLabs) -> None:
    route = respx.patch(f"{E}/v1/convai/phone-numbers/pn1").respond(200, json={})
    await el.assign_number("pn1", "a1")
    assert json.loads(route.calls[0].request.content) == {"agent_id": "a1"}


@respx.mock
async def test_create_secret_returns_id(el: ElevenLabs) -> None:
    route = respx.post(f"{E}/v1/convai/secrets").respond(
        200, json={"type": "stored", "secret_id": "sec_1", "name": "IBID_LLM_SECRET"}
    )
    assert await el.create_secret("IBID_LLM_SECRET", "v4lue") == "sec_1"
    assert json.loads(route.calls[0].request.content) == {"type": "new", "name": "IBID_LLM_SECRET", "value": "v4lue"}
