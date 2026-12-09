"""Acceptance tests for app/retrieval_maths.py (implemented by hand by Leo).

Expected values are worked by hand in the comments.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from app.retrieval_maths import bm25_score, cosine_similarity, reciprocal_rank_fusion


# --------------------------------------------------------------------------- #
# Cosine similarity


def test_cosine_worked_example():
    # a·b = 4 + 10 + 18 = 32; |a| = √14; |b| = √77; 32 / √1078 = 0.974631846...
    assert cosine_similarity([1, 2, 3], [4, 5, 6]) == pytest.approx(32 / math.sqrt(14 * 77))


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ([1, 0], [0, 1], 0.0),  # orthogonal
        ([1, 1], [2, 2], 1.0),  # same direction, different length
        ([1, 1], [-1, -1], -1.0),  # opposite
        ([0, 0], [1, 2], 0.0),  # zero norm -> 0 by contract
        ([1, 2], [0, 0], 0.0),  # ... whichever side is zero
        ([0, 0], [0, 0], 0.0),
    ],
)
def test_cosine_edge_cases(a, b, expected):
    assert cosine_similarity(a, b) == pytest.approx(expected)


def test_cosine_accepts_numpy_and_returns_python_float():
    value = cosine_similarity(np.array([3.0, 4.0], dtype=np.float32), np.array([4.0, 3.0]))
    assert type(value) is float
    assert value == pytest.approx(24 / 25)  # (12 + 12) / (5 · 5)


def test_cosine_rejects_length_mismatch():
    with pytest.raises(ValueError):
        cosine_similarity([1, 2], [1, 2, 3])


# --------------------------------------------------------------------------- #
# BM25

DF = {"fee": 2, "rate": 1}  # N = 3 documents, avgdl = 3


def test_bm25_worked_example():
    # D = [fee, fee, rate, x], |D| = 4, k1 = 1.5, b = 0.75
    # length norm   = 1.5 · (1 − 0.75 + 0.75 · 4/3) = 1.875
    # IDF(fee)      = ln(1 + (3 − 2 + 0.5)/(2 + 0.5)) = ln 1.6       = 0.4700036
    # IDF(rate)     = ln(1 + (3 − 1 + 0.5)/(1 + 0.5)) = ln(8/3)      = 0.9808293
    # fee  (f = 2)  = 0.4700036 · 2 · 2.5 / (2 + 1.875)              = 0.6064563
    # rate (f = 1)  = 0.9808293 · 1 · 2.5 / (1 + 1.875)              = 0.8528950
    # total                                                          = 1.4593513
    idf_fee, idf_rate = math.log(1.6), math.log(8 / 3)
    expected = idf_fee * 5 / 3.875 + idf_rate * 2.5 / 2.875
    score = bm25_score(["fee", "rate"], ["fee", "fee", "rate", "x"], DF, 3, 3.0)
    assert score == pytest.approx(expected)
    assert score == pytest.approx(1.4593513, abs=1e-6)


def test_bm25_uses_k1():
    # k1 = 2: length norm = 2 · (0.25 + 1) = 2.5
    # fee  = 0.4700036 · 2 · 3 / (2 + 2.5) = 0.6266715
    # rate = 0.9808293 · 1 · 3 / (1 + 2.5) = 0.8407108
    expected = math.log(1.6) * 6 / 4.5 + math.log(8 / 3) * 3 / 3.5
    score = bm25_score(["fee", "rate"], ["fee", "fee", "rate", "x"], DF, 3, 3.0, k1=2.0)
    assert score == pytest.approx(expected)
    assert score == pytest.approx(1.4673823, abs=1e-6)


def test_bm25_repeated_query_terms_count_once():
    document = ["fee", "fee", "rate", "x"]
    assert bm25_score(["fee", "fee", "rate"], document, DF, 3, 3.0) == pytest.approx(
        bm25_score(["fee", "rate"], document, DF, 3, 3.0)
    )


def test_bm25_absent_terms_and_empty_inputs_score_zero():
    assert bm25_score(["carried", "interest"], ["fee", "rate"], DF, 3, 3.0) == 0.0
    assert bm25_score(["fee"], [], DF, 3, 3.0) == 0.0
    assert bm25_score([], ["fee"], DF, 3, 3.0) == 0.0
    assert bm25_score(["fee"], ["fee"], DF, 3, 0.0) == 0.0


def test_bm25_idf_stays_positive_for_a_term_in_every_document():
    # n = N = 3, |D| = avgdl = 1 -> length norm = k1, tf part = 2.5 / 2.5 = 1
    # score = ln(1 + 0.5 / 3.5) = ln(8/7) = 0.1335314
    score = bm25_score(["fee"], ["fee"], {"fee": 3}, 3, 1.0)
    assert score == pytest.approx(math.log(8 / 7))
    assert score > 0


def test_bm25_length_normalization_and_b_parameter():
    short = bm25_score(["fee"], ["fee"], DF, 3, 3.0)
    long = bm25_score(["fee"], ["fee", "a", "b", "c", "d", "e"], DF, 3, 3.0)
    assert long < short  # same term count, longer document scores lower
    # b = 0 switches length normalization off: tf part = 2.5 / (1 + 1.5) = 1
    unnormalized = bm25_score(["fee"], ["fee", "a", "b", "c", "d", "e"], DF, 3, 3.0, b=0)
    assert unnormalized == pytest.approx(math.log(1.6))


def test_bm25_rarer_terms_weigh_more_and_tf_saturates():
    rare = bm25_score(["rate"], ["rate", "x"], DF, 3, 2.0)
    common = bm25_score(["fee"], ["fee", "x"], DF, 3, 2.0)
    assert rare > common
    one = bm25_score(["fee"], ["fee"] * 1 + ["x"] * 9, DF, 3, 10.0)
    ten = bm25_score(["fee"], ["fee"] * 10, DF, 3, 10.0)
    assert ten < 10 * one  # term frequency saturates (bounded by IDF · (k1 + 1))
    assert ten < math.log(1.6) * 2.5


# --------------------------------------------------------------------------- #
# Reciprocal rank fusion


def test_rrf_worked_example():
    # k = 60: a = 1/61; b = 1/62 + 1/61; c = 1/63 + 1/62; d = 1/63
    fused = reciprocal_rank_fusion([["a", "b", "c"], ["b", "c", "d"]])
    assert [item for item, _ in fused] == ["b", "c", "a", "d"]
    scores = dict(fused)
    assert scores["b"] == pytest.approx(1 / 62 + 1 / 61)
    assert scores["c"] == pytest.approx(1 / 63 + 1 / 62)
    assert scores["a"] == pytest.approx(1 / 61)
    assert scores["d"] == pytest.approx(1 / 63)


def test_rrf_ties_break_by_id_and_k_is_used():
    # k = 0: a = 1/1 + 1/2 = 1.5 and b = 1/2 + 1/1 = 1.5 -> tie -> "a" first
    assert reciprocal_rank_fusion([["b", "a"], ["a", "b"]], k=0) == [("a", 1.5), ("b", 1.5)]
    assert [item for item, _ in reciprocal_rank_fusion([["y"], ["x"]])] == ["x", "y"]


def test_rrf_single_ranking_preserves_order_and_empty_inputs():
    assert [item for item, _ in reciprocal_rank_fusion([["c", "a", "b"]])] == ["c", "a", "b"]
    assert reciprocal_rank_fusion([]) == []
    assert reciprocal_rank_fusion([[], []]) == []


def test_rrf_rejects_duplicates_within_one_ranking():
    with pytest.raises(ValueError):
        reciprocal_rank_fusion([["a", "a", "b"]])
