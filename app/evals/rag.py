"""RAG evaluation over the synthetic packs (``data/evals/rag_questions.json``).

Retrieval part (offline, no key):

    python -m app.evals.rag retrieval [--embedder fastembed|hashing|openai]
                                      [--modes hybrid,bm25,dense] [--output report.json]

A retrieved chunk *covers* a gold location when it is in the same file and
either on the gold page (and, when the gold names one, contains the expected
value text, whitespace-insensitively) or on the gold sheet with the gold cell
inside its cell range. Recall@k is the fraction of answerable questions with
at least one covering chunk in the top k. Unanswerable questions have no gold
and are excluded from recall.

These are synthetic regression measurements, not production or model accuracy.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from app.ingestion import cell_in_range
from app.models import SourceChunk
from app.retrieval import (
    DEFAULT_INDEX_ROOT,
    RETRIEVAL_MODES,
    Embedder,
    HybridIndex,
    make_embedder,
    open_pack_index,
)


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_QUESTIONS = ROOT / "data" / "evals" / "rag_questions.json"
RECALL_CUTOFFS = (1, 3, 5)


def _squash(text: str) -> str:
    return " ".join(text.split())


def chunk_covers(chunk: SourceChunk, gold: Mapping[str, object]) -> bool:
    if chunk.source != gold["file"]:
        return False
    if "page" in gold:
        if chunk.page != gold["page"]:
            return False
        contains = gold.get("contains")
        return contains is None or _squash(str(contains)) in _squash(chunk.text)
    return (
        chunk.sheet == gold["sheet"]
        and chunk.cell_range is not None
        and cell_in_range(str(gold["cell"]), chunk.cell_range)
    )


def first_covering_rank(chunks: Sequence[SourceChunk], gold: Sequence[Mapping[str, object]]) -> Optional[int]:
    for rank, chunk in enumerate(chunks, start=1):
        if any(chunk_covers(chunk, location) for location in gold):
            return rank
    return None


def load_questions(path: Path = DEFAULT_QUESTIONS) -> List[dict]:
    return json.loads(Path(path).read_text(encoding="utf-8"))["questions"]


class PackIndexes:
    """Opens (and caches on disk) one index per document pack."""

    def __init__(self, embedder: Embedder, root: Path = DEFAULT_INDEX_ROOT) -> None:
        self.embedder, self.root = embedder, root
        self._open: Dict[Tuple[str, ...], HybridIndex] = {}

    def get(self, paths: Sequence[str]) -> HybridIndex:
        key = tuple(paths)
        if key not in self._open:
            self._open[key] = open_pack_index([ROOT / path for path in paths], self.embedder, self.root)
        return self._open[key]


def run_retrieval(questions: Sequence[dict], indexes: PackIndexes, modes: Sequence[str], k: int = 5) -> dict:
    rows = []
    for question in questions:
        if not question["answerable"]:
            continue
        index = indexes.get(question["paths"])
        row = {"id": question["id"], "corpus": question["corpus"], "ranks": {}, "top": {}}
        for mode in modes:
            hits = index.search(question["question"], k=k, mode=mode)
            row["ranks"][mode] = first_covering_rank([hit.chunk for hit in hits], question["gold"])
            row["top"][mode] = [hit.chunk.citation() for hit in hits]
        rows.append(row)

    summary: Dict[str, dict] = {}
    for mode in modes:
        for corpus in ("all",) + tuple(sorted({row["corpus"] for row in rows})):
            subset = [row for row in rows if corpus == "all" or row["corpus"] == corpus]
            ranks = [row["ranks"][mode] for row in subset]
            summary.setdefault(mode, {})[corpus] = {
                "questions": len(subset),
                **{f"recall@{cut}": sum(1 for r in ranks if r is not None and r <= cut) for cut in RECALL_CUTOFFS},
                "mrr@5": round(sum(1 / r for r in ranks if r is not None) / len(subset), 4) if subset else 0.0,
            }
    return {"embedder": indexes.embedder.name, "k": k, "summary": summary, "questions": rows}


def format_retrieval_table(report: dict) -> str:
    lines = [
        f"Retrieval ({report['embedder']}), answerable questions; recall counts questions with a covering chunk",
        "",
        "| mode | corpus | n | recall@1 | recall@3 | recall@5 | MRR@5 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for mode, corpora in report["summary"].items():
        for corpus, stats in corpora.items():
            n = stats["questions"]
            cells = [f"{stats[f'recall@{cut}']}/{n} ({stats[f'recall@{cut}'] / n:.0%})" if n else "-"
                     for cut in RECALL_CUTOFFS]
            lines.append(f"| {mode} | {corpus} | {n} | " + " | ".join(cells) + f" | {stats['mrr@5']:.2f} |")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.evals.rag", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    retrieval = sub.add_parser("retrieval", help="recall@k of hybrid retrieval and its two halves")
    retrieval.add_argument("--embedder", default="fastembed", choices=("fastembed", "hashing", "openai"))
    retrieval.add_argument("--modes", default=",".join(RETRIEVAL_MODES))
    retrieval.add_argument("--questions", type=Path, default=DEFAULT_QUESTIONS)
    retrieval.add_argument("--index-root", type=Path, default=DEFAULT_INDEX_ROOT)
    retrieval.add_argument("--output", type=Path)
    retrieval.add_argument("--min-recall-at-5", type=float, default=None,
                           help="fail (exit 1) if hybrid recall@5 over all questions is below this fraction")
    args = parser.parse_args(argv)

    modes = [mode.strip() for mode in args.modes.split(",") if mode.strip()]
    if any(mode not in RETRIEVAL_MODES for mode in modes):
        parser.error(f"modes must be drawn from {RETRIEVAL_MODES}")
    if args.min_recall_at_5 is not None and "hybrid" not in modes:
        parser.error("--min-recall-at-5 applies to hybrid retrieval; include hybrid in --modes")
    try:
        report = run_retrieval(load_questions(args.questions),
                               PackIndexes(make_embedder(args.embedder), args.index_root), modes)
    except NotImplementedError as exc:
        print(f"Retrieval maths is not implemented yet ({exc}). See app/retrieval_maths.py.", file=sys.stderr)
        return 2
    print(format_retrieval_table(report))
    if args.output:
        args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"\nWrote {args.output}")
    if args.min_recall_at_5 is not None:
        overall = report["summary"]["hybrid"]["all"]
        recall = overall["recall@5"] / overall["questions"] if overall["questions"] else 0.0
        if recall < args.min_recall_at_5:
            print(f"FAIL: hybrid recall@5 {recall:.2%} < {args.min_recall_at_5:.2%}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
