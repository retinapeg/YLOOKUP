"""Score the unmodified full-document extractor from the retrieval handover.

This optional, offline comparison needs the Git history. It reads four pinned
source blobs into a temporary package and does not switch branches. Only the
twelve verified long synthetic notices are given to the historical parser.
"""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
from importlib import import_module
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from app.evals import rag
from app.evals.metrics import NUMERIC_FIELDS
from app.evals.rag_metrics import operating_metrics, quality_metrics, score_result
from app.evals.runner import write_evaluation_results
from app.evals.schema import load_gold_dataset
from app.ingestion import ingest_bytes

REVISION = "56544f455b6a014ba8a07479b8a7c2481c9a4d76"
BLOBS = {
    "__init__.py": "4bf3153ce83d3983c3f0e635f06b489b21e683bddc03a6b0b671c64ee1d57ee0",
    "extraction.py": "c5706c10243107d155569fd6cec0c78e013c0ab605273d5fb128b0d62c7e9c33",
    "models.py": "140421647f28d18077988c262fa7acd700dc35053058a9413fb6a874ddbb1f4e",
    "normalization.py": "a84fb320e482fe68fec1861d20837953f76d5efddd03837a32ecd6cd60c0ad32",
}


@contextmanager
def original_extractor(directory: Path):
    package = directory / "_fundops_handover_56544f4"
    package.mkdir()
    for name, expected in BLOBS.items():
        code = subprocess.check_output(
            ["git", "--no-replace-objects", "show", f"{REVISION}:app/{name}"],
            cwd=rag.ROOT, stderr=subprocess.DEVNULL, timeout=10,
        )
        if sha256(code).hexdigest() != expected:
            raise ValueError(f"Unexpected source digest for {name}")
        (package / name).write_bytes(code)
    if package.name in sys.modules:
        raise ValueError("Historical package already loaded")
    sys.path.insert(0, str(directory))
    try:
        yield import_module(f"{package.name}.extraction").extract_document
    finally:
        sys.path.remove(str(directory))
        for name in tuple(sys.modules):
            if name == package.name or name.startswith(package.name + "."):
                del sys.modules[name]


def replay() -> dict:
    packs = rag._verified_packs()
    dataset = load_gold_dataset()
    rows, runs = [], []
    with TemporaryDirectory(prefix="fundops-handover-") as folder:
        with original_extractor(Path(folder)) as extract:
            for pack in packs:
                name = pack["file"]
                content = rag._verified_bytes(rag.LONG_PACKS / name, pack["sha256"])
                original = Path(folder) / name
                original.write_bytes(content)
                chunks = ingest_bytes(name, content).chunks
                start = perf_counter()
                document = extract(original, case_id=original.stem)
                elapsed = 1000 * (perf_counter() - start)
                runs.append(rag._run_stats(name, "full", "long_packs", elapsed, [content.decode("utf-8")]))
                evidence = dataset.case(pack["source_case"]).field_evidence
                for field in dataset.fields:
                    candidate = document.fields.get(field)
                    rows.append(score_result(
                        rag._field_label(pack, field, evidence), chunks, "full",
                        kind=rag._field_kind(field), value=candidate.value if candidate else None,
                        currency=document.value_for("currency") if field in NUMERIC_FIELDS else None,
                        citation=candidate.model_dump(exclude_none=True) if candidate else {},
                        abstention_reason=candidate.abstention_reason if candidate else None,
                    ))
    return {
        "revision": REVISION, "synthetic": True, "rows": rows, "runs": runs,
        "summary": {**quality_metrics(rows, ranked=False), **operating_metrics(runs)},
    }


def main() -> int:
    try:
        report = replay()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Historical baseline unavailable ({type(exc).__name__}). "
              f"Check frozen inputs and local Git history at {REVISION}.", file=sys.stderr)
        return 2
    path = Path(".rag_index/handover.json")
    write_evaluation_results(report, path)
    print(f"Full notice at {REVISION} · synthetic only")
    summary = report["summary"]
    for key in ("exact", "numeric_exact", "citation_correct", "abstention", "false_abstention",
                "decoy_answer", "decoy_resistance"):
        print(key, rag._fraction(summary[key]))
    print("Median ms", round(summary["latency"]["median_ms"], 2))
    print("Mean context words", round(summary["context_words"]["mean"], 1))
    print(f"Wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
