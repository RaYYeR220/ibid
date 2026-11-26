import json
import sqlite3

import httpx
import pytest
import respx

from ibid.gateway import GATEWAY_BASE, GatewayClient, GatewayUpstreamError
from ibid.providers.jev import ChoiceResult, Jev, JevFormatError

URL = f"{GATEWAY_BASE}/typesafe/tc1/v1/systemone"


@pytest.fixture
async def jev(conn: sqlite3.Connection):
    async with GatewayClient(conn=conn, ids={"typesafe": "tc1"}) as gw:
        yield Jev(gw, conn)


def envelope(answers: dict) -> dict:
    return {"model": "jev-latest", "answers": answers, "usage": {"input_tokens": 1, "output_tokens": 1}}


@respx.mock
async def test_jev_noul_request_shape(jev: Jev) -> None:
    route = respx.post(URL).respond(200, json=envelope({"retell": {"type": "noul", "noul": 0.9}}))
    r = await jev.noul("retell", "Is it ok?", {"text": "hi"}, ("chapter", 3))
    body = json.loads(route.calls[0].request.content)
    assert body["model"] == "jev-latest"
    assert body["state"] == {"text": "hi"}
    assert body["questions"]["retell"] == {"type": "noul", "instructions": "Is it ok?"}
    assert r.p == 0.9


@respx.mock
async def test_jev_choice_parses_probabilities(jev: Jev) -> None:
    ans = {
        "route": {
            "type": "choice",
            "choice": "weather",
            "confidence": 0.72,
            "probabilities": {"weather": 0.8, "news": 0.2},
        }
    }
    route = respx.post(URL).respond(200, json=envelope(ans))
    r = await jev.choice("route", "Where?", {"weather": "w", "news": "n"}, "state", ("call", 1))
    assert isinstance(r, ChoiceResult)
    assert r.label == "weather"
    assert r.confidence == 0.72
    assert r.probabilities == {"weather": 0.8, "news": 0.2}
    q = json.loads(route.calls[0].request.content)["questions"]["route"]
    assert q["type"] == "choice" and q["criteria"] == {"weather": "w", "news": "n"}


@respx.mock
async def test_jev_records_decision_row(jev: Jev, conn: sqlite3.Connection) -> None:
    ans = {
        "a": {"type": "noul", "noul": 0.3},
        "b": {"type": "choice", "choice": "x", "confidence": 0.6, "probabilities": {"x": 0.7, "y": 0.3}},
    }
    respx.post(URL).respond(200, json=envelope(ans))
    res = await jev.ask_many(
        {
            "a": {"type": "noul", "instructions": "?"},
            "b": {"type": "choice", "instructions": "?", "criteria": {"x": "1", "y": "2"}},
        },
        "s",
        ("chapter", 7),
    )
    rows = conn.execute(
        "SELECT id, kind, subject_type, subject_id, request_json, response_json, p, confidence, action "
        "FROM decisions ORDER BY kind"
    ).fetchall()
    assert [r["kind"] for r in rows] == ["a", "b"]
    a, b = rows
    assert (a["subject_type"], a["subject_id"], a["p"], a["confidence"], a["action"]) == (
        "chapter",
        7,
        0.3,
        None,
        None,
    )
    assert (b["p"], b["confidence"]) == (0.7, 0.6)
    assert json.loads(a["response_json"]) == ans["a"]
    assert set(json.loads(a["request_json"])["questions"]) == {"a", "b"}
    assert res["a"].decision_id == a["id"] and res["b"].decision_id == b["id"]

    jev.record_action(a["id"], "auto")
    assert conn.execute("SELECT action FROM decisions WHERE id=?", (a["id"],)).fetchone()[0] == "auto"
    with pytest.raises(ValueError):
        jev.record_action(a["id"], "bogus")


@respx.mock
async def test_jev_missing_answer_raises_and_writes_nothing(jev: Jev, conn: sqlite3.Connection) -> None:
    respx.post(URL).respond(200, json=envelope({"other": {"type": "noul", "noul": 0.5}}))
    with pytest.raises(JevFormatError):
        await jev.noul("retell", "?", "s", ("chapter", 1))
    assert conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 0


@respx.mock
async def test_jev_choice_label_not_in_probabilities_raises(jev: Jev) -> None:
    ans = {"r": {"type": "choice", "choice": "z", "confidence": 0.5, "probabilities": {"x": 1.0}}}
    respx.post(URL).respond(200, json=envelope(ans))
    with pytest.raises(JevFormatError):
        await jev.choice("r", "?", {"x": "1"}, "s", ("call", 1))


@respx.mock
async def test_jev_gateway_error_propagates(jev: Jev, conn: sqlite3.Connection) -> None:
    respx.post(URL).mock(return_value=httpx.Response(502, text="bad gateway"))
    with pytest.raises(GatewayUpstreamError):
        await jev.noul("retell", "?", "s", ("chapter", 1))
    assert conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 0


@respx.mock
async def test_ask_many_records_through_db_run(conn: sqlite3.Connection) -> None:
    runs: list[int] = []

    async def db_run(fn):  # type: ignore[no-untyped-def]
        runs.append(1)
        return fn(conn)

    answers = {"a": {"type": "noul", "noul": 0.4}, "b": {"type": "noul", "noul": 0.6}}
    respx.post(URL).respond(200, json=envelope(answers))
    async with GatewayClient(ids={"typesafe": "tc1"}) as gw:
        jev = Jev(gw, conn, db_run=db_run)
        out = await jev.ask_many(
            {"a": {"type": "noul", "instructions": "A?"}, "b": {"type": "noul", "instructions": "B?"}}, {}, ("x", 1)
        )
    assert runs == [1]
    rows = conn.execute("SELECT id, kind, p FROM decisions ORDER BY id").fetchall()
    assert [(r["kind"], r["p"]) for r in rows] == [("a", 0.4), ("b", 0.6)]
    assert [out["a"].decision_id, out["b"].decision_id] == [r["id"] for r in rows]
