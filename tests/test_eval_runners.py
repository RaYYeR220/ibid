import asyncio
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest

from eval import common
from eval.common import CostMeter
from eval.footnotes import run as foot
from eval.retell import run as retell_run
from ibid.config import Thresholds
from ibid.models import Narrator
from ibid.pipeline import retell
from ibid.pipeline.memory import Candidate
from ibid.pipeline.segment import StoryUnit
from ibid.providers.jev import NoulResult
from ibid.sources import Found, SourceDeps, SourceError
from tests.fakes import FakeJev, FakeOllama

TH = Thresholds()
ROOT = Path(__file__).resolve().parent.parent


class FakeEmbedder:
    def __init__(self, vectors: dict[str, list[float]]) -> None:
        self.vectors = vectors

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self.vectors[t] for t in texts]


class PairJev(FakeJev):
    """noul answers keyed by the new telling's text."""

    def __init__(self, conn: sqlite3.Connection, by_text: dict[str, float]) -> None:
        super().__init__(conn)
        self.by_text = by_text

    async def noul(self, name: str, instructions: str, state: Any, subject: tuple[str, int]) -> NoulResult:
        self.answers = {name: self.by_text[state["new_telling"]["text"]]}
        return await super().noul(name, instructions, state, subject)


def pair(i: int, same: bool, kind: str = "same_narrator") -> dict[str, Any]:
    return {
        "id": f"r{i:03d}",
        "a": {"narrator": "Wendell", "text": f"a{i}"},
        "b": {"narrator": "Wendell", "text": f"b{i}"},
        "same_event": same,
        "kind": kind,
    }


def retell_fixture(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], retell_run.RetellDeps]:
    rows = [pair(1, True), pair(2, False, "hard_neg:x"), pair(3, True, "cross_narrator"), pair(4, False, "easy_neg")]
    vecs = {
        "a1": [1, 0], "b1": [1, 0], "a2": [1, 0], "b2": [0.6, 0.8],
        "a3": [1, 0], "b3": [0.8, 0.6], "a4": [1, 0], "b4": [0, 1],
    }
    jev = PairJev(conn, {"b1": 0.95, "b2": 0.6, "b3": 0.7, "b4": 0.05})
    ollama = FakeOllama([{"same_event": True}, {"same_event": False}, {"same_event": True}, {"same_event": False}])
    return rows, retell_run.RetellDeps(FakeEmbedder(vecs), ollama, jev, "m")


async def test_retell_runner_end_to_end(conn: sqlite3.Connection) -> None:
    rows, deps = retell_fixture(conn)
    res = await retell_run.run_retell(rows, deps, CostMeter(cap_usd=5), TH)
    assert res["n"] == 4 and res["partial"] is False
    ibid = res["methods"]["ibid"]
    assert ibid["false_merge"] == 0.0 and ibid["auto_recall"] == 0.5
    assert ibid["ask_rate"] == 0.5 and ibid["ask_rate_pos"] == 0.5 and ibid["ask_rate_neg"] == 0.5
    assert ibid["brier"] == pytest.approx((0.05**2 + 0.6**2 + 0.3**2 + 0.05**2) / 4)
    assert res["methods"]["llm_judge"]["false_merge"] == 0.0
    cross = res["methods"]["cross_narrator"]
    assert cross["n"] == 1 and cross["ibid_auto_recall"] == 0.0 and cross["ibid_ask_rate"] == 1.0
    item = res["per_item"][0]
    assert "a1" not in json.dumps(item) and item["ibid_decision"] == "merge"
    assert conn.execute("SELECT COUNT(*) c FROM decisions").fetchone()["c"] == 4
    json.dumps(res)


def test_jev_request_matches_retell_decide(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO families(id, slug, name) VALUES(1, 'f', 'F')")
    conn.execute("INSERT INTO narrators(id, family_id, name) VALUES(1, 1, 'Wendell')")
    conn.execute("INSERT INTO calls(id, narrator_id, direction, status) VALUES(1, 1, 'out', 'done')")
    conn.execute("INSERT INTO stories(id, family_id, title, summary) VALUES(1, 1, 't', 's')")
    conn.execute("INSERT INTO tellings(story_id, call_id, narrator_id, text) VALUES(1, 1, 1, 'a1')")
    jev = FakeJev(conn, {"retell_": 0.1})
    asyncio.run(
        retell.decide(conn, jev, TH, StoryUnit("T", "b1", 0.0, 1.0), [Candidate(1, 0.9)], Narrator(1, 1, "Wendell"), 1)
    )
    real = jev.calls[0]
    name, instructions, state = retell_run.jev_request(pair(1, True))
    assert list(real["questions"]) == [name]
    assert real["questions"][name]["instructions"] == instructions
    assert real["state"]["new_telling"] == state["new_telling"]
    assert real["state"]["candidates"]["s1"].keys() == state["candidates"]["s1"].keys()
    assert real["state"]["candidates"]["s1"]["tellings"] == state["candidates"]["s1"]["tellings"]


async def test_retell_cost_cap_writes_partial(conn: sqlite3.Connection, tmp_path: Path) -> None:
    rows, deps = retell_fixture(conn)
    meter = CostMeter(cap_usd=0.01)  # a pair costs ~0.006: the cap is reached after two
    res = await retell_run.run_retell(rows, deps, meter, TH)
    assert res["partial"] is True and 0 < res["n"] < 4
    assert res["cost"]["cap_usd"] == 0.01
    out = tmp_path / "results" / "retell.json"
    common.write_json(out, res)
    assert json.loads(out.read_text(encoding="utf-8"))["partial"] is True


async def test_retell_method_error_is_recorded_not_scored(conn: sqlite3.Connection) -> None:
    rows, deps = retell_fixture(conn)
    deps.ollama = FakeOllama(["not json"] * 8)
    res = await retell_run.run_retell(rows, deps, CostMeter(cap_usd=5), TH)
    assert res["methods"]["llm_judge"]["n_scored"] == 0
    assert "llm_judge" in res["per_item"][0]["errors"]
    assert res["methods"]["ibid"]["n_scored"] == 4


async def test_paid_call_retried_once_only_on_timeout() -> None:
    calls = 0

    async def flaky() -> str:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("slow")

    with pytest.raises(httpx.ReadTimeout):
        await common.retry_on_timeout(flaky)
    assert calls == 2

    other = 0

    async def broken() -> str:
        nonlocal other
        other += 1
        raise SourceError("loc", 500, "boom")

    with pytest.raises(SourceError):
        await common.retry_on_timeout(broken)
    assert other == 1


def claim_row(i: int, truth: str, kind: str = "weather") -> dict[str, Any]:
    return {"id": f"c{i:03d}", "claim": f"claim {i}", "kind": kind, "where": "Here", "when": "1955-08-18", "truth": truth}


def foot_deps(conn: sqlite3.Connection, answers: dict[str, Any], replies: list[Any]) -> foot.FootnoteDeps:
    return foot.FootnoteDeps(FakeOllama(replies), FakeJev(conn, answers), SourceDeps(http=None), "m")  # type: ignore[arg-type]


async def test_footnotes_source_error_is_error_not_verdict(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(claim: Any, deps: Any) -> list[Found]:
        raise SourceError("era5", 503, "down")

    async def ok(claim: Any, deps: Any) -> list[Found]:
        return [Found("era5", "u", "ERA5", None, "80 mm of rain.", None, {})]

    answers = {"route": ("weather", 0.9), "verdict_e": ("supports", 0.95)}
    monkeypatch.setitem(foot.LOOKUPS, "weather", boom)
    deps = foot_deps(conn, answers, [{"verdict": "supports"}])
    res = await foot.run_footnotes([claim_row(1, "supports")], deps, CostMeter(cap_usd=5), TH)
    ibid = res["methods"]["ibid"]
    assert ibid["n_errors"] == 1 and ibid["n_scored"] == 0
    assert ibid["errors"][0]["id"] == "c001" and "era5" in ibid["errors"][0]["error"]
    assert res["per_item"][0]["ibid"] is None
    assert res["methods"]["llm_memory"]["n_scored"] == 1

    monkeypatch.setitem(foot.LOOKUPS, "weather", ok)
    deps = foot_deps(conn, answers, [{"verdict": "contradicts"}])
    res = await foot.run_footnotes([claim_row(2, "supports")], deps, CostMeter(cap_usd=5), TH)
    assert res["per_item"][0]["ibid"] == "supports"
    assert res["methods"]["ibid"]["supported_recall"] == 1.0
    assert res["methods"]["llm_memory"]["false_contradicts"] == 1.0


async def test_footnotes_skip_route_and_context_map_to_unverifiable(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def ok(claim: Any, deps: Any) -> list[Found]:
        return [Found("era5", "u", "ERA5", None, "Weather record.", None, {})]

    monkeypatch.setitem(foot.LOOKUPS, "weather", ok)
    answers: dict[str, Any] = {
        "route": ("skip", 0.9),
        "verdict_e": {"supports": 0.2, "contradicts": 0.2, "unrelated": 0.1},
    }
    deps = foot_deps(conn, answers, [{"verdict": "unverifiable"}] * 2)
    res = await foot.run_footnotes([claim_row(1, "unverifiable", "none")], deps, CostMeter(cap_usd=5), TH)
    assert res["per_item"][0]["ibid"] == "unverifiable"
    assert res["per_item"][0]["ibid_detail"]["acted"] is False
    assert res["methods"]["ibid"]["unrouted"] == 1
    deps.jev.answers["route"] = ("weather", 0.9)
    res = await foot.run_footnotes([claim_row(2, "supports")], deps, CostMeter(cap_usd=5), TH)
    assert res["per_item"][0]["ibid_detail"]["draft"] == "context"
    assert res["per_item"][0]["ibid"] == "unverifiable"
    assert res["methods"]["ibid"]["abstain_rate"] == 1.0


async def test_footnotes_cost_cap_partial(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    async def none(claim: Any, deps: Any) -> list[Found]:
        return []

    monkeypatch.setitem(foot.LOOKUPS, "weather", none)
    deps = foot_deps(conn, {"route": ("weather", 0.9)}, [{"verdict": "supports"}] * 5)
    rows = [claim_row(i, "supports") for i in range(1, 6)]
    res = await foot.run_footnotes(rows, deps, CostMeter(cap_usd=0.02), TH)
    assert res["partial"] is True and 0 < res["n"] < 5


def test_pilot_rows_round_robin_kinds() -> None:
    rows = [
        claim_row(1, "supports"), claim_row(2, "supports"),
        claim_row(3, "supports", "price"), claim_row(4, "supports", "web"),
    ]
    picked = common.pilot_rows(rows, 3, lambda r: r["kind"])
    assert [r["kind"] for r in picked] == ["weather", "price", "web"]


def test_estimate_full_uses_per_group_mean() -> None:
    m = CostMeter()
    m.charge("x", 0.10)
    m.end_item("web")
    m.charge("x", 0.0)
    m.end_item("weather")
    assert m.estimate_full({"web": 10, "weather": 20, "price": 2}) == pytest.approx(1.0 + 0.0 + 2 * 0.05)


def test_cap_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IBID_EVAL_MAX_USD", raising=False)
    assert common.cap_from_env() == 2.0
    monkeypatch.setenv("IBID_EVAL_MAX_USD", "0.5")
    assert common.cap_from_env() == 0.5


def test_dataset_has_no_walt_and_expected_sizes() -> None:
    for rel in ("eval/retell/dataset.jsonl", "eval/footnotes/dataset.jsonl", "eval/DATASETS.md", "eval/TARGETS.md"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert not re.search(r"\bWalt\b", text), rel
    assert len(common.load_rows(ROOT / "eval/retell/dataset.jsonl")) == 78
    assert len(common.load_rows(ROOT / "eval/footnotes/dataset.jsonl")) == 52
    assert "Wendell" in (ROOT / "eval/retell/dataset.jsonl").read_text(encoding="utf-8")
