"""The baseline gate: no per-question regression, and at least one gain."""

from __future__ import annotations

from verify_baseline import compare


def q(recall, hit1, mrr):
    return {"recall": recall, "hit1": hit1, "mrr": mrr}


BASE = {"a": q(1.0, 1.0, 1.0), "b": q(0.5, 0.0, 0.5)}


def test_gain_without_regression():
    better, worse = compare(BASE, {"a": q(1.0, 1.0, 1.0), "b": q(0.5, 0.0, 1.0)})
    assert len(better) == 1 and not worse


def test_higher_mean_with_one_regression_is_caught():
    better, worse = compare(BASE, {"a": q(1.0, 0.0, 0.5), "b": q(1.0, 1.0, 1.0)})
    assert better and len(worse) == 2


def test_no_change_has_no_gain():
    assert compare(BASE, BASE) == ([], [])
