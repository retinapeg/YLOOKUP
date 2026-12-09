"""The three scoring functions behind hybrid retrieval.

Leo implements these by hand; ``tests/test_retrieval_maths.py`` is the
acceptance test (``python -m pytest -q tests/test_retrieval_maths.py``).
Everything else in retrieval calls them through this module, so nothing
works end to end until they do.

Pure Python is fine (inputs are small); NumPy is also available. Each contract
below is exact, including the edge cases the tests check.
"""

from __future__ import annotations

from typing import List, Mapping, Sequence, Tuple


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Cosine of the angle between two vectors.

        cos(a, b) = (a · b) / (‖a‖ ‖b‖)

    * ``a`` and ``b`` are 1-D sequences of numbers (lists or NumPy arrays).
    * Raise ``ValueError`` if their lengths differ.
    * Return ``0.0`` if either vector has zero norm (no direction to compare).
    * Otherwise the result is in [-1, 1]; return it as a Python ``float``.
    """
    raise NotImplementedError("Leo: implement cosine_similarity")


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
    """
    raise NotImplementedError("Leo: implement bm25_score")


def reciprocal_rank_fusion(
    rankings: Sequence[Sequence[str]], k: int = 60
) -> List[Tuple[str, float]]:
    """Merge several ranked lists of ids into one (Cormack et al., 2009).

        RRF(d) = Σ_{r ∈ rankings, d ∈ r}  1 / (k + rank_r(d))

    * ``rank_r(d)`` is d's 1-based position in ranking r (best = 1).
    * An id missing from a ranking gets nothing from that ranking.
    * Raise ``ValueError`` if an id appears twice in the same ranking.
    * Return every id that appears anywhere as ``(id, score)`` pairs sorted
      by score, highest first; break exact ties by id in ascending string order.
    * No rankings, or only empty ones, gives ``[]``.
    """
    raise NotImplementedError("Leo: implement reciprocal_rank_fusion")
