import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("render_readme_numbers", ROOT / "scripts" / "render_readme_numbers.py")
assert spec and spec.loader
render = importlib.util.module_from_spec(spec)
spec.loader.exec_module(render)

RETELL = {
    "n": 78, "n_dataset": 78, "generated_at": "2026-11-27T10:00:00+00:00", "partial": False, "pilot": False, "limit": None, "aborted": None,
    "methods": {
        "cosine": {
            "pooled": {"false_merge": 0.2381, "recall": 0.9, "accuracy": 0.8}, "threshold": 0.71, "false_merge": 0.2,
            "reverse": {"threshold": 0.69, "false_merge": 0.25}, "n_scored": 78, "n_errors": 0,
        },
        "llm_judge": {"false_merge": 0.1, "recall": 0.8, "accuracy": 0.85, "n_scored": 78, "n_errors": 0},
        "ibid": {
            "false_merge": 0.0238, "auto_recall": 0.7, "ask_rate": 0.2,
            "ask_rate_pos": 0.15, "ask_rate_neg": 0.25, "brier": 0.0912, "n_scored": 78, "n_errors": 0,
        },
        "common": {
            "n": 78, "ibid_false_merge": 0.0238, "cosine_pooled_false_merge": 0.2381, "cosine_fm_at_ibid_recall": 0.3,
        },
        "cross_narrator": {"n": 6, "cosine_recall": 1.0, "llm_judge_recall": 0.5, "ibid_auto_recall": 0.5, "ibid_ask_rate": 0.5},
    },
}
FOOT = {
    "n": 52, "n_dataset": 52, "generated_at": "2026-11-27T11:00:00+00:00", "partial": False, "pilot": False, "limit": None, "aborted": None,
    "methods": {
        "llm_memory": {
            "false_contradicts": 0.15, "supported_recall": 0.5, "abstain_rate": 0.1,
            "contradicts_recall": 0.6, "n_errors": 0, "n_scored": 52,
        },
        "ibid": {
            "false_contradicts": 0.0192, "supported_recall": 0.6, "abstain_rate": 0.3,
            "contradicts_recall": 0.5, "n_errors": 0, "n_scored": 52,
        },
        "common": {"n": 52, "ibid_false_contradicts_n": 1, "llm_memory_false_contradicts_n": 8},
    },
}


def setup(tmp_path: Path) -> tuple[Path, Path]:
    results = tmp_path / "results"
    results.mkdir()
    (results / "retell.json").write_text(json.dumps(RETELL), encoding="utf-8")
    (results / "footnotes.json").write_text(json.dumps(FOOT), encoding="utf-8")
    return results, tmp_path / "README.md"


def run(results: Path, readme: Path) -> int:
    return int(render.main(["--results", str(results), "--readme", str(readme)]))


def test_creates_minimal_readme_and_is_idempotent(tmp_path: Path) -> None:
    results, readme = setup(tmp_path)
    assert run(results, readme) == 0
    first = readme.read_text(encoding="utf-8")
    assert first.startswith("# Ibid\n") and render.START in first and render.END in first
    assert run(results, readme) == 0
    assert readme.read_text(encoding="utf-8") == first


def test_numbers_come_from_results_and_targets_are_judged(tmp_path: Path) -> None:
    results, readme = setup(tmp_path)
    run(results, readme)
    text = readme.read_text(encoding="utf-8")
    assert "2.4%" in text and "23.8%" in text and "0.091" in text
    assert "Retell target: met" in text  # 2.4% <= 5% and <= half of 23.8%
    assert "Footnotes target (T3): met" in text
    assert "Incomplete run" not in text


def test_target_not_met_and_text_outside_markers_kept(tmp_path: Path) -> None:
    results, readme = setup(tmp_path)
    bad = json.loads(json.dumps(RETELL))
    bad["methods"]["ibid"]["false_merge"] = 0.12
    (results / "retell.json").write_text(json.dumps(bad), encoding="utf-8")
    readme.write_text(f"# Ibid\n\nintro\n\n{render.START}\nOLDBLOCK\n{render.END}\n\noutro\n", encoding="utf-8")
    run(results, readme)
    text = readme.read_text(encoding="utf-8")
    assert "Retell target: not met" in text and "OLDBLOCK" not in text
    assert text.startswith("# Ibid\n\nintro\n") and text.endswith("\n\noutro\n")


def test_missing_results_and_missing_markers(tmp_path: Path) -> None:
    readme = tmp_path / "README.md"
    assert run(tmp_path / "none", readme) == 0
    assert "not run yet" in readme.read_text(encoding="utf-8")
    readme.write_text("# no markers\n", encoding="utf-8")
    assert run(tmp_path, readme) == 2


def test_pct_formatting() -> None:
    assert render.pct(0.05) == "5.0%" and render.pct(None) == "n/a"
