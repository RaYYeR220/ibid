import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

log = logging.getLogger(__name__)

SOCKET_PATH = "/.sprite/api.sock"
BASE_URL = "http://sprite"
CHECKPOINT_PATH = "/v1/checkpoint"
CHECKPOINTS_PATH = "/v1/checkpoints"
TASKS_PATH = "/v1/tasks"
TASK_PATH = "/v1/tasks/{name}"
ID_KEYS = ("id", "version", "checkpoint_id")


@dataclass(frozen=True)
class CheckpointInfo:
    id: str
    created_at: str | None
    comment: str | None


def _client(
    socket_path: str, transport: httpx.AsyncBaseTransport | None
) -> httpx.AsyncClient | None:
    if transport is None:
        if not os.path.exists(socket_path):
            return None
        transport = httpx.AsyncHTTPTransport(uds=socket_path)
    return httpx.AsyncClient(transport=transport, base_url=BASE_URL, timeout=30.0)


def _last_json(text: str) -> Any:
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            return json.loads(line)
        except ValueError:
            continue
    return None


async def checkpoint(
    comment: str,
    *,
    socket_path: str = SOCKET_PATH,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str | None:
    client = _client(socket_path, transport)
    if client is None:
        return None
    try:
        async with client:
            resp = await client.post(CHECKPOINT_PATH, json={"comment": comment})
            resp.raise_for_status()
    except httpx.HTTPError as exc:
        log.warning("sprite checkpoint failed: %s", type(exc).__name__)
        return None
    last = _last_json(resp.text)
    if isinstance(last, dict):
        for key in ID_KEYS:
            if last.get(key) is not None:
                return str(last[key])
    return None


async def list_checkpoints(
    *,
    socket_path: str = SOCKET_PATH,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[CheckpointInfo]:
    client = _client(socket_path, transport)
    if client is None:
        return []
    try:
        async with client:
            resp = await client.get(CHECKPOINTS_PATH)
            resp.raise_for_status()
            data = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("sprite list_checkpoints failed: %s", type(exc).__name__)
        return []
    items = data.get("checkpoints", []) if isinstance(data, dict) else data
    out: list[CheckpointInfo] = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        cid = next((it[k] for k in ID_KEYS if it.get(k) is not None), None)
        if cid is None:
            continue
        out.append(CheckpointInfo(str(cid), it.get("created_at"), it.get("comment")))
    return out


class KeepAwake:
    def __init__(
        self,
        name: str,
        expire_s: int = 300,
        renew_s: float = 60,
        *,
        socket_path: str = SOCKET_PATH,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.name = name
        self.expire_s = expire_s
        self.renew_s = renew_s
        self._socket_path = socket_path
        self._transport = transport
        self._sleep = sleep
        self._client: httpx.AsyncClient | None = None
        self._renewer: asyncio.Task[None] | None = None

    async def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> None:
        assert self._client is not None
        try:
            resp = await self._client.request(method, path, json=body)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            log.warning("sprite keep-awake %s failed: %s", method, type(exc).__name__)

    async def _renew_loop(self) -> None:
        path = TASK_PATH.format(name=self.name)
        while True:
            await self._sleep(self.renew_s)
            try:
                await self._call("PUT", path, {"expire": self.expire_s})
            except Exception as exc:
                log.warning("sprite keep-awake renew failed: %s", type(exc).__name__)

    async def __aenter__(self) -> "KeepAwake":
        self._client = _client(self._socket_path, self._transport)
        if self._client is None:
            return self
        try:
            await self._call("POST", TASKS_PATH, {"name": self.name, "expire": self.expire_s})
            self._renewer = asyncio.create_task(self._renew_loop())
        except BaseException:
            await self._client.aclose()
            raise
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._client is None:
            return
        try:
            if self._renewer is not None:
                self._renewer.cancel()
                try:
                    await self._renewer
                except asyncio.CancelledError:
                    if not self._renewer.cancelled():
                        raise
            await self._call("DELETE", TASK_PATH.format(name=self.name))
        finally:
            await self._client.aclose()
