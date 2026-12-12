"""Cosine similarity, Okapi BM25 and reciprocal rank fusion for hybrid search."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from typing import List, Mapping, Sequence, Tuple

import numpy as np


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Cosine of the angle between two vectors.

        cos(a, b) = (a · b) / (‖a‖ ‖b‖)

    * ``a`` and ``b`` are 1-D sequences of numbers (lists or NumPy arrays).
    * Raise ``ValueError`` for mismatched shapes or non-finite components.
    * Return ``0.0`` if either vector has zero norm (no direction to compare).
    * Otherwise the result is in [-1, 1]; return it as a Python ``float``.
    """
    left = np.asarray(a, dtype=np.float64)
    right = np.asarray(b, dtype=np.float64)
    if left.ndim != 1 or right.ndim != 1 or left.shape != right.shape:
        raise ValueError("cosine requires two vectors of equal length")

    # Scaling each operand preserves direction and avoids overflow or
    # underflow when squaring very large or very small components.
    left_scale = np.abs(left).max(initial=0.0)
    right_scale = np.abs(right).max(initial=0.0)
    if not math.isfinite(left_scale) or not math.isfinite(right_scale):
        raise ValueError("cosine requires finite components")
    if left_scale == 0 or right_scale == 0:
        return 0.0

    left = left / left_scale
    right = right / right_scale
    norm_product = math.sqrt((left @ left) * (right @ right))
    score = float(left @ right) / norm_product
    # Roundoff can put parallel vectors just outside the cosine range.
    return min(1.0, max(-1.0, score))


def bm25_score(
    query_terms: Sequence[str],
    document_terms: Sequence[str],
    document_frequency: Mapping[str, int],
    document_count: int,
    average_document_length: float,
    k1: float = 1.5,
    b: float = 0.75,
) -> float:
    """Okapi BM25 score of one document for one query.

        score(q, D) = Σ_{t ∈ distinct(q)}  IDF(t) · f(t, D) · (k1 + 1)
                                           / ( f(t, D) + k1 · (1 − b + b · |D| / avgdl) )

        IDF(t) = ln( 1 + (N − n(t) + 0.5) / (n(t) + 0.5) )

    where
      f(t, D) = how many times term t occurs in ``document_terms``,
      |D|     = ``len(document_terms)``,
      avgdl   = ``average_document_length`` (mean |D| over the index),
      N       = ``document_count`` (number of documents in the index),
      n(t)    = ``document_frequency.get(t, 0)`` (documents containing t).

    * Each *distinct* query term counts once: ``["fee", "fee"]`` scores the
      same as ``["fee"]``.
    * A term that does not occur in the document contributes 0.
    * This IDF ("BM25+1" / Lucene form) is always positive, even for a term in
      every document.
    * Return ``0.0`` for an empty document or when ``average_document_length``
      is 0.
    * Reject invalid frequencies and non-finite or out-of-range parameters
      (``k1 >= 0``, ``0 <= b <= 1``) with ``ValueError``.
    """
    length = len(document_terms)
    if length == 0 or average_document_length == 0 or len(query_terms) == 0:
        return 0.0
    if not math.isfinite(average_document_length) or average_document_length < 0:
        raise ValueError("average document length must be finite and nonnegative")
    if not math.isfinite(k1) or k1 < 0 or not 0 <= b <= 1:
        raise ValueError("BM25 requires finite k1 >= 0 and 0 <= b <= 1")

    frequencies = Counter(document_terms)
    length_norm = k1 * (1 - b + b * length / average_document_length)
    if not math.isfinite(length_norm):
        raise ValueError("BM25 length normalization must be finite")
    contributions = []
    for term in dict.fromkeys(query_terms):
        frequency = frequencies[term]
        if frequency == 0:
            continue
        n = document_frequency.get(term, 0)
        if not 0 <= n <= document_count:
            raise ValueError("document frequency outside the corpus size")
        idf = math.log1p((document_count - n + 0.5) / (n + 0.5))
        contributions.append(idf * frequency * ((k1 + 1) / (frequency + length_norm)))
    return math.fsum(contributions)


def reciprocal_rank_fusion(
    rankings: Sequence[Sequence[str]], k: int = 60
) -> List[Tuple[str, float]]:
    """Merge several ranked lists of ids into one (Cormack et al., 2009).

        RRF(d) = Σ_{r ∈ rankings, d ∈ r}  1 / (k + rank_r(d))

    * ``rank_r(d)`` is d's 1-based position in ranking r (best = 1).
    * An id missing from a ranking gets nothing from that ranking.
    * Raise ``ValueError`` if an id appears twice in the same ranking or
      the rank offset is negative or non-finite.
    * Return every id that appears anywhere as ``(id, score)`` pairs sorted
      by score, highest first; break exact ties by id in ascending string order.
    * No rankings, or only empty ones, gives ``[]``.
    """
    if not math.isfinite(k) or k < 0:
        raise ValueError("rank offset must be finite and nonnegative")

    contributions = defaultdict(list)
    for ranking in rankings:
        seen = set()
        for rank, item in enumerate(ranking, start=1):
            if item in seen:
                raise ValueError("duplicate id within a ranking")
            seen.add(item)
            contributions[item].append(1.0 / (k + rank))

    # Equal sets of ranks should tie regardless of the order of the lists.
    scores = ((item, math.fsum(parts)) for item, parts in contributions.items())
    return sorted(scores, key=lambda pair: (-pair[1], pair[0]))
