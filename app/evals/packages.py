"""Compare full and BM25 notice processing with supplied register and attachment choices.

The frozen routing metadata stands in for an analyst choosing a primary notice,
workbook row and attachment role. It never supplies expected values to controls.
This supplements the single-document fixture benchmark.
"""

from __future__ import annotations

import argparse
import json
from decimal import Decimal
from pathlib import Path

from app.ask import local_index
from app.extraction import extract_document, extract_indexed_document, extract_supporting_document
from app.ingestion import ingest_bytes
from app.reconciliation import reconcile_document
from app.register import parse_register
from app.review import review_reconciliation

from .metrics import binary_classification, rate, values_equal
from .rag import FROZEN, TOP_K, _verified_bytes
from .runner import write_evaluation_results
from .schema import DEFAULT_DATASET_PATH, PROJECT_ROOT, GoldCase, load_gold_dataset


# The original manifest pins notice hashes but only names its workbooks.
REGISTER_SHA256 = {
    "data/evals/investor_register.xlsx":
        "aca520b657495812ba738afd903708f336e56ca4eb4867e0f720adde4a914b47",
    "data/demo/northstar_growth_fund_ii/investor_register.xlsx":
        "3c4792e398e13345d4c4ef58ed680cc1fc9b755ce1e896679fa04340b50ec4fd",
}


def _selected_row(rows, ref):
    matches = [row for row in rows
               if row.sheet == ref["sheet"] and row.record_id == ref["record_id"]]
    if len(matches) != 1:
        raise ValueError("Register selection must identify exactly one active row")
    return matches[0]


def _inputs():
    manifest = json.loads(_verified_bytes(DEFAULT_DATASET_PATH, FROZEN[DEFAULT_DATASET_PATH]))
    dataset = load_gold_dataset()
    if dataset.sha256 != FROZEN[DEFAULT_DATASET_PATH]:
        raise ValueError("Gold manifest hash mismatch")
    # GoldCase omits register_ref. Join by source path to retain copies of duplicate files.
    refs = {doc["path"]: case["register_ref"]
            for case in manifest["cases"] for doc in case["documents"]}
    registers = {
        path: parse_register(Path(path).name, _verified_bytes(PROJECT_ROOT / path, digest))
        for path, digest in REGISTER_SHA256.items()
    }
    sources = {
        doc.reference: _verified_bytes(doc.path, doc.sha256)
        for case in dataset.cases for doc in case.documents
    }
    packages = []
    for case in dataset.cases:
        primary = case.primary_document
        ref = refs[primary.reference]
        row = _selected_row(registers[ref["xlsx"]], ref)
        raw = sources[primary.reference]
        notice = ingest_bytes(primary.path.name, raw)
        others = [d for d in case.documents if d != primary]
        supporting, role = None, None
        if others:
            other, = others
            role = "receipt" if other.disposition == "CORROBORATING" else "notice"
            attachment = ingest_bytes(other.path.name, sources[other.reference])
            supporting = extract_supporting_document(notice, attachment, role=role)
            if (supporting.primary_sha256 != notice.document_id
                    or supporting.document_id != attachment.document_id):
                raise ValueError("Supporting evidence did not bind to the selected source bytes")
        packages.append((case, row, notice, raw, supporting, role))
    return dataset.sha256, len(sources), packages


def _execute(mode, row, notice, raw, supporting):
    """Only source snapshots, the selected register row and role reach the workflow."""
    if mode == "full":
        doc = extract_document(notice.source, content=raw, case_id=row.record.case_id)
    else:
        index = local_index([notice], mode)
        doc = extract_indexed_document(index, case_id=row.record.case_id, mode=mode, top_k=TOP_K)
    report = reconcile_document(row.record, doc, register_row=row, supporting=supporting)
    return doc, report, review_reconciliation(report)


def _difference_equal(expected, actual):
    if expected is None or actual is None:
        return expected is actual
    # Gold uses decimal strings for money and integers for calendar days.
    return Decimal(str(expected)) == Decimal(str(actual))


def _score(case: GoldCase, doc, report, review):
    items = {item.field: item for item in report.results}
    labels = {**case.expected_field_results, **case.expected_additional_results}
    controls = {}
    for field, gold in labels.items():
        item = items.get(field)
        actual = item.model_dump(mode="json", include={"status", "severity", "difference"}) if item else {}
        errors = [key for key in ("status", "severity") if actual.get(key) != gold[key]]
        if not item or not _difference_equal(gold["difference"], item.difference):
            errors.append("difference")
        controls[field] = {
            **actual, "errors": errors, "additional": field in case.expected_additional_results,
            "expected": {key: gold[key] for key in ("status", "severity", "difference")},
            "register_locations": list(item.register_locations) if item else [],
        }
    expected_review = case.reviewer_label["requires_human_review"]
    escalated = bool(review.escalations)
    return {
        "case_id": case.case_id,
        "expected_review": expected_review, "escalated": escalated,
        "queue": [finding.field for finding in review.escalations],
        "overall": report.overall_status.value, "expected_overall": case.expected_overall_status,
        "controls": controls,
        "unlabelled_controls": {name: items[name].status.value for name in items.keys() - labels.keys()},
        "extraction_errors": [name for name, expected in case.expected_values.items()
                              if not values_equal(name, expected, doc.value_for(name))],
        "extraction_count": len(case.expected_values),
    }


def _summarize(cases):
    expected = [case["expected_review"] for case in cases]
    actual = [case["escalated"] for case in cases]
    escalations = binary_classification(expected, actual)
    groups = {(True, True): "tp", (False, True): "fp", (True, False): "fn", (False, False): "tn"}
    escalations["cases"] = {
        key: [case["case_id"] for case in cases if (case["expected_review"], case["escalated"]) == pair]
        for pair, key in groups.items()
    }
    controls = [item for case in cases for item in case["controls"].values()]
    deltas = [item for item in controls if item["expected"]["difference"] is not None]
    count = sum(case["extraction_count"] for case in cases)
    result = {
        "escalation": escalations,
        "numeric_difference": rate(sum("difference" not in i["errors"] for i in deltas), len(deltas)),
        "extraction": rate(count - sum(len(case["extraction_errors"]) for case in cases), count),
        "overall": rate(sum(case["overall"] == case["expected_overall"] for case in cases), len(cases)),
        **{key: rate(sum(key not in item["errors"] for item in controls), len(controls))
           for key in ("status", "severity", "difference")},
        "cases": cases,
    }
    for name, extra in (("canonical", False), ("additional", True)):
        selected = [item for item in controls if item["additional"] == extra]
        result[name] = rate(sum(not item["errors"] for item in selected), len(selected))
    return result


def run_packages() -> dict:
    digest, files, packages = _inputs()
    modes = {}
    for mode in ("full", "bm25"):
        cases = []
        for case, row, notice, raw, supporting, role in packages:
            outcome = _execute(mode, row, notice, raw, supporting)
            cases.append({
                **_score(case, *outcome), "register_id": row.record_id, "row": row.row_number,
                "register_sha256": row.document_id, "sheet": row.sheet,
                "primary": notice.source, "primary_sha256": notice.document_id,
                "supporting_role": role,
                "supporting_sha256": supporting.document_id if supporting else None,
            })
        modes[mode] = {"top_k": TOP_K if mode == "bm25" else None, **_summarize(cases)}
    return {"schema_version": "1.0.0", "synthetic": True, "dataset_sha256": digest,
            "register_sha256": REGISTER_SHA256, "source_files": files, "modes": modes}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="optional complete JSON report")
    args = parser.parse_args(argv)
    if args.output and args.output.expanduser().resolve().is_relative_to(PROJECT_ROOT / "data"):
        parser.error("Save evaluation reports outside the source data directory")
    report = run_packages()
    print(f"Synthetic offline comparison · {report['source_files']} files · supplied rows and roles")
    for mode, result in report["modes"].items():
        depth = f"@{result['top_k']}" if result["top_k"] else ""
        print(f"\n{mode}{depth} · {len(result['cases'])} packages")
        for key in ("extraction", "overall", "canonical", "additional",
                    "status", "severity", "difference", "numeric_difference"):
            metric = result[key]
            print(f"  {key} {metric['numerator']}/{metric['denominator']}")
        for key, cases in result["escalation"]["cases"].items():
            print(f"  {key.upper()} {len(cases)}  {', '.join(cases)}".rstrip())
        for case in result["cases"]:
            for field, item in case["controls"].items():
                if item["additional"] or item["register_locations"] or item["errors"]:
                    status = item.get("status", "ABSENT")
                    extra = "".join(f" · {loc}" for loc in item["register_locations"])
                    if item["errors"]:
                        expected = ", ".join(f"{k} {item['expected'][k]}" for k in item["errors"])
                        extra += f" · expected {expected}"
                    print(f"  {case['case_id']} {field} {status} {item.get('severity', '')} "
                          f"Δ {item['difference'] if item.get('difference') is not None else '—'}{extra}")
            for field, status in case["unlabelled_controls"].items():
                print(f"  {case['case_id']} {field} {status} · unlabelled and excluded")
    if args.output:
        write_evaluation_results(report, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
