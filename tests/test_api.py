import json
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from ibid import db, server
from ibid.context import Ctx
from tests.fakes import TEST_SECRETS

ADMIN = {"Authorization": f"Bearer {TEST_SECRETS.admin}"}
GUEST_PHONE = "+15705559999"
HALLORAN_PHONE = "+15705550101"


@pytest.fixture
async def client(ctx: Ctx, halloran: dict[str, int]) -> AsyncIterator[httpx.AsyncClient]:
    seed_public(ctx.conn)
    app = server.create_app(ctx)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ibid.test") as c:
            yield c
    finally:
        if ctx.writer is not None:
            ctx.writer.close()


def seed_public(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO families(id, slug, name, box_folder_id, pinecone_ns, public) "
        "VALUES(2, 'guestbook', 'Guestbook', NULL, 'guestbook', 1)"
    )
    conn.execute(
        "INSERT INTO narrators(id, family_id, name, relation, phone_e164, tz, call_day, call_hour) "
        f"VALUES(5, 2, 'Pat', 'guest', '{GUEST_PHONE}', 'America/New_York', 6, 11)"
    )
    conn.execute(
        "INSERT INTO narrators(id, family_id, name, relation) VALUES(6, 2, 'Guest', 'guest'), (7, 2, 'Guest', 'guest')"
    )
    conn.execute(
        "INSERT INTO calls(id, narrator_id, el_conversation_id, direction, status, started_at) VALUES"
        "(2, 6, 'conv_guest', 'inbound', 'ingested', '2026-11-20T15:00:00Z'),"
        "(3, NULL, 'conv_parked', 'inbound', 'parked', '2026-11-21T15:00:00Z'),"
        "(4, 7, 'conv_g2', 'inbound', 'ingested', '2026-11-22T15:00:00Z')"
    )
    conn.execute(
        "INSERT INTO stories(id, family_id, title, summary, status, created_call_id) VALUES"
        "(20, 2, 'Pie at the lake', 'a pie', 'active', 2),(21, 2, 'Secret tale', 's', 'private', 4),"
        "(22, 2, 'Dock story', 'd', 'active', 2)"
    )
    conn.execute(
        "INSERT INTO tellings(id, story_id, call_id, narrator_id, text) VALUES"
        "(6, 20, 2, 6, 'We ate pie by the lake in August 1955.'),(7, 21, 4, 7, 'Private words.')"
    )
    conn.execute("INSERT INTO details(id, story_id, telling_id, text, source) VALUES(1, 20, 6, 'It was warm', 'agent')")
    conn.execute(
        "INSERT INTO claims(id, story_id, telling_id, text, kind, route, route_p, status) VALUES"
        "(1, 20, 6, 'It rained 80 mm', 'weather', 'weather', 0.9, 'done'),"
        "(2, 21, 7, 'Private claim', 'web', 'web', 0.7, 'done'),"
        "(3, 10, 5, 'Halloran claim', 'weather', 'weather', 0.9, 'done')"
    )
    conn.execute(
        "INSERT INTO evidence(id, claim_id, source, url, title, published, excerpt, raw_json) "
        "VALUES(1, 1, 'open-meteo', 'https://example.org/e', 'ERA5', '1955-08-18', '80.1 mm', '{\"hidden\": 1}')"
    )
    conn.execute(
        "INSERT INTO footnotes(id, claim_id, evidence_id, verdict, p, text) "
        "VALUES(1, 1, 1, 'supports', 0.9, 'Open-Meteo reports 80 mm.')"
    )
    conn.execute(
        "INSERT INTO disagreements(id, story_a, story_b, field, version_a, version_b, p) VALUES"
        "(1, 20, NULL, 'count', 'two', 'three', 0.8),(2, 20, 21, 'who', 'a', 'b', 0.8),"
        "(3, 20, 10, 'where', 'a', 'b', 0.8),(4, 20, 22, 'when', 'a', 'b', 0.8)"
    )
    conn.execute(
        "INSERT INTO decisions(id, kind, subject_type, subject_id, request_json, response_json, p, confidence, action) VALUES"
        "(1, 'route', 'claim', 1, '{}', '{}', 0.9, NULL, 'auto'),"
        "(2, 'route', 'claim', 3, '{}', '{}', 0.8, NULL, 'auto'),"
        "(3, 'privacy', 'call', 2, '{}', '{}', 0.1, NULL, 'skip'),"
        "(4, 'privacy', 'call', 1, '{}', '{}', 0.2, NULL, 'skip'),"
        "(5, 'route', 'claim', 2, '{}', '{}', 0.7, NULL, 'auto'),"
        "(6, 'identity', 'call', 3, '{}', '{}', 0.7, NULL, 'hold'),"
        "(7, 'privacy', 'story', 21, '{}', '{}', 0.7, NULL, 'hold'),"
        "(8, 'privacy', 'call', 4, '{}', '{}', 0.7, NULL, 'hold'),"
        "(9, 'retell', 'review', 3, '{}', '{}', 0.7, NULL, 'ask')"
    )
    conn.execute(
        "INSERT INTO reviews(id, decision_id, prompt, box_line_key, status, telling_id, candidate_story_id) VALUES"
        "(1, 1, 'Same pie story? [ ] yes [ ] no', NULL, 'open', 6, NULL),"
        "(2, 2, 'Halloran review', NULL, 'open', 5, NULL),"
        "(3, NULL, 'Keep Secret tale out of the book?', 'privacy-story-21', 'open', NULL, 21),"
        "(4, NULL, 'Is this the same as Secret tale?', 'retell-6-21', 'open', 6, 21),"
        "(5, NULL, 'Is this the same as Dock story?', 'retell-6-22', 'open', 6, 22)"
    )
    conn.execute(
        "INSERT INTO gateway_log(provider, method, path, status, ms, family_id) VALUES"
        "('ollama', 'POST', '/v1/chat/completions?key=SECRETKEY', 200, 40, 2),"
        "('box', 'GET', '/2.0/folders/0/items', 200, 20, 1),"
        "('pinecone', 'POST', '/indexes/i/records/namespaces/halloran/search', 200, 20, 1),"
        "('pinecone', 'POST', '/indexes/i/records/namespaces/guestbook/search', 200, 20, 2),"
        "('elevenlabs', 'GET', '/v1/convai/conversations/conv_old', 200, 20, NULL)"
    )
    db.kv_set(conn, "gateway.connection_ids", json.dumps({"ollama": "conn_abcdef123456", "box": "conn_zzzz999999"}))
    db.kv_set(conn, "wake.last_unix", "1700000000")
    db.kv_set(conn, "brain.last_activity_unix", "1700000100")
    conn.execute(
        "INSERT INTO jobs(kind, status, error) VALUES('ingest','done',NULL),('ingest','failed','secret boom'),"
        "('chapter','queued',NULL)"
    )
    conn.execute("INSERT INTO box_files(path, box_id) VALUES('family-2/Book.pdf', '777')")


async def get(client: httpx.AsyncClient, path: str, admin: bool = False) -> httpx.Response:
    return await client.get(path, headers=ADMIN if admin else {})


async def test_private_family_404_for_anonymous(client: httpx.AsyncClient) -> None:
    for path in ("/api/families/halloran", "/api/families/halloran/stories", "/api/families/nope"):
        assert (await get(client, path)).status_code == 404
    assert (await get(client, "/api/stories/10")).status_code == 404
    assert (await client.get("/api/families/halloran", headers={"Authorization": "Bearer wrong"})).status_code == 404
    assert (await get(client, "/api/reviews?family=halloran")).status_code == 404
    assert (await get(client, "/api/ledger/decisions?family=halloran")).status_code == 404


async def test_admin_sees_private_family(client: httpx.AsyncClient) -> None:
    resp = await get(client, "/api/families/halloran", admin=True)
    assert resp.status_code == 200
    assert resp.json()["family"]["slug"] == "halloran"
    stories = (await get(client, "/api/families/halloran/stories", admin=True)).json()
    assert [s["id"] for s in stories] == [10]
    assert (await get(client, "/api/stories/10", admin=True)).status_code == 200
    assert (await get(client, "/api/stories/21", admin=True)).status_code == 200


async def test_family_overview_shape(client: httpx.AsyncClient) -> None:
    body = (await get(client, "/api/families/guestbook")).json()
    assert body["family"] == {"slug": "guestbook", "name": "Guestbook", "public": True, "label": None}
    assert body["narrators"] == []
    admin = (await get(client, "/api/families/guestbook", admin=True)).json()["narrators"]
    assert admin[0] == {"id": 5, "name": "Pat", "relation": "guest", "call_day": 6, "call_hour": 11, "tz": "America/New_York"}
    assert [n["id"] for n in admin] == [5, 6, 7]
    assert body["counts"] == {"stories": 2, "tellings": 1, "footnotes": 1, "open_reviews": 2}
    assert body["book"]["url"].endswith("/777")
    stories = (await get(client, "/api/families/guestbook/stories")).json()
    assert [s["id"] for s in stories] == [20, 22]
    assert stories[0]["tellings"] == 1 and stories[0]["footnotes"] == 1
    assert stories[0]["last_told"] == "2026-11-20T15:00:00Z"
    assert stories[0]["narrators"] == ["Guest"]


async def test_story_detail_shape(client: httpx.AsyncClient) -> None:
    body = (await get(client, "/api/stories/20")).json()
    assert body["title"] == "Pie at the lake" and body["status"] == "active"
    assert body["tellings"] == [
        {
            "id": 6,
            "narrator": "Guest",
            "call_date": "2026-11-20T15:00:00Z",
            "text": "We ate pie by the lake in August 1955.",
        }
    ]
    assert body["details"] == [{"id": 1, "text": "It was warm", "source": "agent"}]
    claim = body["claims"][0]
    assert (claim["text"], claim["kind"], claim["route"], claim["route_p"], claim["status"]) == (
        "It rained 80 mm",
        "weather",
        "weather",
        0.9,
        "done",
    )
    assert claim["evidence"] == [
        {
            "id": 1,
            "source": "open-meteo",
            "title": "ERA5",
            "url": "https://example.org/e",
            "published": "1955-08-18",
            "excerpt": "80.1 mm",
        }
    ]
    assert body["footnotes"] == [
        {"id": 1, "claim_id": 1, "verdict": "supports", "p": 0.9, "text": "Open-Meteo reports 80 mm."}
    ]
    assert [d["id"] for d in body["disagreements"]] == [1, 4]
    kinds = {(d["kind"], d["p"], d["action"]) for d in body["decisions"]}
    assert ("route", 0.9, "auto") in kinds and ("privacy", 0.1, "skip") in kinds
    assert all(d["id"] != 2 for d in body["decisions"])
    assert "hidden" not in json.dumps(body)


async def test_private_story_404_for_anonymous(client: httpx.AsyncClient) -> None:
    assert (await get(client, "/api/stories/21")).status_code == 404
    assert (await get(client, "/api/stories/999")).status_code == 404
    listing = (await get(client, "/api/families/guestbook/stories")).json()
    assert 21 not in [s["id"] for s in listing]
    assert (await get(client, "/api/stories/21", admin=True)).json()["tellings"][0]["text"] == "Private words."


async def test_reviews(client: httpx.AsyncClient) -> None:
    anon = (await get(client, "/api/reviews?family=guestbook")).json()
    assert [r["id"] for r in anon] == [1, 5]
    assert anon[0]["prompt"].startswith("Same pie") and anon[0]["p"] == 0.9
    assert [r["id"] for r in (await get(client, "/api/reviews")).json()] == [1, 5]
    full = (await get(client, "/api/reviews?family=halloran", admin=True)).json()
    assert [r["id"] for r in full] == [2]


async def test_ledgers_filtered_to_public_family(client: httpx.AsyncClient) -> None:
    anon = (await get(client, "/api/ledger/decisions")).json()
    assert sorted(d["id"] for d in anon) == [1, 3]
    admin = (await get(client, "/api/ledger/decisions", admin=True)).json()
    assert sorted(d["id"] for d in admin) == list(range(1, 10))
    assert [d["id"] for d in (await get(client, "/api/ledger/decisions?limit=1", admin=True)).json()] == [9]
    gw = (await get(client, "/api/ledger/gateway")).json()
    paths = {r["path"] for r in gw}
    assert "/2.0/folders/0/items" not in paths
    assert "/indexes/i/records/namespaces/halloran/search" not in paths
    assert "/indexes/i/records/namespaces/guestbook/search" in paths
    assert "/v1/convai/conversations/conv_old" not in paths
    assert len((await get(client, "/api/ledger/gateway", admin=True)).json()) == 5


async def test_ledger_hides_query_strings(client: httpx.AsyncClient) -> None:
    for admin in (False, True):
        resp = await get(client, "/api/ledger/gateway", admin=admin)
        assert "SECRETKEY" not in resp.text and "?" not in resp.text
        row = next(r for r in resp.json() if r["provider"] == "ollama")
        assert row["path"] == "/v1/chat/completions"
        assert set(row) == {"provider", "method", "path", "status", "ms", "created_at"}


async def test_computer_endpoint_without_socket(client: httpx.AsyncClient) -> None:
    body = (await get(client, "/api/computer", admin=True)).json()
    assert body["checkpoints"] == []
    assert body["sprite"]["url"] is None
    assert body["jobs"]["by_status"] == {"done": 1, "failed": 1, "queued": 1}
    assert body["jobs"]["by_kind"]["ingest"] == {"done": 1, "failed": 1}
    assert body["last_wake_unix"] == 1700000000 and body["last_brain_activity_unix"] == 1700000100
    assert body["providers"] == ["box", "ollama"]
    assert "version" in body
    assert "conn_abcdef" not in json.dumps(body) and "boom" not in json.dumps(body)


async def test_computer_anonymous_minimal(client: httpx.AsyncClient, ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    from ibid import sprite

    async def fake() -> list[sprite.CheckpointInfo]:
        return [
            sprite.CheckpointInfo("v1", "2026-11-01T00:00:00Z", "before:merge:12"),
            sprite.CheckpointInfo("v3", "2026-11-03T00:00:00Z", "after-call:9"),
            sprite.CheckpointInfo("v2", "2026-11-02T00:00:00Z", None),
        ]

    monkeypatch.setattr(sprite, "list_checkpoints", fake)
    body = (await get(client, "/api/computer")).json()
    assert body["checkpoints"] == {"count": 3}
    assert "2026-11" not in json.dumps(body)
    assert body["jobs"] == {"queued_or_running": 1}
    assert "last_brain_activity_unix" not in body and "before:merge" not in json.dumps(body)
    assert body["providers"] == ["box", "ollama"] and "version" in body
    ctx.conn.execute("INSERT INTO jobs(kind, status) VALUES('book','queued')")
    assert (await get(client, "/api/computer")).json()["jobs"] == {"queued_or_running": 1}
    full = (await get(client, "/api/computer", admin=True)).json()
    assert full["jobs"]["by_status"]["queued"] == 2
    assert [c["id"] for c in full["checkpoints"]] == ["v3", "v2", "v1"]


async def test_no_phone_or_token_in_any_response(client: httpx.AsyncClient) -> None:
    paths = [
        "/api/families/guestbook",
        "/api/families/guestbook/stories",
        "/api/stories/20",
        "/api/reviews?family=guestbook",
        "/api/ledger/decisions",
        "/api/ledger/gateway",
        "/api/computer",
        "/api/families/halloran",
        "/api/stories/10",
        "/api/stories/21",
        "/api/debug/headers",
        "/api/ledger/decisions?family=halloran",
    ]
    secrets = [TEST_SECRETS.llm, TEST_SECRETS.wake, TEST_SECRETS.admin, TEST_SECRETS.init]
    for path in paths:
        resp = await get(client, path)
        for needle in (GUEST_PHONE, HALLORAN_PHONE, "+1570", "ibid_call", "phone_e164", "conn_abcdef", *secrets):
            assert needle not in resp.text, (path, needle)


async def test_debug_headers_admin_only(client: httpx.AsyncClient) -> None:
    assert (await get(client, "/api/debug/headers")).status_code == 404
    resp = await client.get("/api/debug/headers", headers={**ADMIN, "Fly-Client-IP": "203.0.113.9"})
    body = resp.json()
    assert body["headers"]["fly-client-ip"] == "203.0.113.9"
    assert "authorization" not in body["headers"]
    assert "client_host" in body and "trust_proxy_ip" in body


async def test_spa_fallback_and_placeholder(ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fetch(app: object, path: str) -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:  # type: ignore[arg-type]
            return await c.get(path)

    monkeypatch.setattr(server, "WEB_DIST", tmp_path / "missing")
    app = server.create_app(ctx)
    root = await fetch(app, "/")
    assert root.status_code == 200 and "Ibid" in root.text and "text/html" in root.headers["content-type"]
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>SPA</html>", encoding="utf-8")
    (dist / "assets" / "a.js").write_text("console.log(1)", encoding="utf-8")
    monkeypatch.setattr(server, "WEB_DIST", dist)
    app = server.create_app(ctx)
    assert "SPA" in (await fetch(app, "/")).text
    assert "SPA" in (await fetch(app, "/family/halloran")).text
    assert (await fetch(app, "/assets/a.js")).text == "console.log(1)"
    assert (await fetch(app, "/api/nope")).status_code == 404
    assert (await fetch(app, "/healthz")).json() == {"ok": True}
    assert "root:" not in (await fetch(app, "/..%2f..%2fetc/passwd")).text
    if ctx.writer is not None:
        ctx.writer.close()


async def test_anonymous_never_sees_privacy_reviews(client: httpx.AsyncClient) -> None:
    for path in ("/api/reviews?family=guestbook", "/api/reviews"):
        assert "Secret tale" not in (await get(client, path)).text
    assert 3 not in [r["id"] for r in (await get(client, "/api/reviews")).json()]
    admin = [r["id"] for r in (await get(client, "/api/reviews?family=guestbook", admin=True)).json()]
    assert 3 in admin


async def test_anonymous_ask_review_hidden_when_candidate_private(client: httpx.AsyncClient) -> None:
    ids = [r["id"] for r in (await get(client, "/api/reviews?family=guestbook")).json()]
    assert 4 not in ids and 5 in ids


async def test_open_reviews_count_matches_filtered_list(client: httpx.AsyncClient) -> None:
    listed = (await get(client, "/api/reviews?family=guestbook")).json()
    counts = (await get(client, "/api/families/guestbook")).json()["counts"]
    assert counts["open_reviews"] == len(listed) == 2
    admin_counts = (await get(client, "/api/families/guestbook", admin=True)).json()["counts"]
    assert admin_counts["open_reviews"] == 4


async def test_anonymous_disagreement_with_private_side_hidden(client: httpx.AsyncClient) -> None:
    ids = [d["id"] for d in (await get(client, "/api/stories/20")).json()["disagreements"]]
    assert ids == [1, 4]
    full = [d["id"] for d in (await get(client, "/api/stories/20", admin=True)).json()["disagreements"]]
    assert full == [1, 2, 3, 4]


async def test_anonymous_decisions_exclude_private_story_subjects(client: httpx.AsyncClient) -> None:
    ids = {d["id"] for d in (await get(client, "/api/ledger/decisions")).json()}
    assert ids == {1, 3}
    detail = {d["id"] for d in (await get(client, "/api/stories/20")).json()["decisions"]}
    assert 8 not in detail


async def test_anonymous_gateway_ledger_hides_private_and_unattributed(client: httpx.AsyncClient) -> None:
    rows = (await get(client, "/api/ledger/gateway")).json()
    assert {r["path"] for r in rows} == {"/v1/chat/completions", "/indexes/i/records/namespaces/guestbook/search"}
    assert len((await get(client, "/api/ledger/gateway", admin=True)).json()) == 5


async def test_anonymous_gateway_allowlist_and_family_filter_both_apply(
    client: httpx.AsyncClient, ctx: Ctx
) -> None:
    ctx.conn.execute(
        "INSERT INTO gateway_log(provider, method, path, status, ms, family_id) VALUES"
        "('box', 'GET', '/2.0/folders/0/items', 200, 1, 2),"
        "('flymachines', 'GET', '/v1/apps', 200, 1, 2),"
        "('elevenlabs', 'GET', '/v1/convai/conversations/conv_x', 200, 1, 2),"
        "('elevenlabs', 'POST', '/v1/convai/twilio/outbound-call', 200, 1, 2),"
        "('elevenlabs', 'GET', '/v1/convai/phone-numbers', 200, 1, 2),"
        "('pinecone', 'POST', '/indexes/i/records/namespaces/halloran/search', 200, 1, 2),"
        "('typesafe', 'POST', '/v1/systemone', 200, 1, 1),"
        "('typesafe', 'POST', '/v1/systemone', 200, 1, NULL),"
        "('typesafe', 'POST', '/v1/systemone', 200, 7, 2)"
    )
    rows = (await get(client, "/api/ledger/gateway?limit=200")).json()
    assert sorted((r["provider"], r["path"]) for r in rows) == sorted(
        [
            ("ollama", "/v1/chat/completions"),
            ("pinecone", "/indexes/i/records/namespaces/guestbook/search"),
            ("typesafe", "/v1/systemone"),
        ]
    )
    assert len((await get(client, "/api/ledger/gateway?limit=200", admin=True)).json()) == 14


def test_gateway_paths_redact_ids() -> None:
    from ibid.routes.ledger import redact_path

    assert redact_path("/v2/actor-runs/8KJH29sdfhk3j2h4k5/log") == "/v2/actor-runs/:id/log"
    assert redact_path("/v2/datasets/12345/items") == "/v2/datasets/:id/items"
    assert redact_path("/x/123e4567-e89b-12d3-a456-426614174000") == "/x/:id"
    assert redact_path("/v1/chat/completions") == "/v1/chat/completions"
    assert redact_path("/indexes/ibid-stories/records/namespaces/guestbook/search") == (
        "/indexes/ibid-stories/records/namespaces/guestbook/search"
    )


async def test_anonymous_gateway_paths_are_redacted(client: httpx.AsyncClient, ctx: Ctx) -> None:
    ctx.conn.execute(
        "INSERT INTO gateway_log(provider, method, path, status, ms, family_id) VALUES"
        "('apify', 'GET', '/v2/actor-runs/AbCdEfGhIjKlMnOpQr', 200, 1, 2)"
    )
    anon = (await get(client, "/api/ledger/gateway")).json()
    assert "/v2/actor-runs/:id" in {r["path"] for r in anon}
    assert "AbCdEfGh" not in json.dumps(anon)


async def test_public_family_api_returns_label(client: httpx.AsyncClient, ctx: Ctx) -> None:
    label = "Fictional demo family: every person and line is invented"
    ctx.conn.execute("UPDATE families SET label=? WHERE slug='guestbook'", (label,))
    assert (await get(client, "/api/families/guestbook")).json()["family"]["label"] == label
