import asyncio
import json

import httpx

from ibid import sprite
from ibid.sprite import CheckpointInfo, KeepAwake

MISSING = "/definitely/not/a/socket"


async def test_sprite_noop_without_socket() -> None:
    assert await sprite.checkpoint("c", socket_path=MISSING) is None
    assert await sprite.list_checkpoints(socket_path=MISSING) == []
    async with KeepAwake("job", socket_path=MISSING) as ka:
        assert ka.name == "job"


async def test_checkpoint_parses_last_ndjson_line() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        text = '{"type":"info","data":"saving"}\n{"type":"complete","version":"v7"}\n\n'
        return httpx.Response(200, text=text)

    got = await sprite.checkpoint("before ingest", transport=httpx.MockTransport(handler))
    assert got == "v7"
    assert seen[0].url.path == "/v1/checkpoint"
    assert json.loads(seen[0].content) == {"comment": "before ingest"}


async def test_checkpoint_error_returns_none() -> None:
    transport = httpx.MockTransport(lambda r: httpx.Response(500, text="boom"))
    assert await sprite.checkpoint("x", transport=transport) is None


async def test_list_checkpoints_accepts_both_shapes() -> None:
    item = {"id": "v1", "created_at": "2026-11-26T00:00:00Z", "comment": "c"}
    for payload in ([item], {"checkpoints": [item]}):
        transport = httpx.MockTransport(lambda r, p=payload: httpx.Response(200, json=p))
        got = await sprite.list_checkpoints(transport=transport)
        assert got == [CheckpointInfo("v1", "2026-11-26T00:00:00Z", "c")]


async def test_keepawake_creates_renews_deletes() -> None:
    calls: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, body))
        return httpx.Response(200, json={})

    gate = asyncio.Event()
    ticks = 0

    async def fake_sleep(seconds: float) -> None:
        nonlocal ticks
        ticks += 1
        if ticks > 1:
            await gate.wait()

    ka = KeepAwake(
        "ingest", expire_s=120, renew_s=30, transport=httpx.MockTransport(handler), sleep=fake_sleep
    )
    async with ka:
        for _ in range(5):
            await asyncio.sleep(0)
    assert calls[0] == ("POST", "/v1/tasks", {"name": "ingest", "expire": 120})
    assert ("PUT", "/v1/tasks/ingest", {"expire": 120}) in calls
    assert calls[-1][:2] == ("DELETE", "/v1/tasks/ingest")


async def test_keepawake_swallows_socket_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    async def fake_sleep(seconds: float) -> None:
        await asyncio.sleep(0)

    async with KeepAwake("x", transport=httpx.MockTransport(handler), sleep=fake_sleep):
        await asyncio.sleep(0)


async def test_keepawake_body_exception_still_deletes_and_stops_renewer() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        return httpx.Response(200, json={})

    async def fake_sleep(seconds: float) -> None:
        await asyncio.sleep(0)

    ka = KeepAwake("job", transport=httpx.MockTransport(handler), sleep=fake_sleep)
    try:
        async with ka:
            await asyncio.sleep(0)
            raise RuntimeError("body failed")
    except RuntimeError as exc:
        assert str(exc) == "body failed"
    else:
        raise AssertionError("exception was swallowed")
    assert calls[-1] == "DELETE"
    assert ka._renewer is not None and ka._renewer.done()
    assert ka._client is not None and ka._client.is_closed


async def test_keepawake_renewer_survives_unexpected_error() -> None:
    puts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal puts
        if request.method == "PUT":
            puts += 1
            if puts == 1:
                raise ValueError("not an http error")
        return httpx.Response(200, json={})

    async def fake_sleep(seconds: float) -> None:
        await asyncio.sleep(0)

    async with KeepAwake("job", transport=httpx.MockTransport(handler), sleep=fake_sleep) as ka:
        for _ in range(20):
            await asyncio.sleep(0)
        assert ka._renewer is not None and not ka._renewer.done()
    assert puts >= 2
