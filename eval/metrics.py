"""Pure metric math for the evals. No I/O, no providers."""

import math
import re
from collections import Counter
from collections.abc import Sequence
from typing import Any

VERDICTS = ("supports", "contradicts", "unverifiable")


def rate(num: int, den: int) -> float | None:
    return None if den == 0 else num / den


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        raise ValueError("cosine of a zero vector")
    return dot / (na * nb)


def id_number(row_id: str) -> int:
    digits = re.sub(r"\D", "", row_id)
    if not digits:
        raise ValueError(f"id {row_id!r} has no number")
    return int(digits)


def accuracy_at(scores: Sequence[float], labels: Sequence[bool], t: float) -> float:
    return sum((s >= t) == y for s, y in zip(scores, labels, strict=True)) / len(scores)


def tune_threshold(scores: Sequence[float], labels: Sequence[bool]) -> float | None:
    """Threshold t (predict same when score >= t) with the best accuracy on the given set.
    Candidates are the observed scores; ties go to the highest t, the one that merges least."""
    if not scores:
        return None
    best_t = max(scores) + 1e-9
    best_acc = accuracy_at(scores, labels, best_t)
    for t in sorted(set(scores), reverse=True):
        acc = accuracy_at(scores, labels, t)
        if acc > best_acc:
            best_t, best_acc = t, acc
    return best_t


def binary_metrics(predicted: Sequence[bool], labels: Sequence[bool]) -> dict[str, Any]:
    neg = [p for p, y in zip(predicted, labels, strict=True) if not y]
    pos = [p for p, y in zip(predicted, labels, strict=True) if y]
    right = sum(p == y for p, y in zip(predicted, labels, strict=True))
    return {
        "n": len(labels),
        "false_merge": rate(sum(neg), len(neg)),
        "recall": rate(sum(pos), len(pos)),
        "accuracy": rate(right, len(labels)),
    }


def brier(ps: Sequence[float], labels: Sequence[bool]) -> float | None:
    if not ps:
        return None
    return sum((p - float(y)) ** 2 for p, y in zip(ps, labels, strict=True)) / len(ps)


Scored = tuple[int, float, bool]


def cosine_report(scored: Sequence[Scored]) -> dict[str, Any]:
    """scored = (id number, cosine, same_event). Tune on even ids, evaluate on odd; reverse reported;
    pooled = every item predicted with the threshold tuned on the other half."""
    even = [s for s in scored if s[0] % 2 == 0]
    odd = [s for s in scored if s[0] % 2 == 1]

    def run(train: list[Scored], test: list[Scored]) -> dict[str, Any]:
        t = tune_threshold([s[1] for s in train], [s[2] for s in train])
        if t is None or not test:
            return {"threshold": t, "n": len(test), "false_merge": None, "recall": None, "accuracy": None}
        m = binary_metrics([s[1] >= t for s in test], [s[2] for s in test])
        return {"threshold": t, **m}

    forward = run(even, odd)
    reverse = run(odd, even)
    preds: list[bool] = []
    labels: list[bool] = []
    for test, t in ((odd, forward["threshold"]), (even, reverse["threshold"])):
        if t is None:
            continue
        preds += [s[1] >= t for s in test]
        labels += [s[2] for s in test]
    return {**forward, "reverse": reverse, "pooled": binary_metrics(preds, labels)}


def matched_recall_false_merge(
    scores: Sequence[float], labels: Sequence[bool], target_recall: float | None
) -> float | None:
    """False-merge rate of a score threshold set as high as possible while still reaching target_recall."""
    if target_recall is None:
        return None
    pos = sorted((s for s, y in zip(scores, labels, strict=True) if y), reverse=True)
    neg = [s for s, y in zip(scores, labels, strict=True) if not y]
    if not pos or not neg:
        return None
    need = math.ceil(target_recall * len(pos) - 1e-9)
    if need <= 0:
        return 0.0
    t = pos[need - 1]
    return sum(s >= t for s in neg) / len(neg)


def footnote_metrics(rows: Sequence[tuple[str, str]]) -> dict[str, Any]:
    """rows = (truth, predicted) over scored claims, both in VERDICTS."""
    n = len(rows)
    truth_sup = [p for t, p in rows if t == "supports"]
    truth_con = [p for t, p in rows if t == "contradicts"]
    pred_con = [t for t, p in rows if p == "contradicts"]
    false_con = sum(1 for t in pred_con if t != "contradicts")
    confusion: dict[str, dict[str, int]] = {t: {p: 0 for p in VERDICTS} for t in VERDICTS}
    for t, p in rows:
        confusion[t][p] += 1
    return {
        "n_scored": n,
        "false_contradicts_n": false_con,
        "false_contradicts": rate(false_con, n),
        "false_contradicts_of_predicted": rate(false_con, len(pred_con)),
        "supported_recall": rate(sum(p == "supports" for p in truth_sup), len(truth_sup)),
        "contradicts_recall": rate(sum(p == "contradicts" for p in truth_con), len(truth_con)),
        "abstain_rate": rate(sum(1 for _, p in rows if p == "unverifiable"), n),
        "confusion": confusion,
    }


def per_kind(rows: Sequence[tuple[str, str, str]]) -> dict[str, dict[str, Any]]:
    """rows = (kind, truth, predicted)."""
    kinds = Counter(k for k, _, _ in rows)
    return {k: footnote_metrics([(t, p) for kk, t, p in rows if kk == k]) for k in sorted(kinds)}
