"""Read-only, cited questions over an in-memory document pack.

    python -m app.ask "When is payment due?" data/sample_documents/matching_capital_call.pdf
    python -m app.ask "What is the annual management fee rate?" data/rag_packs/pack-01 --mode hybrid

Only dense and hybrid modes need the local model. No question can invoke a
provider, alter a control, open a file outside the supplied pack or write a decision.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import sys
from typing import Sequence

from app.answers import answer_question
from app.ingestion import IngestedDocument, IngestionError, ingest_pack
from app.models import GroundedAnswer, SourceChunk
from app.retrieval import (
    RETRIEVAL_MODES, FastEmbedEmbedder, HybridIndex, RetrievedChunk,
)

MODES = ("bm25", "dense", "hybrid", "full")


@dataclass(frozen=True)
class AnswerResult:
    answer: GroundedAnswer
    context: tuple[SourceChunk, ...]
    hits: tuple[RetrievedChunk, ...]
    mode: str

    @property
    def context_words(self) -> int:
        return sum(len(chunk.text.split()) for chunk in self.context)


def local_index(
    documents: Sequence[IngestedDocument], mode: str, *, embedder: FastEmbedEmbedder | None = None
) -> HybridIndex:
    """Uploads stay in memory. A model-free path never constructs an embedder."""
    if mode not in MODES:
        raise ValueError("Unsupported search mode")
    if mode in ("full", "bm25"):
        return HybridIndex.build_sparse(documents)
    return HybridIndex.build(documents, embedder or FastEmbedEmbedder())


def ask(index: HybridIndex, question: str, *, mode: str = "bm25", k: int = 5) -> AnswerResult:
    """Retain the selection, including excluded hits, even if the reader abstains."""
    if mode not in MODES or type(k) is not int or not 1 <= k <= 20:
        raise ValueError("Expected a supported mode and 1–20 results")
    if not question.strip() or len(question) > 500:
        raise ValueError("Enter a question of up to 500 characters")
    hits = tuple(index.search(question, k=k, mode=mode)) if mode in RETRIEVAL_MODES else ()
    chunks = index.chunks if mode == "full" else tuple(hit.chunk for hit in hits)
    return AnswerResult(answer_question(question, chunks), chunks, hits, mode)


def answer_text(answer: GroundedAnswer) -> str:
    """Keep the exact scale, including fractional cents, and the cited unit."""
    value = answer.value
    if value is None:
        return "No supported answer"
    if isinstance(value, date):
        return value.strftime("%d %b %Y")
    if isinstance(value, Decimal):
        literal = f"{value:,f}"
        if answer.kind == "money":
            return f"{answer.currency} {literal}" if answer.currency else f"{literal} (unit unstated)"
        return literal + ("%" if answer.kind == "percent" else "×")
    return str(value)


def _terminal(text: str) -> str:
    """Untrusted quotations must not emit terminal control sequences."""
    return "".join(c if c.isprintable() or c in "\n\t" else "�" for c in text)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("question")
    parser.add_argument("paths", nargs="+", type=Path, help="PDF, TXT, XLSX, CSV or a pack directory")
    parser.add_argument("--mode", choices=MODES, default="bm25")
    parser.add_argument("-k", type=int, default=5, help="chunks to read (1–20, default 5)")
    parser.add_argument("--json", action="store_true", help="include source hashes, offsets and ranks")
    args = parser.parse_args(argv)
    if not 1 <= args.k <= 20 or not args.question.strip() or len(args.question) > 500:
        parser.error("Use 1–20 hits and a nonempty question of up to 500 characters.")
    try:
        documents = ingest_pack(args.paths)
        if not documents:
            raise IngestionError("empty pack")
        result = ask(local_index(documents, args.mode), args.question, mode=args.mode, k=args.k)
    except (IngestionError, OSError, ValueError, RuntimeError, ImportError):
        print("Unable to read the pack. Check file types, distinct filenames and local model availability.",
              file=sys.stderr)
        return 2
    answer = result.answer
    if args.json:
        print(json.dumps({
            "mode": result.mode,
            "answer": answer.model_dump(mode="json", exclude_none=True),
            "context_words": result.context_words,
            "hits": [
                {"chunk_id": h.chunk.chunk_id, "document_id": h.chunk.document_id,
                 "rank": h.rank, "bm25_rank": h.bm25_rank, "dense_rank": h.dense_rank,
                 "archived": h.chunk.is_archived, "instruction_flag": h.chunk.is_untrusted_instruction}
                for h in result.hits
            ],
        }, ensure_ascii=False, indent=2))
    else:
        print(_terminal(answer_text(answer)))
        if answer.citation:
            print(_terminal(answer.citation.location()))
            print(_terminal(answer.citation.quote))
        else:
            print(answer.abstention_reason)
    return 0 if answer.citation else 1


if __name__ == "__main__":
    raise SystemExit(main())
