import pytest

from eval import metrics


def test_binary_metrics_false_merge_and_recall() -> None:
    labels = [True, True, True, False, False, False, False]
    pred = [True, True, False, True, False, False, False]
    m = metrics.binary_metrics(pred, labels)
    assert m["false_merge"] == pytest.approx(1 / 4)
    assert m["recall"] == pytest.approx(2 / 3)
    assert m["accuracy"] == pytest.approx(5 / 7)


def test_rates_are_none_without_a_denominator() -> None:
    m = metrics.binary_metrics([True], [True])
    assert m["false_merge"] is None and m["recall"] == 1.0


def test_brier() -> None:
    assert metrics.brier([0.9, 0.2], [True, False]) == pytest.approx((0.01 + 0.04) / 2)
    assert metrics.brier([], []) is None


def test_cosine() -> None:
    assert metrics.cosine([1, 0], [1, 0]) == pytest.approx(1.0)
    assert metrics.cosine([1, 0], [0, 1]) == pytest.approx(0.0)
    with pytest.raises(ValueError):
        metrics.cosine([0, 0], [1, 1])


def test_tune_threshold_best_accuracy_and_tie_goes_high() -> None:
    scores = [0.9, 0.8, 0.4, 0.3]
    labels = [True, True, False, False]
    t = metrics.tune_threshold(scores, labels)
    assert t == 0.8  # 0.8 and 0.5-ish tie on accuracy 1.0; the highest candidate wins
    assert metrics.accuracy_at(scores, labels, t) == 1.0
    assert metrics.tune_threshold([], []) is None


def test_tune_threshold_can_predict_nothing_same() -> None:
    t = metrics.tune_threshold([0.9, 0.8], [False, False])
    assert t is not None and t > 0.9


def test_cosine_report_tunes_on_even_and_tests_on_odd() -> None:
    scored = [
        (2, 0.95, True), (4, 0.90, True), (6, 0.50, False), (8, 0.40, False),  # even: threshold 0.90
        (1, 0.92, True), (3, 0.91, False), (5, 0.30, False), (7, 0.20, False),  # odd
    ]
    rep = metrics.cosine_report(scored)
    assert rep["threshold"] == 0.90
    assert rep["n"] == 4
    assert rep["false_merge"] == pytest.approx(1 / 3)  # id 3 scores 0.91 >= 0.90
    assert rep["recall"] == 1.0
    assert rep["reverse"]["threshold"] == 0.92
    assert rep["reverse"]["recall"] == pytest.approx(0.5)  # even ids: 0.95 >= 0.92 yes, 0.90 no
    assert rep["pooled"]["n"] == 8


def test_cosine_report_reverse_numbers() -> None:
    scored = [(2, 0.95, True), (4, 0.90, True), (6, 0.50, False), (8, 0.40, False), (1, 0.92, True), (3, 0.91, False)]
    rep = metrics.cosine_report(scored)
    assert rep["reverse"]["threshold"] == 0.92
    assert rep["reverse"]["recall"] == pytest.approx(0.5)
    assert rep["reverse"]["false_merge"] == 0.0


def test_id_number() -> None:
    assert metrics.id_number("r012") == 12 and metrics.id_number("c001") == 1


def test_footnote_metrics_confusion_and_rates() -> None:
    rows = [
        ("supports", "supports"), ("supports", "contradicts"), ("supports", "unverifiable"),
        ("contradicts", "contradicts"), ("unverifiable", "unverifiable"), ("unverifiable", "supports"),
    ]
    m = metrics.footnote_metrics(rows)
    assert m["n_scored"] == 6
    assert m["false_contradicts"] == pytest.approx(1 / 6)
    assert m["false_contradicts_of_predicted"] == pytest.approx(1 / 2)
    assert m["supported_recall"] == pytest.approx(1 / 3)
    assert m["contradicts_recall"] == 1.0
    assert m["abstain_rate"] == pytest.approx(2 / 6)
    assert m["confusion"]["supports"] == {"supports": 1, "contradicts": 1, "unverifiable": 1}


def test_per_kind_splits() -> None:
    out = metrics.per_kind([("weather", "supports", "supports"), ("price", "contradicts", "supports")])
    assert set(out) == {"price", "weather"}
    assert out["weather"]["supported_recall"] == 1.0
