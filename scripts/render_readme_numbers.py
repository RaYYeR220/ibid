"""Rewrite the numbers block of README.md from results/*.json. Nothing is typed by hand.

    uv run python scripts/render_readme_numbers.py [--results results] [--readme README.md]

The block sits between <!-- ibid:numbers:start --> and <!-- ibid:numbers:end -->. A missing README is created
with a title line and the markers. Running it twice gives the same file. Targets are judged only for a complete
run: not partial, not a pilot, no --limit, every dataset item scored by every method."""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

START = "<!-- ibid:numbers:start -->"
END = "<!-- ibid:numbers:end -->"
MINIMAL = f"# Ibid\n\n{START}\n{END}\n"

# These sentences are copied word for word into eval/TARGETS.md (a test keeps them equal).
RETELL_FM_MAX = 0.05
RETELL_FM_VS_COSINE = 0.5
FOOTNOTE_FC_MAX_N = 2
T1_TEXT = "Ibid false-merge rate ≤ 5.0%"
T2_TEXT = "Ibid false-merge rate ≤ half of the cosine baseline's false-merge rate"
T3_TEXT = "Ibid false-contradicts ≤ 2 of 52 AND strictly below the LLM-memory baseline"

EXPECTED_DATASET = {"retell": 78, "footnotes": 52}

NOTES = (
    "Eval notes: Ibid's retell state is built without a story title or summary (the eval stories have none), so "
    "Ibid is slightly handicapped against production. The cosine false-merge rate at Ibid's auto-merge recall is "
    "computed in-sample (threshold picked on the same pairs it is scored on), which is generous to cosine. The footnotes eval scores extracted claims, not full "
    "tellings; extracting claims from a telling is not evaluated. The \"newspaper\" kind includes events after 1964, "
    "and Wikipedia stands in for the newspaper archive. Costs in the results are estimates from per-call rates; "
    "check the provider balances before and after a run."
)


def pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:.1f}%"


def num(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.3f}"


def mark(ok: bool | None) -> str:
    return "not evaluable" if ok is None else ("met" if ok else "not met")


def load(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def incomplete_reasons(res: dict[str, Any], methods: tuple[str, ...], expected: int) -> list[str]:
    why: list[str] = []
    if res.get("n_dataset") != expected:
        why.append(f"dataset has {res.get('n_dataset')} items, pre-registered {expected}")
    if res.get("partial"):
        why.append("partial run")
    if res.get("pilot"):
        why.append("pilot run")
    if res.get("limit") is not None:
        why.append(f"limited to {res['limit']} items")
    if res.get("aborted"):
        why.append("aborted")
    if res["n"] != res.get("n_dataset"):
        why.append(f"{res['n']} of {res.get('n_dataset')} items run")
    for m in methods:
        scored = res["methods"][m].get("n_scored")
        if scored != res["n"]:
            why.append(f"{m} scored {scored} of {res['n']}")
    return why


def header(res: dict[str, Any], why: list[str]) -> list[str]:
    lines = [f"{res['n']} of {res.get('n_dataset', res['n'])} items, generated {res['generated_at']}."]
    if res.get("attempt") is not None:
        line = f"This is full run attempt {res['attempt']} of this eval — every attempt is listed in results/eval-runs.jsonl."
        if res.get("rerun_reason"):
            line += f" Reason for the rerun: {res['rerun_reason']}"
        lines += ["", line]
    if why:
        lines += ["", f"Incomplete run ({'; '.join(why)}): targets are not evaluable."]
    return lines


def judged(ok: bool | None, why: list[str]) -> bool | None:
    return None if why else ok


def render_retell(res: dict[str, Any]) -> list[str]:
    m = res["methods"]
    cos, judge, ibid, com = m["cosine"], m["llm_judge"], m["ibid"], m["common"]
    why = incomplete_reasons(res, ("cosine", "llm_judge", "ibid"), EXPECTED_DATASET["retell"])
    fm = ibid["false_merge"]
    base = com["cosine_pooled_false_merge"]
    t1 = judged(None if fm is None else fm <= RETELL_FM_MAX, why)
    t2 = judged(
        None if com["ibid_false_merge"] is None or base is None else com["ibid_false_merge"] <= RETELL_FM_VS_COSINE * base,
        why,
    )
    both = None if t1 is None or t2 is None else (t1 and t2)
    cross = m["cross_narrator"]
    fwd, rev = cos, cos["reverse"]
    return [
        "### Retelling: same story or a different one?",
        "",
        *header(res, why),
        "",
        "| Method | Scored (errors) | False merges | Merged (recall) | Sent to review |",
        "|---|---|---|---|---|",
        f"| Cosine of embeddings (tuned threshold, cross-fitted) | {cos['n_scored']} ({cos['n_errors']}) "
        f"| {pct(cos['pooled']['false_merge'])} | {pct(cos['pooled']['recall'])} | none |",
        f"| Single LLM yes/no | {judge['n_scored']} ({judge['n_errors']}) | {pct(judge['false_merge'])} "
        f"| {pct(judge['recall'])} | none |",
        f"| Ibid (Jev, auto above the ask band) | {ibid['n_scored']} ({ibid['n_errors']}) | {pct(fm)} "
        f"| {pct(ibid['auto_recall'])} | {pct(ibid['ask_rate'])} |",
        "",
        f"Cosine thresholds: {num(fwd['threshold'])} tuned on even ids (false merges {pct(fwd['false_merge'])} on odd ids), "
        f"{num(rev['threshold'])} tuned on odd ids (false merges {pct(rev['false_merge'])} on even ids). At Ibid's "
        f"auto-merge recall, cosine would make {pct(com['cosine_fm_at_ibid_recall'])} false merges.",
        "",
        f"Ibid sends {pct(ibid['ask_rate_pos'])} of same-story pairs and {pct(ibid['ask_rate_neg'])} of "
        f"different-story pairs to the family for review. Brier score of Jev's probability: {num(ibid['brier'])}. "
        f"Same story told by a different narrator ({cross['n']} pairs): Ibid auto-merges "
        f"{pct(cross['ibid_auto_recall'])}, cosine {pct(cross['cosine_recall'])}, LLM yes/no "
        f"{pct(cross['llm_judge_recall'])}.",
        "",
        f"T1 ({T1_TEXT}): {mark(t1)}. T2 ({T2_TEXT}, on the {com['n']} pairs both scored: Ibid "
        f"{pct(com['ibid_false_merge'])}, cosine {pct(base)}): {mark(t2)}. Retell target: {mark(both)}. "
        f"Ibid still auto-merges {pct(ibid['auto_recall'])} of same-story pairs and sends "
        f"{pct(ibid['ask_rate'])} of pairs to review.",
    ]


def render_footnotes(res: dict[str, Any]) -> list[str]:
    m = res["methods"]
    mem, ibid, com = m["llm_memory"], m["ibid"], m["common"]
    why = incomplete_reasons(res, ("llm_memory", "ibid"), EXPECTED_DATASET["footnotes"])
    n = com["ibid_false_contradicts_n"]
    ok = judged(n <= FOOTNOTE_FC_MAX_N and n < com["llm_memory_false_contradicts_n"], why)
    lines = [
        "### Footnotes: what the record says",
        "",
        *header(res, why),
        "",
        "| Method | Scored (errors) | False \"contradicts\" | Supported claims confirmed | Abstains |",
        "|---|---|---|---|---|",
        f"| LLM from memory | {mem['n_scored']} ({mem['n_errors']}) | {pct(mem['false_contradicts'])} "
        f"| {pct(mem['supported_recall'])} | {pct(mem['abstain_rate'])} |",
        f"| Ibid (route, public record, verdict) | {ibid['n_scored']} ({ibid['n_errors']}) "
        f"| {pct(ibid['false_contradicts'])} | {pct(ibid['supported_recall'])} | {pct(ibid['abstain_rate'])} |",
        "",
        f"Ibid catches {pct(ibid['contradicts_recall'])} of the claims the record contradicts "
        f"(LLM from memory: {pct(mem['contradicts_recall'])}).",
    ]
    if ibid["n_errors"]:
        lines += ["", f"{ibid['n_errors']} Ibid steps failed (route, lookup or verdict) and are not counted as verdicts (listed in `results/footnotes.json`)."]
    lines += [
        "",
        f"T3 ({T3_TEXT}; on the {com['n']} claims both scored: Ibid {n}, LLM from memory "
        f"{com['llm_memory_false_contradicts_n']}). Footnotes target (T3): {mark(ok)}. Ibid still confirms "
        f"{pct(ibid['supported_recall'])} of supported claims and abstains on {pct(ibid['abstain_rate'])}.",
    ]
    return lines


def render(results: Path) -> str:
    retell = load(results / "retell.json")
    foot = load(results / "footnotes.json")
    blocks = [
        render_retell(retell) if retell else ["Retelling eval: not run yet."],
        render_footnotes(foot) if foot else ["Footnotes eval: not run yet."],
        [NOTES],
    ]
    return "\n\n".join("\n".join(b) for b in blocks)


def apply(readme_text: str, block: str) -> str:
    start = readme_text.find(START)
    end = readme_text.find(END)
    if start == -1 or end == -1 or end < start:
        raise ValueError(f"README.md needs the markers {START} and {END}")
    return f"{readme_text[: start + len(START)]}\n{block}\n{readme_text[end:]}"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Render eval numbers into README.md")
    root = Path(__file__).resolve().parent.parent
    p.add_argument("--results", type=Path, default=root / "results")
    p.add_argument("--readme", type=Path, default=root / "README.md")
    args = p.parse_args(argv)
    text = args.readme.read_text(encoding="utf-8") if args.readme.is_file() else MINIMAL
    try:
        new = apply(text, render(args.results))
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    args.readme.write_text(new, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
