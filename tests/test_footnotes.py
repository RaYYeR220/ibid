import sqlite3
from datetime import date
from typing import Any

import pytest

from ibid.config import Thresholds
from ibid.gateway import GatewayUpstreamError
from ibid.models import Claim
from ibid.pipeline import claims, route, verify
from ibid.sources import weather
from ibid.sources import LOOKUPS, Found, SourceDeps
from tests.fakes import FakeJev, FakeOllama

TH = Thresholds()
SUBJECT = ("claim", 1)
CLAIM = Claim(id=1, story_id=1, text="it rained all day", kind="weather", when_text="1955-08-18", where_text="Stroudsburg, PA")


def found(source: str = "web", excerpt: str = "Heavy rain fell. More followed.", published: str | None = "1955-08-18") -> Found:
    return Found(source, "https://x.test", "Diane flood", published, excerpt, None, {})


def action(conn: sqlite3.Connection, did: int) -> str | None:
    return conn.execute("SELECT action FROM decisions WHERE id=?", (did,)).fetchone()["action"]


def probs(s: float, c: float, u: float) -> dict[str, float]:
    return {"supports": s, "contradicts": c, "unrelated": u}


async def test_route_low_confidence_skips(conn: sqlite3.Connection) -> None:
    jev = FakeJev(conn, {"route": ("weather", 0.59)})
    r = await route.choose(jev, TH, CLAIM, SUBJECT)
    assert (r.label, r.act) == ("weather", False)
    assert action(conn, r.decision_id) == "skip"


async def test_route_acts_and_state(conn: sqlite3.Connection) -> None:
    jev = FakeJev(conn, {"route": ("weather", 0.6)})
    r = await route.choose(jev, TH, CLAIM, SUBJECT)
    assert r.act and action(conn, r.decision_id) == "auto"
    assert jev.calls[0]["state"] == {"claim": "it rained all day", "when": "1955-08-18", "where": "Stroudsburg, PA"}


async def test_route_skip_label_never_acts(conn: sqlite3.Connection) -> None:
    r = await route.choose(FakeJev(conn, {"route": ("skip", 0.95)}), TH, CLAIM, SUBJECT)
    assert not r.act


async def test_route_criteria_cover_six_labels(conn: sqlite3.Connection) -> None:
    jev = FakeJev(conn, {"route": ("web", 0.9)})
    await route.choose(jev, TH, CLAIM, SUBJECT)
    q = jev.calls[0]["questions"]["route"]
    assert set(q["criteria"]) == {"weather", "newspaper", "web", "place", "price", "skip"}
    assert CLAIM.text not in q["instructions"]


async def test_no_evidence_no_footnote(conn: sqlite3.Connection) -> None:
    jev = FakeJev(conn)
    assert await verify.judge(jev, TH, CLAIM, [], SUBJECT) is None
    assert jev.calls == []


async def test_supports_at_070(conn: sqlite3.Connection) -> None:
    jev = FakeJev(conn, {"verdict_e": {"supports": 0.7, "contradicts": 0.1, "unrelated": 0.2}})
    d = await verify.judge(jev, TH, CLAIM, [found()], SUBJECT)
    assert d is not None and d.verdict == "supports" and d.p == 0.7
    assert d.text == "Diane flood, 1955-08-18: Heavy rain fell. More followed."
    assert action(conn, d.decision_id) == "auto"


async def test_contradicts_needs_085(conn: sqlite3.Connection) -> None:
    jev = FakeJev(conn, {"verdict_e": ("contradicts", 0.84)})
    d = await verify.judge(jev, TH, CLAIM, [found()], SUBJECT)
    assert d is not None and d.verdict == "context"
    jev2 = FakeJev(conn, {"verdict_e": ("contradicts", 0.85)})
    d2 = await verify.judge(jev2, TH, CLAIM, [found()], SUBJECT)
    assert d2 is not None and d2.verdict == "contradicts"


async def test_contradicts_without_context_is_none(conn: sqlite3.Connection) -> None:
    jev = FakeJev(conn, {"verdict_e": {"supports": 0.0, "contradicts": 0.45, "unrelated": 0.55}})
    assert await verify.judge(jev, TH, CLAIM, [found()], SUBJECT) is None


async def test_contradiction_wording_is_gentle() -> None:
    text = verify.footnote_text(CLAIM, found(), "contradicts", "Walt")
    assert text == "The record says: Heavy rain fell. More followed. Walt remembers it differently."
    assert not any(w in text.lower() for w in ("wrong", "incorrect", "false"))
    assert "“" not in text and CLAIM.text not in text


def test_banned_word_in_excerpt_falls_back() -> None:
    f = found(excerpt="Reports of a flood were false.")
    for verdict in ("supports", "contradicts", "context"):
        text = verify.footnote_text(CLAIM, f, verdict, "Walt")  # type: ignore[arg-type]
        assert text == "Diane flood, 1955-08-18."


def test_footnote_omits_published_when_none() -> None:
    f = found(published=None)
    assert verify.footnote_text(CLAIM, f, "supports", "Walt") == "Diane flood: Heavy rain fell. More followed."


def test_excerpt_trimmed_at_word_boundary() -> None:
    f = found(excerpt="word " * 100)
    text = verify.footnote_text(CLAIM, f, "context", "Walt")
    assert len(text.split(": ", 1)[1]) <= 220 and not text.endswith(" ")


async def test_loc_search_never_supports(conn: sqlite3.Connection) -> None:
    jev = FakeJev(conn, {"verdict_e": {"supports": 0.99, "contradicts": 0.0, "unrelated": 0.01}})
    d = await verify.judge(jev, TH, CLAIM, [found("loc_search")], SUBJECT)
    assert d is not None and d.verdict == "context"
    jev2 = FakeJev(conn, {"verdict_e": ("contradicts", 0.99)})
    d2 = await verify.judge(jev2, TH, CLAIM, [found("loc_search")], SUBJECT)
    assert d2 is not None and d2.verdict == "context"


async def test_judge_picks_strongest_item(conn: sqlite3.Connection) -> None:
    jev = FakeJev(
        conn,
        {
            "verdict_e0": probs(0.75, 0.05, 0.2),
            "verdict_e1": probs(0.9, 0.0, 0.1),
            "verdict_e2": probs(0.0, 0.0, 1.0),
        },
    )
    d = await verify.judge(jev, TH, CLAIM, [found(), found(), found()], SUBJECT)
    assert d is not None and d.found_index == 1 and d.verdict == "supports"
    actions = [r["action"] for r in conn.execute("SELECT action FROM decisions ORDER BY id")]
    assert actions == ["skip", "auto", "skip"]
    q = jev.calls[0]["questions"]
    assert set(q) == {"verdict_e0", "verdict_e1", "verdict_e2"}
    assert jev.calls[0]["state"]["evidence"]["e1"]["excerpt"] == "Heavy rain fell. More followed."
    assert "Heavy rain" not in q["verdict_e1"]["instructions"]


async def test_source_failure_propagates(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(claim: Claim, deps: SourceDeps) -> list[Found]:
        raise GatewayUpstreamError("apify", 502, "down")

    monkeypatch.setitem(LOOKUPS, "weather", boom)
    jev = FakeJev(conn)
    with pytest.raises(GatewayUpstreamError):
        await verify.check_claim(jev, TH, CLAIM, "weather", SourceDeps(http=None), SUBJECT)  # type: ignore[arg-type]
    assert jev.calls == []


async def test_check_claim_runs_lookup_then_judge(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    async def ok(claim: Claim, deps: SourceDeps) -> list[Found]:
        return [found()]

    monkeypatch.setitem(LOOKUPS, "web", ok)
    jev = FakeJev(conn, {"verdict_e": ("supports", 0.9)})
    items, draft = await verify.check_claim(jev, TH, CLAIM, "web", SourceDeps(http=None), SUBJECT)  # type: ignore[arg-type]
    assert len(items) == 1 and draft is not None and draft.verdict == "supports"


def draft_reply(**kw: Any) -> dict[str, Any]:
    return {"text": "x", "kind": "weather", "when_text": "1955-08", "where_text": "Stroudsburg, PA", **kw}


async def test_extract_returns_drafts() -> None:
    ollama = FakeOllama([[draft_reply(text="rain in August"), draft_reply(kind="price", when_text=None)]])
    out = await claims.extract(ollama, "m", "story", "Walt", "Stroudsburg, PA")
    assert [(c.text, c.kind, c.when_text) for c in out] == [
        ("rain in August", "weather", "1955-08"),
        ("x", "price", None),
    ]
    assert "Stroudsburg, PA" in ollama.calls[0]["messages"][0]["content"]


async def test_extract_drops_unknown_kind() -> None:
    ollama = FakeOllama([[draft_reply(kind="feeling"), draft_reply(kind="place")]])
    out = await claims.extract(ollama, "m", "story", "Walt", None)
    assert [c.kind for c in out] == ["place"]


async def test_extract_caps_at_six() -> None:
    ollama = FakeOllama([[draft_reply(text=f"c{i}") for i in range(9)]])
    assert len(await claims.extract(ollama, "m", "story", "Walt", None)) == 6


def test_era5_footnote_keeps_the_figure() -> None:
    daily = {
        "time": ["1955-08-17", "1955-08-18", "1955-08-19"],
        "precipitation_sum": [2.0, 80.1, 5.5],
        "snowfall_sum": [0.0, 0.0, 0.0],
        "temperature_2m_max": [24.0, 22.1, 21.0],
        "temperature_2m_min": [18.0, 17.9, 16.0],
    }
    ex = weather._excerpt("Stroudsburg, Pennsylvania, United States", 40.9869, -75.1946, date(1955, 8, 17), date(1955, 8, 19), daily)
    f = Found("era5", "u", "ERA5 reanalysis (Open-Meteo archive)", "1955-08-17", ex, None, {})
    for verdict in ("supports", "contradicts", "context"):
        assert "80.1 mm" in verify.footnote_text(CLAIM, f, verdict, "Walt")  # type: ignore[arg-type]


def test_trim_does_not_split_on_abbreviations() -> None:
    assert verify._trim("On Aug. 18 the Brodhead Creek rose eleven feet.") == "On Aug. 18 the Brodhead Creek rose eleven feet."
    assert verify._trim("Mrs. J. Smith of St. Louis, Pa. reported the rise.") == "Mrs. J. Smith of St. Louis, Pa. reported the rise."


def test_trim_takes_sentences_until_long_enough() -> None:
    long_first = "The river rose past the porch on the night of the great storm. Then it fell. Later still."
    assert verify._trim(long_first) == "The river rose past the porch on the night of the great storm."
    assert verify._trim("Rain fell. It kept falling through the whole night until dawn. Done.") == (
        "Rain fell. It kept falling through the whole night until dawn."
    )


async def test_conflicting_evidence_never_contradicts(conn: sqlite3.Connection) -> None:
    jev = FakeJev(conn, {"verdict_e0": ("supports", 0.72), "verdict_e1": ("contradicts", 0.90)})
    d = await verify.judge(jev, TH, CLAIM, [found(), found()], SUBJECT)
    assert d is not None and d.verdict == "supports" and d.found_index == 0


async def test_subthreshold_contradicts_does_not_block_supports(conn: sqlite3.Connection) -> None:
    jev = FakeJev(conn, {"verdict_e0": ("supports", 0.80), "verdict_e1": ("contradicts", 0.84)})
    d = await verify.judge(jev, TH, CLAIM, [found(), found()], SUBJECT)
    assert d is not None and d.verdict == "supports" and d.found_index == 0


async def test_subthreshold_supports_blocks_contradicts(conn: sqlite3.Connection) -> None:
    jev = FakeJev(conn, {"verdict_e0": ("supports", 0.60), "verdict_e1": ("contradicts", 0.90)})
    d = await verify.judge(jev, TH, CLAIM, [found(), found()], SUBJECT)
    assert d is not None and d.verdict == "context" and d.found_index == 0


def test_banned_inflections_trigger_fallback() -> None:
    f = found(excerpt="The flood was incorrectly reported in town.")
    assert verify.footnote_text(CLAIM, f, "supports", "Walt") == "Diane flood, 1955-08-18."


def test_banned_narrator_name_is_replaced() -> None:
    text = verify.footnote_text(CLAIM, found(), "contradicts", "Wrongway")
    assert text == "The record says: Heavy rain fell. More followed. The narrator remembers it differently."


def test_empty_excerpt_is_citation_only() -> None:
    assert verify.footnote_text(CLAIM, found(excerpt="  "), "supports", "Walt") == "Diane flood, 1955-08-18."


def test_title_fallback_uses_human_source_name() -> None:
    f = Found("loc_search", "u", "a false alarm", None, "x", None, {})
    assert verify.footnote_text(CLAIM, f, "context", "Walt") == "Chronicling America search: x"
