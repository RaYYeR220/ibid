"""Retell eval: does a method treat two tellings as the same event?

    uv run python -m eval.retell.run [--limit N] [--pilot] [--out results/retell.json]

Methods: cosine of Pinecone llama-text-embed-v2 passage embeddings (threshold tuned on even ids, tested on odd),
a single Ollama yes/no judge, and Ibid (Jev `noul` with the question and state shape of retell.decide, then the
retell_auto / retell_ask thresholds)."""

import argparse
import asyncio
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel

from eval import common, metrics
from eval.common import CostMeter
from ibid.config import Thresholds
from ibid.providers.pinecone import EMBED_MODEL

DATASET = Path(__file__).with_name("dataset.jsonl")
DEFAULT_OUT = Path("results/retell.json")


class Embedder(Protocol):
    async def embed(self, texts: list[str]) -> list[list[float]]: ...


class JudgeOut(BaseModel):
    same_event: bool


@dataclass
class RetellDeps:
    embedder: Embedder
    ollama: Any
    jev: Any
    model: str


def jev_request(row: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """Question name, instructions and state for one pair, the shape retell.decide builds for a single
    candidate: the candidate story holds the earlier telling `a`, the new telling is `b`."""
    sid = "s1"
    state = {
        "new_telling": {"narrator": row["b"]["narrator"], "text": row["b"]["text"]},
        "candidates": {sid: {"title": "", "summary": None, "tellings": [row["a"]["text"]]}},
    }
    instructions = (
        f"Is the new telling about the same real-life event as candidate {sid}? "
        "Retellings may differ in wording, order, numbers and details."
    )
    return f"retell_{sid}", instructions, state


def decision(p: float, thresholds: Thresholds) -> str:
    if p >= thresholds.retell_auto:
        return "merge"
    if p >= thresholds.retell_ask:
        return "ask"
    return "new"


def judge_messages(row: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "role": "system",
            "content": "Decide whether two spoken tellings describe the same real-life event. Retellings may "
            "differ in wording, order, numbers and details; different events can share people, places and words.",
        },
        {
            "role": "user",
            "content": f"Telling 1:\n{row['a']['text']}\n\nTelling 2:\n{row['b']['text']}\n\n"
            "Is it the same event? Answer same_event true or false.",
        },
    ]


async def score_item(row: dict[str, Any], deps: RetellDeps, meter: CostMeter, thresholds: Thresholds, idx: int) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": row["id"],
        "kind": row["kind"],
        "same_event": bool(row["same_event"]),
        "cross_narrator": row["kind"] == "cross_narrator",
        "cosine": None,
        "judge": None,
        "ibid_p": None,
        "ibid_decision": None,
        "errors": {},
    }
    errors: dict[str, str] = item["errors"]

    try:
        meter.charge("embed", common.RATES["embed_call"])
        va, vb = await common.retry_on_timeout(lambda: deps.embedder.embed([row["a"]["text"], row["b"]["text"]]))
        item["cosine"] = metrics.cosine(va, vb)
    except common.ERRORS as exc:
        errors["cosine"] = f"{type(exc).__name__}: {exc}"

    try:
        messages = judge_messages(row)
        meter.llm(" ".join(m["content"] for m in messages))
        out = await common.retry_on_timeout(lambda: deps.ollama.chat_json(messages, deps.model, JudgeOut))
        item["judge"] = bool(out.same_event)
    except common.ERRORS as exc:
        errors["llm_judge"] = f"{type(exc).__name__}: {exc}"

    try:
        name, instructions, state = jev_request(row)
        meter.charge("jev", common.RATES["jev_call"])
        res = await common.retry_on_timeout(lambda: deps.jev.noul(name, instructions, state, ("eval", idx)))
        item["ibid_p"] = res.p
        item["ibid_decision"] = decision(res.p, thresholds)
        deps.jev.record_action(res.decision_id, {"merge": "auto", "ask": "ask", "new": "skip"}[item["ibid_decision"]])
    except common.ERRORS as exc:
        errors["ibid"] = f"{type(exc).__name__}: {exc}"
    return item


def summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
    def have(key: str) -> list[dict[str, Any]]:
        return [i for i in items if i[key] is not None]

    def labels(rows: list[dict[str, Any]]) -> list[bool]:
        return [i["same_event"] for i in rows]

    scored = have("cosine")
    cos = metrics.cosine_report([(metrics.id_number(i["id"]), i["cosine"], i["same_event"]) for i in scored])
    judged = have("judge")
    jm = metrics.binary_metrics([i["judge"] for i in judged], labels(judged))
    ibid_items = have("ibid_p")
    merged = metrics.binary_metrics([i["ibid_decision"] == "merge" for i in ibid_items], labels(ibid_items))
    pos = [i for i in ibid_items if i["same_event"]]
    neg = [i for i in ibid_items if not i["same_event"]]

    def asked(rows: list[dict[str, Any]]) -> float | None:
        return metrics.rate(sum(i["ibid_decision"] == "ask" for i in rows), len(rows))

    cross = [i for i in items if i["cross_narrator"]]

    def recall(rows: list[dict[str, Any]], key: str, test: Any) -> float | None:
        usable = [i for i in rows if i[key] is not None]
        return metrics.rate(sum(test(i) for i in usable), len(usable))

    return {
        "cosine": {
            **cos,
            "n_scored": len(scored),
            "cross_narrator_recall": None,
        },
        "llm_judge": {
            "false_merge": jm["false_merge"],
            "recall": jm["recall"],
            "accuracy": jm["accuracy"],
            "n_scored": len(judged),
        },
        "ibid": {
            "false_merge": merged["false_merge"],
            "auto_recall": merged["recall"],
            "ask_rate": asked(ibid_items),
            "ask_rate_pos": asked(pos),
            "ask_rate_neg": asked(neg),
            "brier": metrics.brier([i["ibid_p"] for i in ibid_items], labels(ibid_items)),
            "n_scored": len(ibid_items),
        },
        "cross_narrator": {
            "n": sum(1 for i in cross if i["same_event"]),
            "llm_judge_recall": recall(cross, "judge", lambda i: i["judge"]),
            "ibid_auto_recall": recall(cross, "ibid_p", lambda i: i["ibid_decision"] == "merge"),
            "ibid_ask_rate": recall(cross, "ibid_p", lambda i: i["ibid_decision"] == "ask"),
        },
    }


def cosine_cross_recall(items: list[dict[str, Any]], cos: dict[str, Any]) -> float | None:
    """Cross-narrator recall of the cosine baseline: each pair is predicted with the threshold tuned on the
    other parity half."""
    hits: list[bool] = []
    for i in items:
        if not i["cross_narrator"] or i["cosine"] is None or not i["same_event"]:
            continue
        half = cos if metrics.id_number(i["id"]) % 2 == 1 else cos["reverse"]
        if half["threshold"] is not None:
            hits.append(i["cosine"] >= half["threshold"])
    return metrics.rate(sum(hits), len(hits))


async def run_retell(
    rows: list[dict[str, Any]], deps: RetellDeps, meter: CostMeter, thresholds: Thresholds
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    partial = False
    for idx, row in enumerate(rows):
        if meter.over():
            partial = True
            break
        items.append(await score_item(row, deps, meter, thresholds, idx))
        meter.end_item("pair")
    methods = summarize(items)
    methods["cosine"]["cross_narrator_recall"] = cosine_cross_recall(items, methods["cosine"])
    methods["cross_narrator"]["cosine_recall"] = methods["cosine"]["cross_narrator_recall"]
    return {
        "n": len(items),
        "n_dataset": len(rows),
        "generated_at": common.now_iso(),
        "partial": partial,
        "models": {"embed": EMBED_MODEL, "llm_judge": deps.model, "jev": getattr(deps.jev, "model", "jev-latest")},
        "thresholds": {"retell_auto": thresholds.retell_auto, "retell_ask": thresholds.retell_ask},
        "cost": meter.report(),
        "methods": methods,
        "per_item": items,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Retell eval")
    p.add_argument("--limit", type=int, default=None, help="first N pairs only")
    p.add_argument("--pilot", action="store_true", help="3 pairs, print the estimated full-run cost")
    p.add_argument("--out", type=Path, default=None)
    return p.parse_args(argv)


async def amain(args: argparse.Namespace) -> int:
    rows = common.load_rows(DATASET)
    total = len(rows)
    if args.pilot:
        rows = common.pilot_rows(rows, common.PILOT_ITEMS, lambda r: "same" if r["same_event"] else "different")
    elif args.limit is not None:
        rows = rows[: args.limit]
    out = args.out or (Path("results/pilot-retell.json") if args.pilot else DEFAULT_OUT)
    meter = CostMeter(cap_usd=common.cap_from_env())
    async with common.live_ctx() as ctx:
        deps = RetellDeps(common.PineconeEmbedder(ctx.gw), ctx.ollama, ctx.jev, ctx.settings.models.extract)  # type: ignore[arg-type]
        result = await run_retell(rows, deps, meter, ctx.thresholds)
    if args.pilot:
        result["pilot"] = True
        est = meter.estimate_full({"pair": total})
        result["estimated_full_run_usd"] = round(est, 4)
        print(f"pilot: {result['n']} pairs, spent ~${meter.spent:.4f}, estimated full run ({total} pairs) ~${est:.2f}")
    common.write_json(out, result)
    errs = sum(len(i["errors"]) for i in result["per_item"])
    print(f"wrote {out} (n={result['n']}, partial={result['partial']}, method errors={errs}, cost ~${meter.spent:.4f})")
    return 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(amain(parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
