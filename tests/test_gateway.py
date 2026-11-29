import json
import sqlite3

import httpx
import pytest
import respx

from ibid.gateway import (
    GATEWAY_BASE,
    GatewayClient,
    GatewayDenied,
    GatewayError,
    GatewayUnauthorized,
    GatewayUpstreamError,
)

BOX = f"{GATEWAY_BASE}/box/cid1"


@pytest.fixture
async def client(conn: sqlite3.Connection):
    async with GatewayClient(conn=conn, ids={"box": "cid1"}) as c:
        yield c


@respx.mock
async def test_url_includes_connection_id(client: GatewayClient) -> None:
    route = respx.get(f"{BOX}/2.0/folders/0/items").respond(200, json={"ok": 1})
    r = await client.request("box", "GET", "/2.0/folders/0/items")
    assert route.called
    assert r.json() == {"ok": 1}


@respx.mock
async def test_missing_leading_slash_is_normalised(client: GatewayClient) -> None:
    route = respx.get(f"{BOX}/x").respond(200)
    await client.request("box", "GET", "x")
    assert route.called


@respx.mock
async def test_unknown_provider_raises_before_http(client: GatewayClient) -> None:
    with pytest.raises(GatewayError) as e:
        await client.request("nope", "GET", "/x")
    assert e.value.status == 0
    assert "no connection for provider 'nope'" in e.value.message
    assert len(respx.calls) == 0


@respx.mock
async def test_no_authorization_header_sent(client: GatewayClient) -> None:
    route = respx.get(f"{BOX}/x").respond(200)
    await client.request("box", "GET", "/x")
    assert "authorization" not in route.calls.last.request.headers


@respx.mock
async def test_403_maps_to_denied_with_message(client: GatewayClient) -> None:
    respx.get(f"{BOX}/x").respond(403, text="endpoint not allowed")
    with pytest.raises(GatewayDenied) as e:
        await client.request("box", "GET", "/x")
    assert e.value.status == 403
    assert e.value.provider == "box"
    assert "endpoint not allowed" in e.value.message


@respx.mock
async def test_json_error_field_used(client: GatewayClient) -> None:
    respx.get(f"{BOX}/x").respond(403, json={"error": "blocked path"})
    with pytest.raises(GatewayDenied) as e:
        await client.request("box", "GET", "/x")
    assert e.value.message == "blocked path"


@respx.mock
async def test_401_unauthorized(client: GatewayClient) -> None:
    respx.get(f"{BOX}/x").respond(401, text="no")
    with pytest.raises(GatewayUnauthorized):
        await client.request("box", "GET", "/x")


@respx.mock
async def test_5xx_maps_to_upstream_error(client: GatewayClient) -> None:
    respx.get(f"{BOX}/x").respond(502, text="bad gateway")
    with pytest.raises(GatewayUpstreamError) as e:
        await client.request("box", "GET", "/x")
    assert e.value.status == 502


@respx.mock
async def test_other_4xx_is_plain_error(client: GatewayClient) -> None:
    respx.get(f"{BOX}/x").respond(404, text="gone")
    with pytest.raises(GatewayError) as e:
        await client.request("box", "GET", "/x")
    assert type(e.value) is GatewayError
    assert e.value.status == 404


@respx.mock
async def test_timeout_maps_to_upstream_error(
    client: GatewayClient, conn: sqlite3.Connection
) -> None:
    respx.get(f"{BOX}/x").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(GatewayUpstreamError) as e:
        await client.request("box", "GET", "/x")
    assert e.value.status == 0
    row = conn.execute("SELECT status FROM gateway_log").fetchone()
    assert row["status"] == 0


@respx.mock
async def test_every_call_logged(client: GatewayClient, conn: sqlite3.Connection) -> None:
    respx.get(f"{BOX}/x").respond(200)
    await client.request("box", "GET", "/x", params={"q": "secret"})
    rows = conn.execute("SELECT * FROM gateway_log").fetchall()
    assert len(rows) == 1
    r = rows[0]
    assert (r["provider"], r["method"], r["path"], r["status"]) == ("box", "GET", "/x", 200)
    assert r["ms"] >= 0


@respx.mock
async def test_path_query_string_stripped_in_log(
    client: GatewayClient, conn: sqlite3.Connection
) -> None:
    respx.get(f"{BOX}/x").respond(200)
    await client.request("box", "GET", "/x?q=1")
    assert conn.execute("SELECT path FROM gateway_log").fetchone()["path"] == "/x"


@respx.mock
async def test_error_calls_logged_too(client: GatewayClient, conn: sqlite3.Connection) -> None:
    respx.get(f"{BOX}/x").respond(403, text="no")
    with pytest.raises(GatewayDenied):
        await client.request("box", "GET", "/x")
    assert conn.execute("SELECT status FROM gateway_log").fetchone()["status"] == 403


@respx.mock
async def test_logging_failure_never_raises(conn: sqlite3.Connection) -> None:
    respx.get(f"{BOX}/x").respond(200)
    conn.execute("DROP TABLE gateway_log")
    async with GatewayClient(conn=conn, ids={"box": "cid1"}) as c:
        r = await c.request("box", "GET", "/x")
    assert r.status_code == 200


@respx.mock
async def test_json_body_sent(client: GatewayClient) -> None:
    route = respx.post(f"{BOX}/x").respond(200)
    await client.request("box", "POST", "/x", json={"a": 1})
    assert json.loads(route.calls.last.request.content) == {"a": 1}


@respx.mock
async def test_stream_yields_and_logs(client: GatewayClient, conn: sqlite3.Connection) -> None:
    respx.get(f"{BOX}/dl").respond(200, content=b"abcdef")
    async with client.stream("box", "GET", "/dl") as resp:
        data = b"".join([c async for c in resp.aiter_bytes()])
    assert data == b"abcdef"
    rows = conn.execute("SELECT path, status FROM gateway_log").fetchall()
    assert len(rows) == 1 and rows[0]["status"] == 200


@respx.mock
async def test_stream_error_raises_typed(client: GatewayClient) -> None:
    respx.get(f"{BOX}/dl").respond(403, text="nope")
    with pytest.raises(GatewayDenied) as e:
        async with client.stream("box", "GET", "/dl"):
            pass
    assert e.value.message == "nope"


@respx.mock
async def test_discover_parses_list(client: GatewayClient, conn: sqlite3.Connection) -> None:
    payload = {
        "connected": [
            {
                "provider": "box",
                "connection_id": "c1",
                "gateway_base_url": f"{GATEWAY_BASE}/box/c1",
            },
            {"provider": "pinecone", "gateway_base_url": f"{GATEWAY_BASE}/pinecone/p9/"},
            {"provider": "noid"},
        ],
        "available": [{"provider": "zzz", "connection_id": "no"}],
    }
    respx.get(f"{GATEWAY_BASE}/list").respond(200, json=payload)
    found = await client.discover()
    assert found == {"box": "c1", "pinecone": "p9"}
    stored = json.loads(
        conn.execute("SELECT value FROM kv WHERE key='gateway.connection_ids'").fetchone()[0]
    )
    assert stored == found


@respx.mock
async def test_discover_top_level_list(conn: sqlite3.Connection) -> None:
    respx.get(f"{GATEWAY_BASE}/list").respond(200, json=[{"slug": "a", "id": "i1"}])
    async with GatewayClient(conn=conn) as c:
        assert await c.discover() == {"a": "i1"}


@respx.mock
async def test_explicit_ids_win_over_discovered(conn: sqlite3.Connection) -> None:
    respx.get(f"{GATEWAY_BASE}/list").respond(
        200, json={"connections": [{"provider": "box", "connection_id": "other"}]}
    )
    async with GatewayClient(conn=conn, ids={"box": "mine"}) as c:
        await c.discover()
        assert c.ids["box"] == "mine"


@respx.mock
async def test_new_client_loads_stored_ids(conn: sqlite3.Connection) -> None:
    respx.get(f"{GATEWAY_BASE}/list").respond(
        200, json={"data": [{"provider": "box", "connection_id": "c1"}]}
    )
    async with GatewayClient(conn=conn) as c:
        await c.discover()
    route = respx.get(f"{GATEWAY_BASE}/box/c1/x").respond(200)
    async with GatewayClient(conn=conn) as c2:
        await c2.request("box", "GET", "/x")
    assert route.called


@respx.mock
async def test_stream_open_transport_error_logs_status_0(
    client: GatewayClient, conn: sqlite3.Connection
) -> None:
    respx.get(f"{BOX}/dl").mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(GatewayUpstreamError) as e:
        async with client.stream("box", "GET", "/dl"):
            pass
    assert e.value.status == 0
    rows = conn.execute("SELECT status FROM gateway_log").fetchall()
    assert [r["status"] for r in rows] == [0]


@respx.mock
async def test_stream_midbody_read_error_is_upstream(
    client: GatewayClient, conn: sqlite3.Connection
) -> None:
    respx.get(f"{BOX}/dl").respond(200, content=b"abc")
    with pytest.raises(GatewayUpstreamError):
        async with client.stream("box", "GET", "/dl"):
            raise httpx.ReadError("cut")
    rows = conn.execute("SELECT status FROM gateway_log").fetchall()
    assert [r["status"] for r in rows] == [200]


@pytest.mark.parametrize("exc", [httpx.StreamConsumed(), ValueError("bug")])
@respx.mock
async def test_stream_caller_error_propagates_unchanged(
    client: GatewayClient, conn: sqlite3.Connection, exc: Exception
) -> None:
    respx.get(f"{BOX}/dl").respond(200, content=b"abc")
    with pytest.raises(type(exc)):
        async with client.stream("box", "GET", "/dl"):
            raise exc
    rows = conn.execute("SELECT status FROM gateway_log").fetchall()
    assert [r["status"] for r in rows] == [200]


@respx.mock
async def test_log_sink_takes_rows_off_the_connection(conn: sqlite3.Connection) -> None:
    rows: list[tuple] = []
    respx.get(f"{BOX}/x").respond(200)
    async with GatewayClient(conn=conn, ids={"box": "cid1"}, log_sink=rows.append) as gw:
        await gw.request("box", "get", "/x?q=secret")
    assert len(rows) == 1
    provider, method, path, status, ms, family = rows[0]
    assert family is None
    assert (provider, method, path, status) == ("box", "GET", "/x", 200) and ms >= 0
    assert conn.execute("SELECT COUNT(*) FROM gateway_log").fetchone()[0] == 0


@respx.mock
async def test_gateway_rows_stamped_with_current_family(conn: sqlite3.Connection) -> None:
    from ibid.gateway import current_family

    respx.get(f"{BOX}/x").respond(200)
    async with GatewayClient(conn=conn, ids={"box": "cid1"}) as gw:
        await gw.request("box", "get", "/x")
        token = current_family.set(7)
        try:
            await gw.request("box", "get", "/x")
        finally:
            current_family.reset(token)
    rows = conn.execute("SELECT family_id FROM gateway_log ORDER BY id").fetchall()
    assert [r["family_id"] for r in rows] == [None, 7]


@respx.mock
async def test_discover_non_json_200_is_a_gateway_error(conn: sqlite3.Connection) -> None:
    respx.get(f"{GATEWAY_BASE}/list").respond(200, text="<html>maintenance</html>")
    async with GatewayClient(conn=conn) as c:
        with pytest.raises(GatewayError) as e:
            await c.discover()
    assert e.value.provider == "gateway" and e.value.status == 200


@respx.mock
async def test_get_retries_a_transient_gateway_503(client: GatewayClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ibid.gateway.RETRY_DELAYS", (0.0, 0.0))
    route = respx.get(f"{BOX}/2.0/folders/0/items").mock(
        side_effect=[httpx.Response(503), httpx.Response(200, json={"ok": 1})]
    )
    r = await client.request("box", "GET", "/2.0/folders/0/items")
    assert r.json() == {"ok": 1}
    assert route.call_count == 2


@respx.mock
async def test_get_gives_up_after_the_retries(client: GatewayClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ibid.gateway.RETRY_DELAYS", (0.0, 0.0))
    route = respx.get(f"{BOX}/x").mock(side_effect=[httpx.Response(503)] * 3)
    with pytest.raises(GatewayUpstreamError):
        await client.request("box", "GET", "/x")
    assert route.call_count == 3


@respx.mock
async def test_post_and_client_errors_are_never_retried(client: GatewayClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ibid.gateway.RETRY_DELAYS", (0.0, 0.0))
    post = respx.post(f"{BOX}/upload/files/content").mock(side_effect=[httpx.Response(503), httpx.Response(201)])
    with pytest.raises(GatewayUpstreamError):
        await client.request("box", "POST", "/upload/files/content", content=b"x")
    assert post.call_count == 1
    denied = respx.get(f"{BOX}/y").mock(side_effect=[httpx.Response(403), httpx.Response(200)])
    with pytest.raises(GatewayDenied):
        await client.request("box", "GET", "/y")
    assert denied.call_count == 1


@respx.mock
async def test_get_retries_a_dropped_connection(client: GatewayClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ibid.gateway.RETRY_DELAYS", (0.0, 0.0))
    route = respx.get(f"{BOX}/z").mock(side_effect=[httpx.ConnectError("reset"), httpx.Response(200)])
    assert (await client.request("box", "GET", "/z")).status_code == 200
    assert route.call_count == 2


@respx.mock
async def test_an_idempotent_post_is_retried(client: GatewayClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ibid.gateway.RETRY_DELAYS", (0.0, 0.0))
    route = respx.post(f"{BOX}/search").mock(side_effect=[httpx.Response(502), httpx.Response(200, json={"ok": 1})])
    r = await client.request("box", "POST", "/search", json={}, idempotent=True)
    assert r.json() == {"ok": 1} and route.call_count == 2
