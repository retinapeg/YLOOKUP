"""RAG evaluation over the synthetic packs (``data/evals/rag_questions.json``).

Retrieve only or benchmark typed extraction and QA with all four approaches:

    python -m app.evals.rag retrieval [--embedder fastembed|hashing|openai]
                                      [--modes hybrid,bm25,dense] [--output report.json]
    python -m app.evals.rag compare --embedder fastembed [--heldout] [--output report.json]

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
from datetime import datetime, timezone
import hashlib
import json
import platform
import sys
from importlib import metadata
from pathlib import Path
from time import perf_counter
from typing import Dict, List, Optional, Sequence, Tuple

from app.evals.metrics import DATE_FIELDS, NUMERIC_FIELDS, latency_metrics
from app.evals.rag_metrics import (
    RECALL_CUTOFFS,
    chunk_covers,  # re-export for callers of the original retrieval runner
    first_covering_rank,
    operating_metrics,
    quality_metrics,
    regression_failures,
    score_result,
)
from app.evals.runner import write_evaluation_results
from app.evals.schema import DEFAULT_DATASET_PATH, load_gold_dataset
from app.ingestion import SUPPORTED_SUFFIXES, ingest_pack
from app.retrieval import (
    DEFAULT_INDEX_ROOT,
    RETRIEVAL_MODES,
    Embedder,
    FastEmbedEmbedder,
    HybridIndex,
    make_embedder,
    open_pack_index,
)


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_QUESTIONS = ROOT / "data" / "evals" / "rag_questions.json"
LONG_PACKS = ROOT / "data/evals/long_packs"
RAG_PACKS = ROOT / "data/rag_packs"
HELDOUT = ROOT / "data/evals/heldout/manifest.json"
HELDOUT_SHA256 = "a7e5111c77a0de4fe2222d9fd9be62e8085c46ece964ae377f0c27ffb8668673"
MODES = ("full", "bm25", "dense", "hybrid")
TOP_K = 5
# The source manifests already pin every PDF, workbook and notice. Pin the
# manifests and labels too, so changing a document and its label fails closed.
FROZEN = {
    DEFAULT_QUESTIONS: "c8aec1c1387ff8c069b86c3a884910e4d5c9157ab7c4e586006ca717f268b8a9",
    LONG_PACKS / "manifest.json": "af02f06977e45a89f8e0985c9dc7be62304b2914d1a3ffe8f8f74500a230ce8d",
    RAG_PACKS / "manifest.json": "e36a4ffa0cfb2f1aacf201ba696b3aa5853f6ded9229619a577bf45ffff9b4d4",
    DEFAULT_DATASET_PATH: "bcbb3f94a5203d8f09b799083c9ea64650b11cebb16ae9f6990d3c3786a73311",
}


def _verified_bytes(path: Path, digest: str) -> bytes:
    snapshot = path.read_bytes()
    if hashlib.sha256(snapshot).hexdigest() != digest:
        raise ValueError(f"Frozen corpus hash mismatch for {path.name}")
    return snapshot


def _verified_packs() -> list[dict]:
    """Fail before indexing if any frozen source, manifest or label changed."""
    snapshots = {path: _verified_bytes(path, digest) for path, digest in FROZEN.items()}
    packs = json.loads(snapshots[LONG_PACKS / "manifest.json"])["packs"]
    for pack in packs:
        _verified_bytes(LONG_PACKS / pack["file"], pack["sha256"])
    for pack in json.loads(snapshots[RAG_PACKS / "manifest.json"])["packs"]:
        folder = RAG_PACKS / pack["pack"]
        actual = {p.name for p in folder.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES}
        if actual != set(pack["files"]):
            raise ValueError(f"Unexpected source list for {folder.name}")
        for name, digest in pack["files"].items():
            _verified_bytes(folder / name, digest)
    return packs


def load_questions(path: Path = DEFAULT_QUESTIONS) -> List[dict]:
    path = Path(path).resolve()
    if path == DEFAULT_QUESTIONS:
        return json.loads(_verified_bytes(path, FROZEN[path]))["questions"]
    return json.loads(path.read_bytes())["questions"]


class PackIndexes:
    """Opens (and caches on disk) one index per document pack."""

    def __init__(self, embedder: Optional[Embedder], root: Path = DEFAULT_INDEX_ROOT) -> None:
        self.embedder, self.root = embedder, root
        self._open: Dict[Tuple[str, ...], HybridIndex] = {}
        self.open_ms: list[float] = []

    def get(self, paths: Sequence[str]) -> HybridIndex:
        key = tuple(paths)
        if key not in self._open:
            started = perf_counter()
            sources = [ROOT / path for path in paths]
            self._open[key] = (
                HybridIndex.build_sparse(ingest_pack(sources)) if self.embedder is None
                else open_pack_index(sources, self.embedder, self.root)
            )
            self.open_ms.append((perf_counter() - started) * 1000)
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
                "mrr@5": round(sum(1 / r for r in ranks if r is not None and r <= 5) / len(subset), 4) if subset else 0.0,
            }
    embedder = indexes.embedder.name if indexes.embedder is not None else "none (BM25 only)"
    return {"embedder": embedder, "k": k, "summary": summary, "questions": rows}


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


def _run_stats(run_id, mode, corpus, elapsed_ms, texts, *, guard=()):
    return {
        "id": run_id, "mode": mode, "corpus": corpus, "elapsed_ms": elapsed_ms,
        "context_bytes": sum(len(text.encode("utf-8")) for text in texts),
        "context_words": sum(len(text.split()) for text in texts),
        "guard_words": sum(len(text.split()) for text in guard),
        "guard_bytes": sum(len(text.encode("utf-8")) for text in guard),
    }


def _report(rows: list[dict], runs: list[dict]) -> dict:
    """Keep the timing unit separate from the quality unit for multi-field runs."""
    summary = {}
    for mode in MODES:
        summary[mode] = {}
        for corpus in ["all", *sorted({row["corpus"] for row in rows})]:
            def selected(row):
                return row["mode"] == mode and (corpus == "all" or row["corpus"] == corpus)

            summary[mode][corpus] = {
                **quality_metrics(list(filter(selected, rows)), ranked=mode != "full"),
                **operating_metrics(list(filter(selected, runs))),
            }
    failures = [f"{r['id']} ({r['mode']})" for r in rows if not r["grounded_exact"]]
    result = {"summary": summary, "failed_cases": failures, "rows": rows, "runs": runs}
    tags = sorted({tag for row in rows for tag in row["tags"]})
    if tags:
        result["by_tag"] = {
            mode: {
                tag: quality_metrics([r for r in rows if r["mode"] == mode and tag in r["tags"]],
                                     ranked=mode != "full")
                for tag in tags
            } for mode in MODES
        }
    return result


def _qa(questions: Sequence[dict], indexes: PackIndexes) -> dict:
    from app.ask import ask

    rows, runs = [], []
    for q in questions:
        index = indexes.get(q["paths"])
        for mode in MODES:
            started = perf_counter()
            selection = ask(index, q["question"], k=TOP_K, mode=mode)
            chunks, answer = selection.context, selection.answer
            elapsed = 1000 * (perf_counter() - started)
            runs.append(_run_stats(q["id"], mode, q["corpus"], elapsed, [c.text for c in chunks]))
            rows.append(score_result(
                q, chunks, mode, kind=answer.kind, value=answer.value, currency=answer.currency,
                citation=answer.citation.model_dump(exclude_none=True) if answer.citation else {},
                abstention_reason=answer.abstention_reason,
            ))
    return _report(rows, runs)


def _field_kind(field: str) -> str:
    if field in NUMERIC_FIELDS:
        return "money"
    return "date" if field in DATE_FIELDS else "text"


def _field_label(pack, field, evidence):
    """Join repaginated notice labels with the original field-level source lines."""
    label = pack["gold"][field]
    kind = _field_kind(field)
    answer, locations = None, []
    if label["value"] is not None:
        answer = {"kind": kind, "value": label["value"]}
        if kind == "money":
            answer["currency"] = pack["gold"]["currency"]["value"]
        locations = [
            {"file": pack["file"], "page": label["page"], "contains": item["raw_text"]}
            for item in evidence[field] if item["source_file"] == pack["source"]
        ]
        if not locations:
            raise ValueError(f"Missing source evidence for {pack['file']} {field}")
    return {
        "id": f"{pack['file']}:{field}", "field": field, "corpus": "long_packs",
        "decoy_pages": pack["decoy_pages"], "answer": answer, "gold": locations,
    }


def _extraction(packs: Sequence[dict], indexes: PackIndexes) -> dict:
    from app.extraction import extract_document, extract_indexed_document

    dataset = load_gold_dataset()
    rows, runs = [], []
    for pack in packs:
        path = LONG_PACKS / pack["file"]
        snapshot = _verified_bytes(path, pack["sha256"])
        index = indexes.get([path.relative_to(ROOT).as_posix()])
        by_id = {c.chunk_id: c for c in index.chunks}
        for mode in MODES:
            started = perf_counter()
            if mode == "full":
                document = extract_document(path, case_id=path.stem, content=snapshot)
            else:
                document = extract_indexed_document(index, case_id=path.stem, mode=mode, top_k=TOP_K)
            elapsed = 1000 * (perf_counter() - started)
            # Full extraction reads the source once. Retrieval submits a separate
            # context per field, so repeated chunks consume context each time.
            texts = [snapshot.decode("utf-8")] if mode == "full" else []
            evidence = dataset.case(pack["source_case"]).field_evidence
            for field in dataset.fields:
                q = _field_label(pack, field, evidence)
                chunks = index.chunks
                if mode != "full":
                    if document.retrieval is None or field not in document.retrieval:
                        raise ValueError(f"Missing retrieval trace for {field} in {mode}")
                    chunks = [by_id[chunk_id] for chunk_id in document.retrieval[field]]
                    texts.extend(c.text for c in chunks)
                result = document.fields.get(field)
                citation = result.model_dump(include={
                    "source", "chunk_id", "document_id", "page", "char_start", "char_end", "evidence"
                }, exclude_none=True) if result else {}
                rows.append(score_result(
                    q, chunks, mode, kind=_field_kind(field),
                    value=result.value if result else None,
                    currency=document.value_for("currency") if field in NUMERIC_FIELDS else None,
                    citation=citation, abstention_reason=result.abstention_reason if result else None,
                ))
            guard = [c.text for c in index.chunks] if mode != "full" else []
            runs.append(_run_stats(path.name, mode, "long_packs", elapsed, texts, guard=guard))
    report = _report(rows, runs)
    report["by_field"] = {
        mode: {
            field: quality_metrics(
                [r for r in rows if r["field"] == field and r["mode"] == mode], ranked=mode != "full"
            ) for field in dataset.fields
        } for mode in MODES
    }
    return report


def _development_questions(packs):
    # The original long-pack question file omits currency and decoy labels.
    # Both are frozen in the notice manifest. Only the scorer sees them.
    by_path = {(LONG_PACKS / pack["file"]).relative_to(ROOT).as_posix(): pack for pack in packs}
    questions = load_questions()
    for q in questions:
        if q["corpus"] == "long_packs":
            pack = by_path[q["paths"][0]]
            q["decoy_pages"] = pack["decoy_pages"]
            if q["answer"] and q["answer"]["kind"] == "money":
                q["answer"]["currency"] = pack["gold"]["currency"]["value"]
    return questions


def _heldout_questions():
    manifest = json.loads(_verified_bytes(HELDOUT, HELDOUT_SHA256))
    if manifest["version"] != 1:
        raise ValueError("Unsupported held-out manifest version")
    references = {path for q in manifest["questions"] for path in q["paths"]}
    if references != set(manifest["sha256"]):
        raise ValueError("Held-out source coverage mismatch")
    for relative, digest in manifest["sha256"].items():
        _verified_bytes(ROOT / relative, digest)
    return manifest["questions"]


def comparison_fingerprint() -> str:
    """Identify the measured application even in a source-only export."""
    digest = hashlib.sha256()
    for path in sorted((ROOT / "app").rglob("*.py")):
        digest.update(path.relative_to(ROOT).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def run_comparison(indexes: PackIndexes, *, heldout: bool = False) -> dict:
    """Score QA and the original full-notice baseline without sharing gold with production."""
    if indexes.embedder is None:
        raise ValueError("The dense and hybrid comparisons need an embedder")
    packs = _verified_packs()
    supplemental = _heldout_questions() if heldout else []
    labels = {p.relative_to(ROOT).as_posix(): sha for p, sha in FROZEN.items()}
    warmup_ms = None
    if isinstance(indexes.embedder, FastEmbedEmbedder):
        # On a disk cache hit the first real query would otherwise pay model startup.
        start = perf_counter()
        indexes.embedder.embed_query("Local embedding warm-up")
        warmup_ms = 1000 * (perf_counter() - start)
    report = {
        "schema_version": "1.1.0", "synthetic": True,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "application_sha256": comparison_fingerprint(),
        "embedder": indexes.embedder.name, "k": TOP_K, "modes": list(MODES),
        "manifest_sha256": labels, "embedding_warmup_ms": warmup_ms,
        "python": platform.python_version(),
        "versions": {
            name: metadata.version(name)
            for name in ("numpy", "openpyxl", "pypdf", "pydantic", "fastembed", "onnxruntime")
        },
        "qa": _qa(_development_questions(packs), indexes),
        "extraction": _extraction(packs, indexes),
        "notes": [
            "Synthetic regression only. QA and extraction use deterministic local production code.",
            "Recall excludes unanswerable items. Full context has no rank.",
            "Exact values include abstentions and require matching units and currencies for numeric facts.",
            "Citation correctness requires exact answers and verified gold quotes among all emitted answers.",
            "Decoy@1 uses answerable decoy cases. Decoy answers count citations to archived material.",
            "Context sums UTF-8 bytes and whitespace words of all hits, including archived material and repeats.",
            "Indexed extraction also checks the entire notice for conflicts. Guard words count that extra pass.",
            "Latency is per question or whole notice. Model warm-up and pack open (ingest, load/build) are separate.",
        ],
    }
    if heldout:
        labels[HELDOUT.relative_to(ROOT).as_posix()] = HELDOUT_SHA256
        report["heldout"] = _qa(supplemental, indexes)
    if indexes.embedder.name.startswith("hashing"):
        report["notes"].insert(0, "Hashing is a non-semantic test double. Do not report as dense results.")
    report["pack_open_latency"] = latency_metrics(indexes.open_ms)
    if isinstance(indexes.embedder, FastEmbedEmbedder):
        failures = regression_failures(report)
        report["regression_gates"] = {"passed": not failures, "failures": failures}
    return report


def _fraction(value):
    return f"{value['numerator']}/{value['denominator']}" if value["denominator"] else "—"


def format_comparison(report: dict) -> str:
    lines = [f"Synthetic comparison ({report['embedder']}, k={report['k']})", *report["notes"]]
    for task in ("qa", "extraction", "heldout"):
        if task not in report:
            continue
        lines.extend([
            "", f"{task.upper()} · {len(report[task]['failed_cases'])} failed grounded checks",
            "| Mode | Corpus | R@1 | R@3 | R@5 | Exact | Numeric | Citation | Refusal | False refusal "
            "| Decoy@1 | Decoy answer | Mean words | Mean bytes | Guard words | Median ms |",
            "| --- | --- |" + " ---: |" * 14,
        ])
        for mode, groups in report[task]["summary"].items():
            for corpus, metrics in groups.items():
                if corpus != "all" and len(groups) == 2:
                    continue
                cells = [_fraction(metrics[key]) for key in (
                    "recall@1", "recall@3", "recall@5", "exact", "numeric_exact", "citation_correct",
                    "abstention", "false_abstention", "decoy_at_1", "decoy_answer",
                )]
                cells.extend([f"{metrics[key]['mean']:.1f}" for key in ("context_words", "context_bytes", "guard_words")])
                cells.append(f"{metrics['latency']['median_ms']:.2f}")
                lines.append(f"| {mode} | {corpus} | " + " | ".join(cells) + " |")
        if report[task]["failed_cases"]:
            lines.append("Sample failures · " + ", ".join(report[task]["failed_cases"][:4]))
    open_times = report["pack_open_latency"]
    lines.append(f"\nOpened {open_times['count']} packs in {open_times['total_ms']:.1f} ms")
    if report["embedding_warmup_ms"] is not None:
        lines.append(f"Embedding warm-up took {report['embedding_warmup_ms']:.1f} ms")
    if gates := report.get("regression_gates"):
        lines.append("Synthetic regression checks · " + ("PASS" if gates["passed"] else "FAIL"))
        lines.extend(gates["failures"])
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.evals.rag", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    retrieval = sub.add_parser("retrieval", help="recall@k of hybrid retrieval and its two halves")
    retrieval.add_argument("--embedder", default="fastembed", choices=("fastembed", "hashing", "openai"))
    retrieval.add_argument("--modes", default=",".join(RETRIEVAL_MODES))
    retrieval.add_argument("--questions", type=Path, default=DEFAULT_QUESTIONS)
    retrieval.add_argument("--min-recall-at-5", type=float, default=None,
                           help="fail (exit 1) if hybrid recall@5 over all questions is below this fraction")
    compare = sub.add_parser("compare", help="score retrieval, grounded QA and typed notice extraction")
    compare.add_argument("--embedder", default="fastembed", choices=("fastembed", "hashing"))
    compare.add_argument("--heldout", action="store_true", help="also score the frozen held-out suite separately")
    compare.add_argument("--fail-on-regression", action="store_true",
                         help="exit 1 on citation, refusal, decoy or coverage regressions (FastEmbed only)")
    for command in (retrieval, compare):
        command.add_argument("--index-root", type=Path, default=DEFAULT_INDEX_ROOT)
        command.add_argument("--output", type=Path)
    args = parser.parse_args(argv)

    try:
        if args.command == "compare":
            if args.fail_on_regression and args.embedder != "fastembed":
                parser.error("--fail-on-regression requires real local FastEmbed embeddings")
            indexes = PackIndexes(make_embedder(args.embedder), args.index_root)
            report = run_comparison(indexes, heldout=args.heldout)
            print(format_comparison(report))
        else:
            modes = [mode.strip() for mode in args.modes.split(",") if mode.strip()]
            if not modes or any(mode not in RETRIEVAL_MODES for mode in modes):
                parser.error(f"modes must be drawn from {RETRIEVAL_MODES}")
            if args.min_recall_at_5 is not None and ("hybrid" not in modes or not 0 <= args.min_recall_at_5 <= 1):
                parser.error("--min-recall-at-5 requires hybrid retrieval and a fraction from 0 to 1")
            if args.questions.resolve() == DEFAULT_QUESTIONS:
                _verified_packs()
            backend = None if set(modes) == {"bm25"} else make_embedder(args.embedder)
            report = run_retrieval(load_questions(args.questions), PackIndexes(backend, args.index_root), modes)
            print(format_retrieval_table(report))
        if args.output:
            write_evaluation_results(report, args.output)
            print(f"\nWrote {args.output}")
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Evaluation failed: {exc}", file=sys.stderr)
        return 2
    if args.command == "compare" and args.fail_on_regression:
        return 0 if report["regression_gates"]["passed"] else 1
    if args.command == "retrieval" and args.min_recall_at_5 is not None:
        overall = report["summary"]["hybrid"]["all"]
        recall = overall["recall@5"] / overall["questions"] if overall["questions"] else 0.0
        if recall < args.min_recall_at_5:
            print(f"FAIL: hybrid recall@5 {recall:.2%} < {args.min_recall_at_5:.2%}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
