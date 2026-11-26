import json
from collections.abc import AsyncIterator
from typing import Any

from pydantic import TypeAdapter, ValidationError

from ibid.gateway import GatewayClient

PROVIDER = "ollama"
PATH = "/v1/chat/completions"


class LLMFormatError(Exception):
    def __init__(self, message: str, raw: str) -> None:
        super().__init__(message)
        self.raw = raw


def _first_json(text: str) -> Any:
    """Return the first complete JSON object or array found in text."""
    decoder = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch in "{[":
            try:
                value, _ = decoder.raw_decode(text, i)
            except ValueError:
                continue
            return value
    raise ValueError("no JSON object or array found in reply")


class Ollama:
    def __init__(self, gw: GatewayClient) -> None:
        self.gw = gw

    async def stream_chat(
        self, messages: list[dict[str, Any]], model: str, tools: list[dict[str, Any]] | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        body: dict[str, Any] = {"model": model, "messages": messages, "stream": True}
        if tools:
            body["tools"] = tools
        async with self.gw.stream(PROVIDER, "POST", PATH, body) as resp:
            async for line in resp.aiter_lines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    return
                if data:
                    yield json.loads(data)

    async def chat(self, messages: list[dict[str, Any]], model: str) -> str:
        resp = await self.gw.request(
            PROVIDER, "POST", PATH, json={"model": model, "messages": messages, "stream": False}
        )
        content = resp.json()["choices"][0]["message"].get("content")
        return content or ""

    async def chat_json[T](
        self, messages: list[dict[str, Any]], model: str, schema: type[T]
    ) -> T:
        adapter: TypeAdapter[T] = TypeAdapter(schema)
        json_schema = json.dumps(adapter.json_schema(), separators=(",", ":"))
        convo = [
            *messages,
            {
                "role": "user",
                "content": "Reply with JSON only, no prose and no code fences, "
                f"matching this JSON schema: {json_schema}",
            },
        ]
        raw = ""
        for attempt in range(2):
            raw = await self.chat(convo, model)
            try:
                return adapter.validate_python(_first_json(raw))
            except (ValueError, ValidationError) as exc:
                error = str(exc)
            if attempt == 0:
                convo = [
                    *convo,
                    {"role": "assistant", "content": raw},
                    {
                        "role": "user",
                        "content": f"That reply was not valid: {error}\n"
                        "Reply again with corrected JSON only.",
                    },
                ]
        raise LLMFormatError(f"model reply did not match schema: {error}", raw)

