"""Rewrite the numbers block of README.md from results/*.json. Nothing is typed by hand.

    uv run python scripts/render_readme_numbers.py [--results results] [--readme README.md]

The block sits between <!-- ibid:numbers:start --> and <!-- ibid:numbers:end -->. A missing README is created
with a title line and the markers. Running it twice gives the same file."""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

START = "<!-- ibid:numbers:start -->"
END = "<!-- ibid:numbers:end -->"
MINIMAL = f"# Ibid\n\n{START}\n{END}\n"

RETELL_FM_MAX = 0.05
RETELL_FM_VS_COSINE = 0.5
FOOTNOTE_FC_MAX = 0.03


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


def header(res: dict[str, Any]) -> str:
    flag = " Partial run (cost cap reached)." if res.get("partial") else ""
    return f"{res['n']} of {res.get('n_dataset', res['n'])} items, generated {res['generated_at']}.{flag}"


def retell_targets(m: dict[str, Any]) -> tuple[bool | None, bool | None]:
    fm = m["ibid"]["false_merge"]
    base = m["cosine"]["pooled"]["false_merge"]
    t1 = None if fm is None else fm <= RETELL_FM_MAX
    t2 = None if fm is None or base is None else fm <= RETELL_FM_VS_COSINE * base
    return t1, t2


def render_retell(res: dict[str, Any]) -> list[str]:
    m = res["methods"]
    cos, judge, ibid = m["cosine"], m["llm_judge"], m["ibid"]
    t1, t2 = retell_targets(m)
    both = None if t1 is None or t2 is None else (t1 and t2)
    cross = m["cross_narrator"]
    return [
        "### Retelling: same story or a different one?",
        "",
        header(res),
        "",
        "| Method | False merges | Merged (recall) | Sent to review |",
        "|---|---|---|---|",
        f"| Cosine of embeddings (tuned threshold, cross-fitted) | {pct(cos['pooled']['false_merge'])} "
        f"| {pct(cos['pooled']['recall'])} | none |",
        f"| Single LLM yes/no | {pct(judge['false_merge'])} | {pct(judge['recall'])} | none |",
        f"| Ibid (Jev, auto above the ask band) | {pct(ibid['false_merge'])} | {pct(ibid['auto_recall'])} "
        f"| {pct(ibid['ask_rate'])} |",
        "",
        f"Ibid sends {pct(ibid['ask_rate_pos'])} of same-story pairs and {pct(ibid['ask_rate_neg'])} of "
        f"different-story pairs to the family for review. Brier score of Jev's probability: {num(ibid['brier'])}. "
        f"Same story told by a different narrator ({cross['n']} pairs): Ibid auto-merges "
        f"{pct(cross['ibid_auto_recall'])}, cosine {pct(cross['cosine_recall'])}, LLM yes/no "
        f"{pct(cross['llm_judge_recall'])}.",
        "",
        f"Pre-registered targets (`eval/TARGETS.md`): Ibid false-merge rate at most {pct(RETELL_FM_MAX)} "
        f"({mark(t1)}) and at most half of the cosine baseline's {pct(cos['pooled']['false_merge'])} "
        f"({mark(t2)}). Retell target: {mark(both)}.",
    ]


def render_footnotes(res: dict[str, Any]) -> list[str]:
    m = res["methods"]
    mem, ibid = m["llm_memory"], m["ibid"]
    fc = ibid["false_contradicts"]
    ok = None if fc is None else fc <= FOOTNOTE_FC_MAX
    errors = ibid["n_errors"] + mem["n_errors"]
    lines = [
        "### Footnotes: what the record says",
        "",
        header(res),
        "",
        "| Method | False \"contradicts\" | Supported claims confirmed | Abstains |",
        "|---|---|---|---|",
        f"| LLM from memory | {pct(mem['false_contradicts'])} | {pct(mem['supported_recall'])} "
        f"| {pct(mem['abstain_rate'])} |",
        f"| Ibid (route, public record, verdict) | {pct(fc)} | {pct(ibid['supported_recall'])} "
        f"| {pct(ibid['abstain_rate'])} |",
        "",
        f"Ibid catches {pct(ibid['contradicts_recall'])} of the claims the record contradicts "
        f"(LLM from memory: {pct(mem['contradicts_recall'])}).",
    ]
    if errors:
        lines += ["", f"{errors} lookups failed and are not counted as verdicts (listed in `results/footnotes.json`)."]
    lines += [
        "",
        f"Pre-registered target (`eval/TARGETS.md`): Ibid false-\"contradicts\" rate at most {pct(FOOTNOTE_FC_MAX)}: "
        f"{mark(ok)}.",
    ]
    return lines


def render(results: Path) -> str:
    blocks: list[list[str]] = []
    retell = load(results / "retell.json")
    foot = load(results / "footnotes.json")
    blocks.append(render_retell(retell) if retell else ["Retelling eval: not run yet."])
    blocks.append(render_footnotes(foot) if foot else ["Footnotes eval: not run yet."])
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
