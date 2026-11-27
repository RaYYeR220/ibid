import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from ibid import calltoken, server
from ibid.context import Ctx
from ibid.routes import live
from ibid.voice import brain
from ibid.voice.broadcast import Broadcaster, TooManySubscribers, broadcaster
from tests.fakes import FakeOllama, call_token, content_chunk

REF = "a" * 64


@pytest.fixture(autouse=True)
def fresh_broadcaster() -> None:
    broadcaster.clear()
    yield
    broadcaster.clear()


@pytest.fixture
async def app(ctx: Ctx) -> AsyncIterator[Any]:
    app = server.create_app(ctx)
    yield app
    if ctx.writer is not None:
        ctx.writer.close()


async def fetch(app: Any, path: str) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        return await c.get(path)


async def test_live_sse_requires_valid_ref_and_heartbeats(app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    for bad in ("", "?ref=abc", "?ref=" + "g" * 64, "?ref=" + "a" * 63):
        assert (await fetch(app, "/api/calls/live" + bad)).status_code == 400
    monkeypatch.setattr(live, "HEARTBEAT_S", 0.05)
    monkeypatch.setattr(live, "MAX_OPEN_S", 0.3)
    broadcaster.register(REF)
    resp = await fetch(app, f"/api/calls/live?ref={REF}")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.text.count(": heartbeat") >= 2
    assert "event: end" in resp.text


async def test_live_sse_replays_published_events(app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live, "HEARTBEAT_S", 0.05)
    monkeypatch.setattr(live, "MAX_OPEN_S", 0.3)
    broadcaster.register(REF)
    live.broadcaster.publish(REF, {"type": "turn", "role": "user", "text": "hello there"})
    resp = await fetch(app, f"/api/calls/live?ref={REF}")
    assert "event: turn" in resp.text and "hello there" in resp.text


def test_broadcaster_replay_and_bounds() -> None:
    b = Broadcaster(replay=3, max_refs=2)
    b.register("r1")
    for i in range(5):
        b.publish("r1", {"type": "turn", "n": i})
    assert [e["n"] for e in b.history("r1")] == [2, 3, 4]
    b.register("r2")
    b.register("r3")
    assert b.history("r1") == []


async def test_subscriber_receives_until_unsubscribed() -> None:
    b = Broadcaster()
    b.register("r")
    sub = b.subscribe("r")
    b.publish("r", {"type": "steer", "x": 1})
    assert await asyncio.wait_for(sub.get(), 1) == {"type": "steer", "x": 1}
    b.unsubscribe("r", sub)
    b.publish("r", {"type": "turn"})
    assert sub.empty()


async def test_brain_publishes_guest_turns_only(ctx: Ctx, halloran: dict[str, int], monkeypatch: pytest.MonkeyPatch) -> None:
    ctx.conn.execute(
        "INSERT INTO families(id, slug, name, pinecone_ns, public) VALUES(2, 'guestbook', 'G', 'guestbook', 1)"
    )
    server.prepare(ctx)
    gtoken = calltoken.issue_guest(calltoken.derive_key(ctx.secrets.init), int(ctx.clock().timestamp()))
    ntoken = call_token(ctx, 1)
    broadcaster.register(calltoken.ref(gtoken))
    broadcaster.register(calltoken.ref(ntoken))
    seen: list[tuple[str, dict[str, Any]]] = []
    real = brain.broadcaster.publish

    def spy(ref: str, event: dict[str, Any]) -> None:
        seen.append((ref, event))
        real(ref, event)

    monkeypatch.setattr(brain.broadcaster, "publish", spy)
    try:
        for token in (gtoken, ntoken):
            fake = FakeOllama()
            fake.queue(content_chunk("Hi"))
            ctx.ollama = fake  # type: ignore[assignment]
            req = brain.ChatRequest(
                messages=[
                    {"role": "system", "content": f"prompt [[ibid_call={token}]]"},
                    {"role": "user", "content": "I remember pie"},
                ]
            )
            _ = [c async for c in brain.reply(ctx, req)]
            await brain.drain(ctx)
    finally:
        if ctx.writer is not None:
            ctx.writer.close()
    assert {r for r, _ in seen} == {calltoken.ref(gtoken)}
    roles = [e.get("role") for _, e in seen if e["type"] == "turn"]
    assert "user" in roles and "assistant" in roles


async def test_live_rejects_unregistered_ref(app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    assert (await fetch(app, f"/api/calls/live?ref={REF}")).status_code == 404
    monkeypatch.setattr(live, "MAX_OPEN_S", 0.1)
    broadcaster.register(REF)
    assert (await fetch(app, f"/api/calls/live?ref={REF}")).status_code == 200


def test_registration_expires() -> None:
    now = [100.0]
    b = Broadcaster(clock=lambda: now[0], register_ttl_s=60)
    b.register("r")
    assert b.is_registered("r")
    now[0] = 161.0
    assert not b.is_registered("r")
    b.publish("r", {"type": "turn"})
    assert b.history("r") == []


def test_broadcaster_subscriber_caps() -> None:
    b = Broadcaster(max_subs=3, per_ref=2)
    for r in ("a", "b"):
        b.register(r)
    b.subscribe("a")
    b.subscribe("a")
    with pytest.raises(TooManySubscribers):
        b.subscribe("a")
    b.subscribe("b")
    with pytest.raises(TooManySubscribers):
        b.subscribe("b")


async def test_live_subscriber_caps(app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(broadcaster, "per_ref", 1)
    broadcaster.register(REF)
    held = broadcaster.subscribe(REF)
    assert (await fetch(app, f"/api/calls/live?ref={REF}")).status_code == 429
    broadcaster.unsubscribe(REF, held)


def test_publish_queue_full_does_not_raise() -> None:
    b = Broadcaster(queue_size=1)
    b.register("r")
    sub = b.subscribe("r")
    b.publish("r", {"type": "turn", "n": 1})
    b.publish("r", {"type": "turn", "n": 2})
    assert sub.qsize() == 1
    assert [e["n"] for e in b.history("r")] == [1, 2]


async def test_session_registers_the_guest_ref(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    from ibid import db
    from ibid.voice import calls

    ctx.conn.execute(
        "INSERT INTO families(id, slug, name, pinecone_ns, public) VALUES(2, 'guestbook', 'G', 'guestbook', 1)"
    )
    db.kv_set(ctx.conn, calls.AGENT_KEY, "agent_1")
    app = server.create_app(ctx)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            body = (await c.get("/api/call/session")).json()
    finally:
        if ctx.writer is not None:
            ctx.writer.close()
    token = body["dynamic_variables"]["ibid_call"]
    assert broadcaster.is_registered(calltoken.ref(token))
    assert body.get("call_ref") == calltoken.ref(token)
