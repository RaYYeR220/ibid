import sqlite3

from ibid.config import Thresholds
from ibid.pipeline import privacy
from tests.fakes import FakeJev

TH = Thresholds()


def action(conn: sqlite3.Connection, did: int) -> str | None:
    return conn.execute("SELECT action FROM decisions WHERE id=?", (did,)).fetchone()["action"]


async def test_gate_holds_at_threshold(conn: sqlite3.Connection) -> None:
    jev = FakeJev(conn, {"privacy": 0.50})
    d = await privacy.gate(jev, TH, "The surgery", "I was in hospital for weeks", ("story", 1))
    assert (d.held, d.p) == (True, 0.50)
    assert action(conn, d.decision_id) == "hold"


async def test_gate_passes_below_threshold(conn: sqlite3.Connection) -> None:
    jev = FakeJev(conn, {"privacy": 0.49})
    d = await privacy.gate(jev, TH, "The flood", "the river rose", ("story", 1))
    assert d.held is False
    assert action(conn, d.decision_id) == "auto"


async def test_gate_sends_only_title_and_text(conn: sqlite3.Connection) -> None:
    jev = FakeJev(conn, {"privacy": 0.1})
    await privacy.gate(jev, TH, "T", "body words", ("story", 7))
    call = jev.calls[0]
    assert list(call["questions"]) == ["privacy"]
    assert call["state"] == {"title": "T", "text": "body words"}
    assert call["subject"] == ("story", 7)
    assert "body words" not in call["questions"]["privacy"]["instructions"]
