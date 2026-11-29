import json
from collections.abc import AsyncIterator, Iterator
from typing import Any

from pydantic import TypeAdapter, ValidationError

from ibid.gateway import GatewayClient

PROVIDER = "ollama"
PATH = "/v1/chat/completions"


class LLMFormatError(Exception):
    def __init__(self, message: str, raw: str) -> None:
        super().__init__(message)
        self.raw = raw


def _json_candidates(text: str) -> Iterator[Any]:
    """Yield each complete top-level JSON object or array in text, in order."""
    decoder = json.JSONDecoder()
    i = 0
    while i < len(text):
        if text[i] in "{[":
            try:
                value, end = decoder.raw_decode(text, i)
            except ValueError:
                i += 1
                continue
            yield value
            i = end
        else:
            i += 1


class Ollama:
    def __init__(self, gw: GatewayClient, reasoning: dict[str, str] | None = None) -> None:
        self.gw = gw
        # reasoning_effort per model for streamed replies: the voice brain runs with "none", because a thinking
        # model streams its reasoning first and the caller hears nothing until the answer starts.
        self.reasoning = dict(reasoning or {})
        # What the model reported using since this client was made (the demo pilot reads it).
        self.usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}

    def _count(self, usage: Any) -> None:
        self.usage["calls"] += 1
        if isinstance(usage, dict):
            for key in ("prompt_tokens", "completion_tokens"):
                value = usage.get(key)
                if isinstance(value, int) and not isinstance(value, bool):
                    self.usage[key] += value

    async def stream_chat(
        self, messages: list[dict[str, Any]], model: str, tools: list[dict[str, Any]] | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        body: dict[str, Any] = {"model": model, "messages": messages, "stream": True}
        effort = self.reasoning.get(model)
        if effort:
            body["reasoning_effort"] = effort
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
                    chunk = json.loads(data)
                    if isinstance(chunk, dict) and chunk.get("usage"):
                        self._count(chunk["usage"])
                    yield chunk

    async def chat(self, messages: list[dict[str, Any]], model: str) -> str:
        resp = await self.gw.request(
            PROVIDER, "POST", PATH, json={"model": model, "messages": messages, "stream": False}
        )
        body = resp.json()
        self._count(body.get("usage"))
        content = body["choices"][0]["message"].get("content")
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
            error = "no JSON object or array found in reply"
            for candidate in _json_candidates(raw):
                try:
                    return adapter.validate_python(candidate)
                except ValidationError as exc:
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

