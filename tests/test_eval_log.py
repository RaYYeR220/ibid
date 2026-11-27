import json
import types
from pathlib import Path
from typing import Any

import pytest

from eval import common
from eval.common import CostMeter
from eval.footnotes import run as foot
from eval.retell import run as retell_run
from ibid.config import Thresholds
from ibid.gateway import GatewayError
from tests.test_eval_honest import setup_retell_complete
from tests.test_eval_render import FOOT, RETELL, render, run, setup
from tests.test_eval_runners import FakeEmbedder, retell_fixture

TH = Thresholds()


@pytest.fixture(autouse=True)
def clean_secrets() -> Any:
    yield
    common.set_secrets([])


def test_secret_straddling_cut_is_masked() -> None:
    secret = "conn_abcdef123456"
    hexid = "deadbeef" * 5
    common.set_secrets([secret])
    for text, token in (("y" * 140 + " " + hexid + " tail " * 20, hexid), ("y" * 150 + " " + secret + " tail " * 20, secret)):
        msg = common.describe_error(GatewayError("p", 500, text))["message"]
        assert len(msg) <= common.MAX_ERROR_MESSAGE
        assert token[:8] not in msg and token[:12] not in msg
    assert "****" in common.describe_error(GatewayError("p", 500, "z" * 150 + " " + secret))["message"]
    reason = common.reason(GatewayError("p", 500, "z" * 150 + " " + secret))
    assert secret[:8] not in reason


def info_for(path: Path, runner: str, mode: str = "full", reason: str | None = None, run_id: str = "r1") -> common.RunInfo:
    env = {"IBID_EVAL_RERUN_REASON": reason} if reason else {}
    return common.begin_run(path, runner, run_id, mode, cap_usd=2.0, remaining=2.0, env=env)


def test_run_log_appends_and_survives_run_id_reset(tmp_path: Path) -> None:
    log = tmp_path / "eval-runs.jsonl"
    first = info_for(log, "retell", run_id="r1")
    common.finish_run(log, first, {"n": 78, "partial": False, "aborted": None, "methods": {"ibid": {"false_merge": 0.0}}}, 0.4)
    ledger = common.Ledger.load(tmp_path / "b.json", 2.0, "r1")
    ledger.add("retell", 1.0)
    info_for(tmp_path / "eval-runs.jsonl", "retell", reason="prompt fix", run_id="r2")  # new run id, same log
    lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [(r["event"], r["run_id"]) for r in lines] == [("start", "r1"), ("finish", "r1"), ("start", "r2")]
    assert lines[0]["mode"] == "full" and lines[0]["git_sha"] and "git_dirty" in lines[0] and lines[0]["cap_usd"] == 2.0
    assert lines[1]["spent_usd"] == 0.4 and lines[1]["headline"]["n"] == 78
    assert lines[2]["rerun_reason"] == "prompt fix" and lines[2]["attempt"] == 2


def test_rerun_requires_reason(tmp_path: Path) -> None:
    log = tmp_path / "eval-runs.jsonl"
    info_for(log, "retell")
    with pytest.raises(common.RerunError):
        info_for(log, "retell", run_id="other")
    info_for(log, "footnotes")  # another runner has its own count
    info_for(log, "retell", mode="pilot")  # pilots and limited runs are not attempts
    again = info_for(log, "retell", reason="fixed the prompt")
    assert again.attempt == 2 and again.prior_attempts == 1 and again.rerun_reason == "fixed the prompt"


async def test_attempt_counter_in_results_and_readme(conn: Any, tmp_path: Path) -> None:
    log = tmp_path / "eval-runs.jsonl"
    info_for(log, "retell")
    info = info_for(log, "retell", reason="second try")
    rows, deps = retell_fixture(conn)
    res = await retell_run.run_retell(rows, deps, CostMeter(cap_usd=5), TH, meta=info.meta())
    assert res["attempt"] == 2 and res["prior_attempts"] == 1 and res["run_id"] == "r1" and "git_sha" in res
    assert res["git_dirty"] in (True, False) and res["rerun_reason"] == "second try"
    results, readme = setup(tmp_path)
    data = setup_retell_complete()
    data.update(info.meta())
    (results / "retell.json").write_text(json.dumps(data), encoding="utf-8")
    run(results, readme)
    text = readme.read_text(encoding="utf-8")
    assert "full run attempt 2 of this eval" in text and "results/eval-runs.jsonl" in text and "second try" in text


def test_cost_cap_is_configured_cap() -> None:
    m = CostMeter(cap_usd=0.7, configured_cap=2.0)
    m.charge("x", 0.1)
    rep = m.report()
    assert rep["cap_usd"] == 2.0 and rep["remaining_at_start"] == 0.7


def test_preflight_rejects_junk_pilot(tmp_path: Path) -> None:
    ledger = common.Ledger.load(tmp_path / "b.json", 2.0, "x")
    pilot = tmp_path / "p.json"
    good = {"estimated_full_run_usd": 0.5, "n": 3, "partial": False, "aborted": None, "git_sha": "abc1234"}
    pilot.write_text(json.dumps(good), encoding="utf-8")
    common.preflight(ledger, pilot, full_run=True, sha="abc1234")
    for patch in ({"partial": True}, {"aborted": "x"}, {"n": 0}, {"git_sha": "fedcba9"}):
        pilot.write_text(json.dumps({**good, **patch}), encoding="utf-8")
        with pytest.raises(common.BudgetError):
            common.preflight(ledger, pilot, full_run=True, sha="abc1234")


async def test_aborted_run_exit_code(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)

    class Crash:
        async def embed(self, texts: list[str]) -> list[list[float]]:
            raise RuntimeError("boom")

    class Ctx:
        gw = None
        ollama = None
        jev = None
        thresholds = TH
        settings = types.SimpleNamespace(models=types.SimpleNamespace(extract="m"))

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def fake_ctx() -> Any:
        yield Ctx()

    monkeypatch.setattr(common, "live_ctx", fake_ctx)
    monkeypatch.setattr(common, "PineconeEmbedder", lambda gw: Crash())
    args = retell_run.parse_args(["--limit", "2"])
    assert await retell_run.amain(args) == 1
    saved = json.loads((tmp_path / "results" / "scratch-retell.json").read_text(encoding="utf-8"))
    assert saved["aborted"] and saved["partial"] is True
    log = [json.loads(x) for x in (tmp_path / "results" / "eval-runs.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["event"] for r in log] == ["start", "finish"] and log[1]["aborted"] and log[0]["mode"] == "limit"


def test_renderer_checks_dataset_size(tmp_path: Path) -> None:
    results, readme = setup(tmp_path)
    data = setup_retell_complete()
    (results / "retell.json").write_text(json.dumps(data), encoding="utf-8")
    run(results, readme)
    assert "Retell target: met" in readme.read_text(encoding="utf-8")
    data["n_dataset"] = data["n"] = 60
    for m in ("cosine", "llm_judge", "ibid"):
        data["methods"][m]["n_scored"] = 60
    (results / "retell.json").write_text(json.dumps(data), encoding="utf-8")
    run(results, readme)
    assert "Retell target: not evaluable" in readme.read_text(encoding="utf-8")


def test_wording_and_in_sample_disclosure(tmp_path: Path) -> None:
    results, readme = setup(tmp_path)
    foot_res = json.loads(json.dumps(FOOT))
    foot_res["methods"]["ibid"]["n_errors"] = 2
    (results / "footnotes.json").write_text(json.dumps(foot_res), encoding="utf-8")
    run(results, readme)
    text = readme.read_text(encoding="utf-8")
    assert "Ibid steps failed (route, lookup or verdict)" in text and "lookups failed" not in text
    assert "in-sample" in render.NOTES


def test_git_info_falls_back_to_ibid_version(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_git(*a: Any, **k: Any) -> Any:
        raise FileNotFoundError("git")

    monkeypatch.setattr(common.subprocess, "run", no_git)
    monkeypatch.setenv("IBID_VERSION", "abc1234")
    assert common.git_info() == ("abc1234", None)
    monkeypatch.delenv("IBID_VERSION")
    assert common.git_info() == ("unknown", None)


def pilot_with(tmp_path: Path, sha: str) -> Path:
    pilot = tmp_path / "p.json"
    pilot.write_text(
        json.dumps({"estimated_full_run_usd": 0.5, "n": 3, "partial": False, "aborted": None, "git_sha": sha}),
        encoding="utf-8",
    )
    return pilot


def test_preflight_rejects_unknown_sha(tmp_path: Path) -> None:
    ledger = common.Ledger.load(tmp_path / "b.json", 2.0, "x")
    for pilot_sha, current in (("unknown", "unknown"), ("", ""), ("abc1234", "unknown"), ("unknown", "abc1234")):
        with pytest.raises(common.BudgetError):
            common.preflight(ledger, pilot_with(tmp_path, pilot_sha), full_run=True, sha=current)


def test_preflight_matches_short_and_full_sha(tmp_path: Path) -> None:
    ledger = common.Ledger.load(tmp_path / "b.json", 2.0, "x")
    full = "0123456789abcdef0123456789abcdef01234567"
    common.preflight(ledger, pilot_with(tmp_path, full), full_run=True, sha=full[:7])
    common.preflight(ledger, pilot_with(tmp_path, full[:9]), full_run=True, sha=full)
    for pilot_sha, current in ((full[:6], full[:6]), (full[:7], "fedcba9" + full[7:]), ("abc1234", "abc1235")):
        with pytest.raises(common.BudgetError):
            common.preflight(ledger, pilot_with(tmp_path, pilot_sha), full_run=True, sha=current)
