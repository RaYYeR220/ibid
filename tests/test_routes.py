import json
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from ibid import calltoken, db, jobs, server, worker
from ibid.context import Ctx
from ibid.gateway import GatewayUpstreamError
from ibid.voice import agentcfg, calls
from tests.fakes import TEST_SECRETS, FakeClock

SUNDAY_16Z = datetime(2026, 11, 29, 16, 0, tzinfo=UTC)
WALT = "+15705550101"
SPRITE = "https://ibid-abc.sprites.app"


def bearer(secret: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}"}


WAKE = bearer(TEST_SECRETS.wake)
ADMIN = bearer(TEST_SECRETS.admin)
WEBHOOK_SECRET = calltoken.derive_key(TEST_SECRETS.init, calltoken.WEBHOOK_LABEL)
INIT = bearer(WEBHOOK_SECRET)


class RouteClient(httpx.AsyncClient):
    ctx: Ctx
    app: Any


@pytest.fixture
async def client(ctx: Ctx, clock: FakeClock) -> AsyncIterator[RouteClient]:
    clock.now = SUNDAY_16Z
    app = server.create_app(ctx)
    try:
        async with RouteClient(transport=httpx.ASGITransport(app=app), base_url="http://ibid.test") as c:
            c.ctx = ctx
            c.app = app
            yield c
    finally:
        if ctx.writer is not None:
            ctx.writer.close()


def schedule_walt(conn: sqlite3.Connection) -> None:
    conn.execute("UPDATE narrators SET tz='America/New_York', call_day=6, call_hour=11 WHERE id=1")


def add_public_family(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO families(id, slug, name, box_folder_id, pinecone_ns, public) "
        "VALUES(2, 'guestbook', 'Guestbook', NULL, 'guestbook', 1)"
    )


def jobs_by_kind(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in conn.execute("SELECT kind, status FROM jobs ORDER BY id")]


# /hooks/wake


async def test_wake_requires_secret(client: RouteClient, halloran: dict[str, int]) -> None:
    for headers in ({}, bearer("nope"), ADMIN, bearer(TEST_SECRETS.init), {"Authorization": TEST_SECRETS.wake}):
        resp = await client.post("/hooks/wake", headers=headers)
        assert resp.status_code == 401
    assert jobs_by_kind(client.ctx.conn) == []
    assert (await client.get("/hooks/wake", headers=WAKE)).status_code == 405
    assert (await client.post("/hooks/wake", headers=WAKE)).status_code == 202


async def test_wake_places_call_and_enqueues_jobs(client: RouteClient, halloran: dict[str, int]) -> None:
    ctx = client.ctx
    schedule_walt(ctx.conn)
    db.kv_set(ctx.conn, calls.AGENT_KEY, "agent_1")
    db.kv_set(ctx.conn, calls.PHONE_NUMBER_KEY, "pn_1")

    resp = await client.post("/hooks/wake", headers=WAKE)

    assert resp.status_code == 202
    assert resp.json() == {"outbound": 1, "boxsync": 1, "poll": True}
    assert jobs_by_kind(ctx.conn) == [
        (jobs.POLL, "queued"), (jobs.BOXSYNC, "queued"), (jobs.OUTBOUND, "queued"),
    ]

    async def skip(ctx: Ctx, payload: dict[str, Any]) -> None:
        return None

    handlers = {**worker.HANDLERS, jobs.POLL: skip, jobs.BOXSYNC: skip}
    while await worker.step(ctx, handlers):
        pass

    [call] = ctx.elevenlabs.outbound
    assert call["to"] == WALT and call["vars"]["verify_name"] == "1"
    again = await client.post("/hooks/wake", headers=WAKE)
    assert again.json()["outbound"] == 0


async def test_wake_never_runs_jobs_inline(client: RouteClient, halloran: dict[str, int]) -> None:
    ctx = client.ctx
    schedule_walt(ctx.conn)
    db.kv_set(ctx.conn, calls.AGENT_KEY, "agent_1")
    db.kv_set(ctx.conn, calls.PHONE_NUMBER_KEY, "pn_1")

    resp = await client.post("/hooks/wake", headers=WAKE)

    assert resp.status_code == 202
    assert ctx.elevenlabs.outbound == [] and ctx.elevenlabs.listed == [] and ctx.elevenlabs.fetched == []
    assert ctx.box.uploads == [] and ctx.box.downloads == []
    assert ctx.jev.calls == [] and ctx.ollama.calls == []
    assert {status for _, status in jobs_by_kind(ctx.conn)} == {"queued"}


# /hooks/el-init


async def init(client: RouteClient, caller: str | None, headers: dict[str, str] = INIT) -> httpx.Response:
    body: dict[str, Any] = {"agent_id": "agent_1", "called_number": "+15550000000", "call_sid": "CA123"}
    if caller is not None:
        body["caller_id"] = caller
    return await client.post("/hooks/el-init", json=body, headers=headers)


def table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("narrators", "calls", "kv", "jobs")}


async def test_init_known_verified_caller_returns_narrator_vars(client: RouteClient, halloran: dict[str, int]) -> None:
    ctx = client.ctx
    ctx.conn.execute("UPDATE narrators SET phone_verified_at='2026-11-01T16:00:00Z' WHERE id=1")
    ctx.conn.execute("INSERT INTO stories(id, family_id, title, status) VALUES(20, 1, 'The barn dance', 'active')")
    ctx.conn.execute("INSERT INTO stories(id, family_id, title, status) VALUES(21, 1, 'The hospital', 'private')")
    ctx.conn.execute("INSERT INTO tellings(id, story_id, narrator_id, text) VALUES(30, 20, 1, 'barn')")
    ctx.conn.execute("INSERT INTO tellings(id, story_id, narrator_id, text) VALUES(31, 21, 1, 'hospital')")
    before = table_counts(ctx.conn)

    resp = await init(client, "+1 (570) 555-0101")

    assert resp.status_code == 200
    body = resp.json()
    assert body["type"] == "conversation_initiation_client_data"
    got = body["dynamic_variables"]
    assert set(got) == set(agentcfg.PLACEHOLDERS)
    key = calltoken.derive_key(TEST_SECRETS.init)
    assert calltoken.verify(key, got["ibid_call"], int(SUNDAY_16Z.timestamp())) == 1
    assert calltoken.read(key, got["ibid_call"]).expires == int(SUNDAY_16Z.timestamp()) + 2 * 3600
    assert (got["narrator_name"], got["family_name"], got["verify_name"]) == ("Walt", "Halloran", "0")
    assert got["last_topic"] == "The barn dance"
    assert got["opening"].startswith("Hi Walt")
    assert table_counts(ctx.conn) == before
    assert ctx.elevenlabs.signed == [] and ctx.elevenlabs.outbound == []


def assert_guest(got: dict[str, Any]) -> None:
    key = calltoken.derive_key(TEST_SECRETS.init)
    now = int(SUNDAY_16Z.timestamp())
    assert calltoken.verify_guest(key, got["ibid_call"], now) is not None
    assert calltoken.verify(key, got["ibid_call"], now) is None
    assert (got["narrator_name"], got["family_name"], got["verify_name"]) == ("there", "", "0")
    assert got["opening"] == agentcfg.GUEST_FIRST_MESSAGE
    assert set(got) == set(agentcfg.PLACEHOLDERS)


async def test_init_unknown_caller_is_guest_token(client: RouteClient, halloran: dict[str, int]) -> None:
    for caller in ("+19995550000", None, "anonymous"):
        resp = await init(client, caller)
        assert resp.status_code == 200
        assert_guest(resp.json()["dynamic_variables"])


async def test_init_unverified_caller_gets_guest_token(client: RouteClient, halloran: dict[str, int]) -> None:
    ctx = client.ctx
    resp = await init(client, WALT)
    assert_guest(resp.json()["dynamic_variables"])

    ctx.conn.execute("INSERT INTO families(id, slug, name) VALUES(3, 'other', 'Other')")
    ctx.conn.execute(
        "INSERT INTO narrators(id, family_id, name, phone_e164, phone_verified_at) "
        "VALUES(9, 3, 'Otto', '+15705550102', '2026-11-01T00:00:00Z')"
    )
    ctx.conn.execute("UPDATE narrators SET phone_verified_at='2026-11-01T00:00:00Z' WHERE id=2")
    resp = await init(client, "+15705550102")
    assert_guest(resp.json()["dynamic_variables"])


async def test_init_household_line_uses_household_narrator(client: RouteClient, halloran: dict[str, int]) -> None:
    ctx = client.ctx
    ctx.conn.execute("UPDATE narrators SET phone_e164=?, phone_verified_at='2026-11-01T00:00:00Z'", (WALT,))
    resp = await init(client, WALT)
    assert_guest(resp.json()["dynamic_variables"])

    ctx.conn.execute(
        "INSERT INTO narrators(id, family_id, name, relation) VALUES(7, 1, 'Halloran household', 'household')"
    )
    got = (await init(client, WALT)).json()["dynamic_variables"]
    key = calltoken.derive_key(TEST_SECRETS.init)
    assert calltoken.verify(key, got["ibid_call"], int(SUNDAY_16Z.timestamp())) == 7
    assert (got["narrator_name"], got["family_name"]) == ("there", "Halloran")
    assert "Halloran" in got["opening"]


async def test_init_for_another_agent_gets_guest_token(client: RouteClient, halloran: dict[str, int]) -> None:
    client.ctx.conn.execute("UPDATE narrators SET phone_verified_at='2026-11-01T16:00:00Z' WHERE id=1")
    db.kv_set(client.ctx.conn, calls.AGENT_KEY, "agent_ours")
    resp = await init(client, WALT)
    assert_guest(resp.json()["dynamic_variables"])


async def test_el_init_rejects_raw_init_secret(client: RouteClient, halloran: dict[str, int]) -> None:
    token_key = calltoken.derive_key(TEST_SECRETS.init)
    for headers in ({}, bearer(TEST_SECRETS.init), bearer(token_key), WAKE, ADMIN, bearer("x" + WEBHOOK_SECRET)):
        assert (await init(client, WALT, headers)).status_code == 401


async def test_el_init_accepts_derived_webhook_secret(client: RouteClient, halloran: dict[str, int]) -> None:
    assert (await client.get("/api/setup/el-init-secret")).status_code == 401
    assert (await client.get("/api/setup/el-init-secret", headers=WAKE)).status_code == 401
    given = await client.get("/api/setup/el-init-secret", headers=ADMIN)
    assert given.status_code == 200 and given.headers["cache-control"] == "no-store"
    header = given.json()["authorization"]
    assert header == f"Bearer {WEBHOOK_SECRET}"
    assert TEST_SECRETS.init not in given.text

    assert (await init(client, WALT, {"Authorization": header})).status_code == 200
    bad = await client.post("/hooks/el-init", content=b"not json", headers=INIT)
    assert bad.status_code == 400
    listed = await client.post("/hooks/el-init", json=["+15705550101"], headers=INIT)
    assert listed.status_code == 400


async def test_el_init_unexpected_error_answers_guest(
    client: RouteClient, halloran: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(conn: sqlite3.Connection, number: str | None) -> None:
        raise RuntimeError("something unexpected")

    monkeypatch.setattr(calls, "match_phone", broken)
    resp = await init(client, WALT)
    assert resp.status_code == 200
    assert_guest(resp.json()["dynamic_variables"])


# /api/call/session


async def test_session_returns_signed_url_and_guest_token(client: RouteClient, halloran: dict[str, int]) -> None:
    ctx = client.ctx
    assert (await client.get("/api/call/session")).status_code == 404
    add_public_family(ctx.conn)
    assert (await client.get("/api/call/session")).status_code == 503
    db.kv_set(ctx.conn, calls.AGENT_KEY, "agent_1")

    resp = await client.get("/api/call/session")

    assert resp.status_code == 200
    body = resp.json()
    assert body["signed_url"].startswith("wss://") and ctx.elevenlabs.signed == ["agent_1"]
    assert_guest(body["dynamic_variables"])
    assert resp.headers["cache-control"] == "no-store"
    second = (await client.get("/api/call/session")).json()["dynamic_variables"]["ibid_call"]
    assert second != body["dynamic_variables"]["ibid_call"]


async def test_session_rate_limited(client: RouteClient, halloran: dict[str, int]) -> None:
    ctx = client.ctx
    add_public_family(ctx.conn)
    db.kv_set(ctx.conn, calls.AGENT_KEY, "agent_1")
    ctx.settings.trust_proxy_ip = True
    ctx.settings.proxy_ip_header = "fly-client-ip"
    now = [1000.0]
    client.app.state.session_limiter = calls.SessionLimiter(per_ip=10, window_s=60, daily=12, clock=lambda: now[0])
    alice, bob = {"Fly-Client-IP": "203.0.113.7"}, {"Fly-Client-IP": "198.51.100.9"}

    codes = [(await client.get("/api/call/session", headers=alice)).status_code for _ in range(11)]
    assert codes == [200] * 10 + [429]
    assert (await client.get("/api/call/session", headers=bob)).status_code == 200
    now[0] += 61
    assert (await client.get("/api/call/session", headers=alice)).status_code == 200
    assert (await client.get("/api/call/session", headers=bob)).status_code == 429
    now[0] += 86400
    assert (await client.get("/api/call/session", headers=bob)).status_code == 200
    assert len(ctx.elevenlabs.signed) == 13

    default = calls.SessionLimiter()
    assert (default.per_ip, default.window_s, default.per_ip_daily, default.daily) == (10, 60.0, 20, 200)


def session_ready(client: RouteClient, **limits: Any) -> list[float]:
    add_public_family(client.ctx.conn)
    db.kv_set(client.ctx.conn, calls.AGENT_KEY, "agent_1")
    now = [1000.0]
    client.app.state.session_limiter = calls.SessionLimiter(clock=lambda: now[0], **limits)
    return now


async def test_proxy_ip_header_ignored_by_default(client: RouteClient, halloran: dict[str, int]) -> None:
    session_ready(client, per_ip=2)
    spoofed = [{"Fly-Client-IP": f"203.0.113.{i}", "X-Forwarded-For": f"198.51.100.{i}"} for i in range(3)]
    codes = [(await client.get("/api/call/session", headers=h)).status_code for h in spoofed]
    assert codes == [200, 200, 429]

    client.ctx.settings.trust_proxy_ip = True
    client.ctx.settings.proxy_ip_header = "fly-client-ip"
    assert (await client.get("/api/call/session", headers=spoofed[2])).status_code == 200


async def test_sprite_client_ip_keys_the_limit_only_when_trusted(client: RouteClient, halloran: dict[str, int]) -> None:
    session_ready(client, per_ip=1)
    alice, bob = {"Sprite-Client-IP": "203.0.113.7"}, {"Sprite-Client-IP": "198.51.100.9"}
    assert (await client.get("/api/call/session", headers=alice)).status_code == 200
    assert (await client.get("/api/call/session", headers=bob)).status_code == 429

    client.ctx.settings.trust_proxy_ip = True
    assert (await client.get("/api/call/session", headers=bob)).status_code == 200
    assert (await client.get("/api/call/session", headers=bob)).status_code == 429
    forwarded_only = {"X-Forwarded-For": "192.0.2.44"}
    assert (await client.get("/api/call/session", headers={**bob, **forwarded_only})).status_code == 429
    other_header = {"Fly-Client-IP": "192.0.2.45"}
    assert (await client.get("/api/call/session", headers={**bob, **other_header})).status_code == 429


async def test_only_the_configured_proxy_header_is_read(client: RouteClient, halloran: dict[str, int]) -> None:
    session_ready(client, per_ip=1)
    client.ctx.settings.trust_proxy_ip = True
    client.ctx.settings.proxy_ip_header = "fly-client-ip"
    real = {"Fly-Client-IP": "203.0.113.7"}
    assert (await client.get("/api/call/session", headers=real)).status_code == 200
    forged = {**real, "Sprite-Client-IP": "198.51.100.200"}
    assert (await client.get("/api/call/session", headers=forged)).status_code == 429


async def test_per_ip_daily_cap(client: RouteClient, halloran: dict[str, int]) -> None:
    now = session_ready(client)
    client.ctx.settings.trust_proxy_ip = True
    client.ctx.settings.proxy_ip_header = "fly-client-ip"
    alice, bob = {"Fly-Client-IP": "203.0.113.7"}, {"Fly-Client-IP": "198.51.100.9"}
    codes = []
    for _ in range(21):
        codes.append((await client.get("/api/call/session", headers=alice)).status_code)
        now[0] += 61
    assert codes == [200] * 20 + [429]
    assert (await client.get("/api/call/session", headers=bob)).status_code == 200
    now[0] += 86400
    assert (await client.get("/api/call/session", headers=alice)).status_code == 200


async def test_failed_sessions_do_not_spend_global_budget(client: RouteClient, halloran: dict[str, int]) -> None:
    now = session_ready(client, daily=2)
    ctx = client.ctx
    ctx.elevenlabs.signed_error = GatewayUpstreamError("elevenlabs", 503, "unavailable")
    for _ in range(3):
        assert (await client.get("/api/call/session")).status_code == 502
        now[0] += 61
    ctx.elevenlabs.signed_error = None
    codes = []
    for _ in range(3):
        codes.append((await client.get("/api/call/session")).status_code)
        now[0] += 61
    assert codes == [200, 200, 429]


# /api/setup/*


async def test_setup_agent_idempotent_and_stores_ids(client: RouteClient, halloran: dict[str, int]) -> None:
    ctx = client.ctx
    body = {"voice_id": "voice_1", "llm_secret_id": "sec_1", "phone_number_id": "pn_1", "sprite_url": SPRITE}
    assert (await client.post("/api/setup/agent", json=body)).status_code == 401
    assert (await client.post("/api/setup/agent", json=body, headers=WAKE)).status_code == 401
    assert (await client.post("/api/setup/agent", json={"sprite_url": SPRITE}, headers=ADMIN)).status_code == 400

    first = await client.post("/api/setup/agent", json=body, headers=ADMIN)
    second = await client.post("/api/setup/agent", json={"voice_id": "voice_1", "sprite_url": SPRITE}, headers=ADMIN)

    assert first.status_code == 200 and second.status_code == 200
    assert first.json() == {"agent_id": "agent_1", "phone_number_id": "pn_1"}
    assert second.json() == {"agent_id": "agent_1", "phone_number_id": "pn_1"}
    assert [agent_id for agent_id, _ in ctx.elevenlabs.upserts] == [None, "agent_1"]
    assert list(ctx.elevenlabs.agents) == ["agent_1"]
    assert ctx.elevenlabs.assigned == [("pn_1", "agent_1")]
    assert db.kv_get(ctx.conn, calls.AGENT_KEY) == "agent_1"
    assert db.kv_get(ctx.conn, calls.PHONE_NUMBER_KEY) == "pn_1"
    cfg = ctx.elevenlabs.upserts[1][1]
    assert cfg["conversation_config"]["agent"]["prompt"]["custom_llm"]["api_key"] == {"secret_id": "sec_1"}
    assert cfg["conversation_config"]["tts"]["voice_id"] == "voice_1"
    for secret in (TEST_SECRETS.llm, TEST_SECRETS.init, TEST_SECRETS.wake, TEST_SECRETS.admin):
        assert secret not in json.dumps(ctx.elevenlabs.upserts)

    bad = await client.post("/api/setup/agent", json={**body, "sprite_url": "http://x"}, headers=ADMIN)
    assert bad.status_code == 400


async def test_setup_agent_recreates_a_deleted_agent_and_moves_the_number(
    client: RouteClient, halloran: dict[str, int]
) -> None:
    ctx = client.ctx
    db.kv_set(ctx.conn, calls.AGENT_KEY, "agent_gone")
    db.kv_set(ctx.conn, calls.PHONE_NUMBER_KEY, "pn_1")
    ctx.elevenlabs.missing_agents.add("agent_gone")
    body = {"voice_id": "voice_1", "llm_secret_id": "sec_1", "sprite_url": SPRITE}

    resp = await client.post("/api/setup/agent", json=body, headers=ADMIN)

    assert resp.json() == {"agent_id": "agent_1", "phone_number_id": "pn_1"}
    assert [agent_id for agent_id, _ in ctx.elevenlabs.upserts] == ["agent_gone", None]
    assert ctx.elevenlabs.assigned == [("pn_1", "agent_1")]
    assert db.kv_get(ctx.conn, calls.AGENT_KEY) == "agent_1"


async def test_setup_waker_requires_admin(client: RouteClient, halloran: dict[str, int]) -> None:
    ctx = client.ctx
    body = {"org_slug": "personal", "sprite_url": SPRITE}
    for headers in ({}, WAKE, INIT):
        assert (await client.post("/api/setup/waker", json=body, headers=headers)).status_code == 401
    assert ctx.fly.calls == []

    first = await client.post("/api/setup/waker", json=body, headers=ADMIN)
    second = await client.post("/api/setup/waker", json=body, headers=ADMIN)

    assert first.status_code == 200 and second.json() == first.json()
    assert first.json() == {"app": "ibid-waker-personal", "machine_id": "m_waker1"}
    assert TEST_SECRETS.wake not in first.text
    call = ctx.fly.calls[0]
    assert (call["app"], call["org_slug"], call["url"]) == ("ibid-waker-personal", "personal", f"{SPRITE}/hooks/wake")
    assert call["secret"] == TEST_SECRETS.wake
    bad = await client.post("/api/setup/waker", json={"org_slug": "../x", "sprite_url": SPRITE}, headers=ADMIN)
    assert bad.status_code == 400


# hardening


def test_secrets_repr_hidden(ctx: Ctx) -> None:
    shown = repr(TEST_SECRETS) + repr(ctx)
    for secret in (TEST_SECRETS.llm, TEST_SECRETS.wake, TEST_SECRETS.admin, TEST_SECRETS.init):
        assert secret not in shown
