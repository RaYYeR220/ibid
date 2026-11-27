import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest

from eval import common, metrics
from eval.common import CostMeter
from eval.footnotes import run as foot
from eval.retell import run as retell_run
from ibid.config import Thresholds
from ibid.gateway import GatewayError
from ibid.redact import mask_text
from ibid.sources import Found, SourceDeps
from tests.fakes import FakeJev, FakeOllama
from tests.test_eval_render import FOOT, RETELL, render, run, setup
from tests.test_eval_runners import FakeEmbedder, claim_row, foot_deps, pair, retell_fixture

TH = Thresholds()


@pytest.fixture(autouse=True)
def clean_secrets() -> Any:
    yield
    common.set_secrets([])
ROOT = Path(__file__).resolve().parent.parent


def test_t3_judged_from_count_and_baseline(tmp_path: Path) -> None:
    rows = [("supports", "contradicts")] * 2 + [("supports", "supports")] * 3
    assert metrics.footnote_metrics(rows)["false_contradicts_n"] == 2
    results, readme = setup(tmp_path)

    def verdict(ibid_n: int, mem_n: int) -> str:
        res = json.loads(json.dumps(FOOT))
        res["partial"] = False
        res["methods"]["ibid"]["n_errors"] = 0
        res["methods"]["common"] = {"n": 52, "ibid_false_contradicts_n": ibid_n, "llm_memory_false_contradicts_n": mem_n}
        (results / "footnotes.json").write_text(json.dumps(res), encoding="utf-8")
        run(results, readme)
        return readme.read_text(encoding="utf-8")

    assert "Footnotes target (T3): met" in verdict(2, 5)
    assert "Footnotes target (T3): not met" in verdict(3, 9)  # over 2
    assert "Footnotes target (T3): not met" in verdict(2, 2)  # not strictly below the baseline


def test_stored_errors_are_masked(conn: sqlite3.Connection) -> None:
    secret = "conn_abcdef123456"
    hexid = "a1b2c3d4" * 6
    common.set_secrets([secret])

    class Boom:
        async def chat_json(self, *a: Any, **k: Any) -> Any:
            raise GatewayError("ollama", 500, f"bad {secret} and {hexid} " + "x" * 400)

    rows, deps = retell_fixture(conn)
    deps.ollama = Boom()
    import asyncio

    res = asyncio.run(retell_run.run_retell(rows[:1], deps, CostMeter(cap_usd=5), TH))
    text = json.dumps(res)
    assert secret not in text and hexid not in text and "****3456" in text
    err = res["per_item"][0]["errors"]["llm_judge"]
    assert err["type"] == "GatewayError" and err["provider"] == "ollama" and err["status"] == 500
    assert len(err["message"]) <= 200
    assert "****3456" in mask_text(f"x {secret}", [secret])


async def test_limited_run_not_rendered_as_complete(conn: sqlite3.Connection, tmp_path: Path) -> None:
    rows, deps = retell_fixture(conn)
    res = await retell_run.run_retell(rows[:2], deps, CostMeter(cap_usd=5), TH, n_dataset=78, limit=2)
    assert res["n_dataset"] == 78 and res["limit"] == 2 and res["pilot"] is False and res["aborted"] is None
    results, readme = setup(tmp_path)
    (results / "retell.json").write_text(json.dumps(res), encoding="utf-8")
    run(results, readme)
    text = readme.read_text(encoding="utf-8")
    assert "Retell target: not evaluable" in text and "Incomplete run" in text

    class A:
        limit = 5
        pilot = False

    assert str(common.default_out("retell", A())) .replace("\\", "/") == "results/scratch-retell.json"
    A.limit, A.pilot = None, True
    assert str(common.default_out("retell", A())).replace("\\", "/") == "results/scratch-pilot-retell.json"
    A.pilot = False
    assert str(common.default_out("retell", A())).replace("\\", "/") == "results/retell.json"


@pytest.mark.parametrize("patch", [{"partial": True}, {"pilot": True}, {"limit": 3}, {"n": 70}, {"aborted": "x"}])
def test_partial_run_targets_not_evaluable(tmp_path: Path, patch: dict[str, Any]) -> None:
    results, readme = setup(tmp_path)
    res = json.loads(json.dumps(RETELL))
    res.update({"partial": False, "pilot": False, "limit": None, "aborted": None})
    for m in ("cosine", "llm_judge", "ibid"):
        res["methods"][m]["n_scored"] = res["n"]
        res["methods"][m]["n_errors"] = 0
    res["methods"]["common"] = {
        "n": 78, "ibid_false_merge": 0.02, "cosine_pooled_false_merge": 0.2, "cosine_fm_at_ibid_recall": 0.3,
    }
    (results / "retell.json").write_text(json.dumps(res), encoding="utf-8")
    run(results, readme)
    assert "Retell target: met" in readme.read_text(encoding="utf-8")  # control: complete run is judged
    res.update(patch)
    (results / "retell.json").write_text(json.dumps(res), encoding="utf-8")
    run(results, readme)
    assert "Retell target: not evaluable" in readme.read_text(encoding="utf-8")


def test_unscored_method_makes_run_incomplete(tmp_path: Path) -> None:
    results, readme = setup(tmp_path)
    res = json.loads(json.dumps(RETELL))
    res.update({"partial": False, "pilot": False, "limit": None, "aborted": None})
    for m in ("cosine", "llm_judge", "ibid"):
        res["methods"][m]["n_scored"] = res["n"]
        res["methods"][m]["n_errors"] = 0
    res["methods"]["ibid"]["n_scored"] = 70
    res["methods"]["common"] = {"n": 70, "ibid_false_merge": 0.0, "cosine_pooled_false_merge": 0.2, "cosine_fm_at_ibid_recall": 0.3}
    (results / "retell.json").write_text(json.dumps(res), encoding="utf-8")
    run(results, readme)
    assert "Retell target: not evaluable" in readme.read_text(encoding="utf-8")


def test_budget_shared_across_runners(tmp_path: Path) -> None:
    path = tmp_path / ".eval-budget.json"
    a = common.Ledger.load(path, cap_usd=2.0, run_id="r1")
    a.add("retell", 1.5)
    b = common.Ledger.load(path, cap_usd=2.0, run_id="r1")
    assert b.spent == pytest.approx(1.5) and b.remaining() == pytest.approx(0.5)
    with pytest.raises(common.BudgetError):
        b.require(1.0)
    b.require(0.4)
    b.add("footnotes", 0.2)
    assert common.Ledger.load(path, 2.0, "r1").spent == pytest.approx(1.7)
    assert common.Ledger.load(path, 2.0, "r2").spent == 0.0  # a new run id starts a new budget
    pilot = tmp_path / "pilot.json"
    with pytest.raises(common.BudgetError):  # a full run needs a pilot estimate first
        common.preflight(b, pilot, full_run=True)
    pilot.write_text(
        json.dumps({"estimated_full_run_usd": 1.0, "n": 3, "partial": False, "aborted": None, "git_sha": "abc1234"}),
        encoding="utf-8",
    )
    with pytest.raises(common.BudgetError):
        common.preflight(b, pilot, full_run=True, sha="abc1234")
    common.preflight(b, pilot, full_run=False)


async def test_paid_timeout_not_retried(conn: sqlite3.Connection) -> None:
    class Slow:
        calls = 0

        async def chat_json(self, *a: Any, **k: Any) -> Any:
            Slow.calls += 1
            raise httpx.ReadTimeout("slow")

    rows, deps = retell_fixture(conn)
    deps.ollama = Slow()
    res = await retell_run.run_retell(rows[:1], deps, CostMeter(cap_usd=5), TH)
    assert Slow.calls == 1
    assert res["per_item"][0]["errors"]["llm_judge"]["type"] == "ReadTimeout"
    assert not hasattr(common, "retry_on_timeout")


async def test_unexpected_exception_writes_partial(conn: sqlite3.Connection, tmp_path: Path) -> None:
    rows, deps = retell_fixture(conn)

    class Crash(FakeEmbedder):
        n = 0

        async def embed(self, texts: list[str]) -> list[list[float]]:
            Crash.n += 1
            if Crash.n == 2:
                raise RuntimeError("secret conn_abcdef123456 exploded")
            return await super().embed(texts)

    common.set_secrets(["conn_abcdef123456"])
    deps.embedder = Crash(deps.embedder.vectors)  # type: ignore[attr-defined]
    out = tmp_path / "r.json"
    res = await retell_run.run_retell(rows, deps, CostMeter(cap_usd=5), TH, out=out)
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["partial"] is True and saved["n"] == 1 and "RuntimeError" in saved["aborted"]
    assert "abcdef123456" not in json.dumps(saved) and res["aborted"] == saved["aborted"]


async def test_comparisons_use_common_items(conn: sqlite3.Connection) -> None:
    rows, deps = retell_fixture(conn)
    deps.ollama = FakeOllama([{"same_event": True}] * 4)
    # the cosine embed fails for pair 2 only: it must drop out of the common set
    vecs = deps.embedder.vectors  # type: ignore[attr-defined]
    del vecs["b2"]
    res = await retell_run.run_retell(rows, deps, CostMeter(cap_usd=5), TH)
    m = res["methods"]
    assert m["cosine"]["n_scored"] == 3 and m["ibid"]["n_scored"] == 4
    assert m["cosine"]["n_errors"] == 1 and m["ibid"]["n_errors"] == 0
    assert m["common"]["n"] == 3
    assert m["common"]["ibid_false_merge"] == 0.0  # pair 2 (p=0.6) excluded; pair 4 (p=0.05) is the negative

    async def ok(claim: Any, d: Any) -> list[Found]:
        return [Found("era5", "u", "ERA5", None, "80 mm of rain.", None, {})]

    class MemBoom:
        async def chat_json(self, *a: Any, **k: Any) -> Any:
            raise GatewayError("ollama", 500, "down")

    foot.LOOKUPS["weather"], saved = ok, foot.LOOKUPS["weather"]
    try:
        d = foot_deps(conn, {"route": ("weather", 0.9), "verdict_e": ("supports", 0.95)}, [])
        d.ollama = MemBoom()
        fres = await foot.run_footnotes([claim_row(1, "supports")], d, CostMeter(cap_usd=5), TH)
    finally:
        foot.LOOKUPS["weather"] = saved
    assert fres["methods"]["common"]["n"] == 0
    assert fres["methods"]["llm_memory"]["n_errors"] == 1 and fres["methods"]["ibid"]["n_errors"] == 0


def test_matched_recall_false_merge() -> None:
    scores = [0.9, 0.8, 0.7, 0.6, 0.5, 0.4]
    labels = [True, True, False, True, False, False]
    # recall 2/3 needs threshold 0.8: no negative at or above it
    assert metrics.matched_recall_false_merge(scores, labels, 2 / 3) == 0.0
    # recall 1.0 needs threshold 0.6: negative 0.7 is above it -> 1 of 3
    assert metrics.matched_recall_false_merge(scores, labels, 1.0) == pytest.approx(1 / 3)
    assert metrics.matched_recall_false_merge(scores, labels, None) is None


FORBIDDEN = ("KINDMARK", "NOTESMARK", "DETAILMARK", "EVIDMARK")


async def test_no_label_or_metadata_reaches_any_method(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    row = pair(1, True, "KINDMARK")
    row.update({"notes": "NOTESMARK", "new_details_in_b": ["DETAILMARK"]})
    seen: list[str] = []

    class Spy(FakeEmbedder):
        async def embed(self, texts: list[str]) -> list[list[float]]:
            seen.append(json.dumps(texts))
            return await super().embed(texts)

    jev = FakeJev(conn, {"retell_": 0.9})
    ollama = FakeOllama([{"same_event": True}])
    deps = retell_run.RetellDeps(Spy({"a1": [1, 0], "b1": [1, 0]}), ollama, jev, "m")
    await retell_run.run_retell([row], deps, CostMeter(cap_usd=5), TH)
    seen += [json.dumps(c["messages"]) for c in ollama.calls] + [json.dumps(c) for c in jev.calls]
    assert all(f not in s for s in seen for f in FORBIDDEN)
    assert "same_event" not in json.dumps(jev.calls)
    assert "Wendell" in json.dumps(ollama.calls[0]["messages"])  # narrator names reach the judge too

    async def ok(claim: Any, d: Any) -> list[Found]:
        return [Found("era5", "u", "ERA5", None, "Rain record.", None, {})]

    monkeypatch.setitem(foot.LOOKUPS, "weather", ok)
    crow = claim_row(1, "supports", "KINDMARK")
    crow.update({"notes": "NOTESMARK", "evidence": {"value": "EVIDMARK"}, "truth": "supports"})
    d = foot_deps(conn, {"route": ("weather", 0.9), "verdict_e": ("supports", 0.95)}, [{"verdict": "supports"}])
    assert foot.to_claim(crow, 1).kind is None
    await foot.run_footnotes([crow], d, CostMeter(cap_usd=5), TH)
    blob = json.dumps([c["messages"] for c in d.ollama.calls]) + json.dumps(d.jev.calls)
    assert all(f not in blob for f in FORBIDDEN)
    assert '"truth"' not in blob


def test_render_constants_match_targets_md() -> None:
    targets = (ROOT / "eval" / "TARGETS.md").read_text(encoding="utf-8")
    for text in (render.T1_TEXT, render.T2_TEXT, render.T3_TEXT):
        assert text in targets
    assert f"{render.RETELL_FM_MAX * 100:.1f}%" in render.T1_TEXT
    assert render.FOOTNOTE_FC_MAX_N == 2 and "2 of 52" in render.T3_TEXT


def test_readme_notes_and_dataset_docs() -> None:
    notes = render.NOTES
    assert "title" in notes and "extracted claims" in notes and "1964" in notes
    docs = (ROOT / "eval" / "DATASETS.md").read_text(encoding="utf-8")
    assert "1964" in docs and "retell.jsonl" not in docs.replace("dataset.jsonl", "") and "claims.jsonl" not in docs
    assert docs.count("# Ibid eval datasets") == 1


def setup_retell_complete() -> dict[str, Any]:
    res = json.loads(json.dumps(RETELL))
    res.update({"partial": False, "pilot": False, "limit": None, "aborted": None, "n": 78, "n_dataset": 78})
    return res
