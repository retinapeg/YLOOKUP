"""Independent scoring for the synthetic RAG comparison.

Only the scorer sees labels and decoy locations. A plausible scalar is insufficient
for grounded credit. Its citation must resolve inside the exact supplied context.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Mapping, Optional, Sequence

from app.ingestion import cell_in_range
from app.models import SourceChunk

from .metrics import latency_metrics, normalize_text, rate


RECALL_CUTOFFS = (1, 3, 5)
NUMERIC_KINDS = {"money", "percent", "multiple"}


def _squash(text: str) -> str:
    return " ".join(text.split())


def chunk_covers(chunk: SourceChunk, gold: Mapping) -> bool:
    """The original retrieval contract: correct file plus page/text or cell range."""
    if chunk.source != gold["file"]:
        return False
    if "page" in gold:
        contains = gold.get("contains")
        return chunk.page == gold["page"] and (
            contains is None or _squash(str(contains)) in _squash(chunk.text)
        )
    return (
        chunk.sheet == gold["sheet"]
        and chunk.cell_range is not None
        and cell_in_range(gold["cell"], chunk.cell_range)
    )


def first_covering_rank(chunks: Sequence[SourceChunk], gold: Sequence[Mapping]) -> Optional[int]:
    for rank, chunk in enumerate(chunks, start=1):
        if any(chunk_covers(chunk, location) for location in gold):
            return rank
    return None


def _sheet_quote(chunk: SourceChunk, cell: str, quote: str) -> bool:
    """Check the quoted literal belongs to the cited row and column, not a neighbour."""
    column, row = re.fullmatch(r"([A-Z]+)(\d+)", cell).groups()
    lines = chunk.text.splitlines()
    if len(lines) < 3:
        return False
    headers = [part.split(":")[0].strip() for part in lines[1].split(" | ")]
    if column not in headers:
        return False
    index = headers.index(column)
    for line in lines[2:]:
        parts = line.split(" | ")
        if parts[0] == row and len(parts) == len(headers):
            literal = parts[index]
            if not literal.strip():
                return False
            if line in quote:
                return True
            # A brief quote must span this exact cell, even if an adjacent
            # amount happens to end in the same digits.
            start = len(" | ".join(parts[:index])) + len(" | ")
            return any(
                match.start() <= start and match.end() >= start + len(literal)
                for match in re.finditer(re.escape(quote), line)
            )
    return False


def verified_citation(
    citation: Mapping, chunks: Sequence[SourceChunk], gold: Sequence[Mapping], *, legacy: bool = False
) -> bool:
    """Verify the exact quote, its identity, offsets if supplied and gold locator.

    Only full-notice extraction predates chunk IDs and document digests. Even
    there the quote must occur on the gold page of the verified source.
    """
    quote = citation.get("quote") or citation.get("evidence")
    if not quote:
        return False
    for chunk in chunks:
        if chunk.source != citation.get("source") or quote not in chunk.text:
            continue
        if any(
            citation.get(key) != getattr(chunk, key)
            for key in ("chunk_id", "document_id")
            if not legacy or citation.get(key) is not None
        ):
            continue
        for loc in gold:
            if not chunk_covers(chunk, loc):
                continue
            if "cell" in loc:
                if (citation.get("sheet") == loc["sheet"] and citation.get("cell") == loc["cell"]
                        and _sheet_quote(chunk, loc["cell"], quote)):
                    return True
                continue
            if citation.get("page") != loc["page"]:
                continue
            start, end = citation.get("char_start"), citation.get("char_end")
            if start is not None or end is not None:
                if (start is None or end is None or not chunk.char_start <= start < end <= chunk.char_end
                        or chunk.text[start - chunk.char_start:end - chunk.char_start] != quote):
                    continue
            expected = _squash(loc.get("contains", ""))
            if not expected:
                # A bare page is adequate for retrieval recall only.
                continue
            # A gold 1.75 must not match a literal 11.75 or 1.759.
            pattern = r"(?<!\d)(?<!\d[.,])" + re.escape(expected) + r"(?!\d|[.,]\d)"
            if re.search(pattern, _squash(quote)):
                return True
    return False


def _scalar_exact(gold: Mapping, kind: Optional[str], value: object) -> bool:
    if kind != gold["kind"]:
        return False
    if kind in NUMERIC_KINDS:
        return isinstance(value, Decimal) and value.is_finite() and value == Decimal(gold["value"])
    if kind == "date":
        return isinstance(value, date) and value.isoformat() == gold["value"]
    return isinstance(value, str) and normalize_text(value) == normalize_text(gold["value"])


def score_result(
    question: Mapping, chunks: Sequence[SourceChunk], mode: str, *,
    kind: Optional[str], value: object, currency: Optional[str], citation: Mapping,
    abstention_reason: Optional[str] = None,
) -> dict:
    """Score one actual answer or extracted field; do not infer answers from hits."""
    gold = question["answer"]
    present = value is not None
    scalar_exact = _scalar_exact(gold, kind, value) if present and gold else (not present and not gold)
    exact = scalar_exact and (not gold or not gold.get("currency") or currency == gold["currency"])
    label = question["gold"]
    legacy = mode == "full" and "field" in question
    supported = present and verified_citation(citation, chunks, label, legacy=legacy)
    decoy_files = question.get("decoy_files", ())
    decoy_pages = question.get("decoy_pages", ())

    def is_decoy(source, page):
        return source in decoy_files or page in decoy_pages

    return {
        "id": question["id"], "mode": mode, "corpus": question["corpus"],
        "tags": question.get("tags", []), "field": question.get("field"),
        "expected": gold, "answerable": gold is not None,
        "numeric": bool(gold and gold["kind"] in NUMERIC_KINDS),
        "observed": {"kind": kind, "value": str(value), "currency": currency} if present else None,
        "abstention_reason": abstention_reason, "abstained": not present,
        "citation": citation or None, "exact": exact, "scalar_exact": scalar_exact,
        "citation_verified": supported,
        "grounded_exact": exact and (not present or supported),
        "first_covering_rank": first_covering_rank(chunks, label) if mode != "full" else None,
        "context_chunk_ids": [c.chunk_id for c in chunks] if mode != "full" else None,
        "decoy_case": bool(decoy_files or decoy_pages),
        "decoy_at_1": bool(mode != "full" and chunks and is_decoy(chunks[0].source, chunks[0].page)),
        "decoy_in_context": any(is_decoy(c.source, c.page) for c in chunks),
        "cited_decoy": present and is_decoy(citation.get("source"), citation.get("page")),
    }


def _fraction(rows, key):
    return rate(sum(row[key] for row in rows), len(rows))


def quality_metrics(rows: Sequence[dict], *, ranked: bool) -> dict:
    """Rates always include support. An empty denominator has a null value."""
    answerable = [r for r in rows if r["answerable"]]
    emitted = [r for r in rows if not r["abstained"]]
    numeric = [r for r in rows if r["numeric"]]
    decoy = [r for r in rows if r["decoy_case"]]
    decoy_answerable = [r for r in decoy if r["answerable"]]
    ranks = [r["first_covering_rank"] for r in answerable] if ranked else []
    return {
        "count": len(rows),
        **{f"recall@{k}": rate(sum(r is not None and r <= k for r in ranks), len(ranks))
           for k in RECALL_CUTOFFS},
        "exact": _fraction(rows, "exact"),
        "answerable_exact": _fraction(answerable, "exact"),
        "numeric_value_exact": _fraction(numeric, "scalar_exact"),
        "numeric_exact": _fraction(numeric, "exact"),
        "citation_verified": _fraction(emitted, "citation_verified"),
        "citation_correct": _fraction(emitted, "grounded_exact"),
        "grounded_answer": _fraction(answerable, "grounded_exact"),
        "abstention": _fraction([r for r in rows if not r["answerable"]], "abstained"),
        "false_abstention": _fraction(answerable, "abstained"),
        "decoy_at_1": _fraction(decoy_answerable if ranked else [], "decoy_at_1"),
        "decoy_in_context": _fraction(decoy, "decoy_in_context"),
        "decoy_answer": _fraction(decoy, "cited_decoy"),
        "decoy_resistance": _fraction(decoy, "grounded_exact"),
    }


def operating_metrics(runs: Sequence[dict]) -> dict:
    """One observation per question or per complete ten-field extraction."""
    keys = ("context_words", "context_bytes", "guard_words", "guard_bytes")
    totals = {key: sum(run[key] for run in runs) for key in keys}
    return {
        "latency": latency_metrics(run["elapsed_ms"] for run in runs),
        **{key: {"total": total, "mean": total / len(runs) if runs else None}
           for key, total in totals.items()},
    }


def regression_failures(report: Mapping) -> list[str]:
    """Post-baseline regression checks on the fixed, synthetic comparison.

    Safety checks apply equally to all modes. Coverage floors reflect that the
    dense-only control has substantially lower recall on the long notices.
    """
    failures = []
    for task in ("qa", "extraction", "heldout"):
        if task == "heldout" and task not in report:
            continue
        for mode in ("full", "bm25", "dense", "hybrid"):
            metrics = report[task]["summary"][mode]["all"]
            scope = f"{task}/{mode}"
            for name in ("citation_correct", "abstention"):
                rate = metrics[name]
                if not rate["denominator"] or rate["numerator"] != rate["denominator"]:
                    failures.append(f"{scope} · {name} below 100% or no support")
            if metrics["decoy_answer"]["numerator"] or not metrics["decoy_answer"]["denominator"]:
                failures.append(f"{scope} · decoy cited or no decoy cases")
            floor = 0.90
            if mode == "dense" and task != "heldout":
                floor = 0.35 if task == "extraction" else 0.50
            if (metrics["grounded_answer"]["value"] or 0) < floor:
                failures.append(f"{scope} · grounded answer coverage below {floor:.0%}")
    return failures
