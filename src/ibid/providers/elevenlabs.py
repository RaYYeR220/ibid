from dataclasses import dataclass, field
from typing import Any

from ibid.gateway import GatewayClient

PROVIDER = "elevenlabs"
AGENT_CREATE_PATH = "/v1/convai/agents/create"
AGENT_PATH = "/v1/convai/agents/{id}"
SIGNED_URL_PATH = "/v1/convai/conversation/get-signed-url"
OUTBOUND_CALL_PATH = "/v1/convai/twilio/outbound-call"
CONVERSATIONS_PATH = "/v1/convai/conversations"
CONVERSATION_PATH = "/v1/convai/conversations/{id}"
AUDIO_PATH = "/v1/convai/conversations/{id}/audio"
PHONE_NUMBERS_PATH = "/v1/convai/phone-numbers"
PHONE_NUMBER_PATH = "/v1/convai/phone-numbers/{id}"
SECRETS_PATH = "/v1/convai/secrets"
PAGE_SIZE = 100


class ElevenLabsCallFailed(Exception):
    pass


@dataclass(frozen=True)
class Turn:
    role: str
    text: str
    t_s: float


@dataclass(frozen=True)
class ConvSummary:
    id: str
    status: str
    start_unix: int


@dataclass(frozen=True)
class Conversation:
    id: str
    transcript: list[Turn] = field(default_factory=list)
    dynamic_vars: dict[str, Any] = field(default_factory=dict)
    caller: str | None = None
    status: str = ""
    start_unix: int | None = None
    direction: str | None = None


def _unix(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return int(value)


def _direction(value: Any) -> str | None:
    return value if value in ("inbound", "outbound") else None


class ElevenLabs:
    def __init__(self, gw: GatewayClient) -> None:
        self.gw = gw

    async def upsert_agent(self, cfg: dict[str, Any], agent_id: str | None) -> str:
        if agent_id is None:
            resp = await self.gw.request(PROVIDER, "POST", AGENT_CREATE_PATH, json=cfg)
            return str(resp.json()["agent_id"])
        await self.gw.request(PROVIDER, "PATCH", AGENT_PATH.format(id=agent_id), json=cfg)
        return agent_id

    async def signed_url(self, agent_id: str) -> str:
        resp = await self.gw.request(
            PROVIDER, "GET", SIGNED_URL_PATH, params={"agent_id": agent_id}
        )
        return str(resp.json()["signed_url"])

    async def outbound_call(
        self,
        agent_id: str,
        phone_number_id: str,
        to_e164: str,
        dynamic_vars: dict[str, Any],
    ) -> str | None:
        """The conversation id; None when ElevenLabs reports success without one (the call was placed).
        ElevenLabsCallFailed when ElevenLabs says it did not place the call."""
        resp = await self.gw.request(
            PROVIDER,
            "POST",
            OUTBOUND_CALL_PATH,
            json={
                "agent_id": agent_id,
                "agent_phone_number_id": phone_number_id,
                "to_number": to_e164,
                "conversation_initiation_client_data": {"dynamic_variables": dynamic_vars},
            },
        )
        body = resp.json()
        if body.get("success") is False:
            raise ElevenLabsCallFailed(str(body.get("message") or "outbound call was not started"))
        conv_id = body.get("conversation_id")
        return str(conv_id) if conv_id else None

    async def list_conversations(self, agent_id: str, since_unix: int) -> list[ConvSummary]:
        out: list[ConvSummary] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {
                "agent_id": agent_id,
                "call_start_after_unix": since_unix,
                "page_size": PAGE_SIZE,
            }
            if cursor:
                params["cursor"] = cursor
            resp = await self.gw.request(PROVIDER, "GET", CONVERSATIONS_PATH, params=params)
            body = resp.json()
            for c in body.get("conversations") or []:
                out.append(
                    ConvSummary(
                        id=str(c["conversation_id"]),
                        status=str(c.get("status", "")),
                        start_unix=int(c.get("start_time_unix_secs") or 0),
                    )
                )
            cursor = body.get("next_cursor")
            if not body.get("has_more") or not cursor:
                return out

    async def get_conversation(self, conv_id: str) -> Conversation:
        resp = await self.gw.request(PROVIDER, "GET", CONVERSATION_PATH.format(id=conv_id))
        body = resp.json()
        turns = [
            Turn(
                role=str(t.get("role", "")),
                text=str(t["message"]),
                t_s=float(t.get("time_in_call_secs") or 0),
            )
            for t in body.get("transcript") or []
            if t.get("message") is not None
        ]
        init = body.get("conversation_initiation_client_data") or {}
        metadata = body.get("metadata") or {}
        phone = metadata.get("phone_call") or {}
        return Conversation(
            id=str(body.get("conversation_id", conv_id)),
            transcript=turns,
            dynamic_vars=dict(init.get("dynamic_variables") or {}),
            caller=phone.get("external_number") or None,
            status=str(body.get("status", "")),
            start_unix=_unix(metadata.get("start_time_unix_secs")),
            direction=_direction(phone.get("direction")),
        )

    async def get_audio(self, conv_id: str) -> bytes:
        resp = await self.gw.request(PROVIDER, "GET", AUDIO_PATH.format(id=conv_id))
        return resp.content

    async def phone_numbers(self) -> list[dict[str, Any]]:
        resp = await self.gw.request(PROVIDER, "GET", PHONE_NUMBERS_PATH)
        data = resp.json()
        return list(data) if isinstance(data, list) else list(data.get("phone_numbers", []))

    async def assign_number(self, phone_number_id: str, agent_id: str) -> None:
        await self.gw.request(
            PROVIDER,
            "PATCH",
            PHONE_NUMBER_PATH.format(id=phone_number_id),
            json={"agent_id": agent_id},
        )

    async def create_secret(self, name: str, value: str) -> str:
        """A workspace secret agents can reference by id; the value never goes into an agent config."""
        resp = await self.gw.request(PROVIDER, "POST", SECRETS_PATH, json={"type": "new", "name": name, "value": value})
        return str(resp.json()["secret_id"])
