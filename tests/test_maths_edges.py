"""Numerical and ordering invariants for retrieval scoring."""

import math

import numpy as np
import pytest

from app.retrieval_maths import bm25_score, cosine_similarity, reciprocal_rank_fusion


@pytest.mark.parametrize("magnitude", [1e-300, 1e300, np.finfo(np.float64).max])
def test_cosine_is_scale_invariant_without_mutating_input(magnitude):
    vector = np.array([magnitude, magnitude])
    vector.flags.writeable = False
    assert cosine_similarity(vector, -vector) == pytest.approx(-1.0)
    assert cosine_similarity(vector, [0, 1]) == pytest.approx(1 / math.sqrt(2))


def test_cosine_empty_and_invalid_vectors():
    assert cosine_similarity([], []) == 0.0
    with pytest.raises(ValueError, match="vectors"):
        cosine_similarity(np.ones((2, 1)), np.ones((2, 1)))
    for invalid in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError, match="finite"):
            cosine_similarity([invalid], [1])


def test_bm25_missing_frequency_defaults_to_zero_and_absent_terms_do_not_contribute():
    score = bm25_score(["a", "missing", "a"], ["a", "a", "other"], {}, 3, 2.0, k1=0)
    assert score == pytest.approx(math.log(8))


def test_bm25_common_term_idf_survives_rounding():
    # 1 + the positive IDF fraction rounds to 1.0 for this size of corpus.
    count = 10**16
    score = bm25_score(["a"], ["a"], {"a": count}, count, 1.0)
    assert score > 0
    assert score == pytest.approx(0.5 / count, abs=1e-30)


def test_bm25_invalid_statistics_do_not_produce_nan_or_negative_scores():
    with pytest.raises(ValueError, match="length"):
        bm25_score(["a"], ["a"], {}, 2, math.nan)
    with pytest.raises(ValueError, match="frequency"):
        bm25_score(["a"], ["a"], {"a": 3}, 2, 1.0)
    with pytest.raises(ValueError, match="k1"):
        bm25_score(["a"], ["a"], {}, 2, 1.0, k1=math.inf)


def test_rrf_equal_ranks_in_different_orders_are_exact_ties():
    # A naive sum gives 1 + 1/2 + 1/6 and 1/2 + 1/6 + 1 different last bits.
    rankings = [
        ["b", "a"],
        ["c", "b", "d", "e", "f", "a"],
        ["a", "g", "h", "i", "j", "b"],
    ]
    fused = reciprocal_rank_fusion(rankings, k=0)
    assert fused[:2] == [("a", 5 / 3), ("b", 5 / 3)]
    assert reciprocal_rank_fusion(rankings[::-1], k=0) == fused


def test_rrf_rejects_duplicate_in_later_ranking_and_negative_offset():
    with pytest.raises(ValueError, match="duplicate"):
        reciprocal_rank_fusion([["a"], ["a", "b", "a"]])
    with pytest.raises(ValueError, match="offset"):
        reciprocal_rank_fusion([["a"]], k=-1)
