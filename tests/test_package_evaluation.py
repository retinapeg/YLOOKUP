"""Regression checks for analyst-routed synthetic packages, never a live provider."""

from dataclasses import replace
from decimal import Decimal
import json
from types import SimpleNamespace

import pytest

from app.evals import packages


def test_packages_use_real_inputs_and_report_both_modes_offline(tmp_path, monkeypatch, capsys):
    def unexpected(*args, **kwargs):
        raise AssertionError("An offline evaluation attempted a provider or an audit write")

    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    monkeypatch.setattr("socket.socket.connect", unexpected)
    monkeypatch.setattr("app.storage.AuditStore.append", unexpected)
    output = tmp_path / "reports" / "packages.json"
    assert packages.main(["--output", str(output)]) == 0
    assert "Synthetic offline comparison" in capsys.readouterr().out
    report = json.loads(output.read_bytes())
    assert report["source_files"] == 30 and len(report["register_sha256"]) == 2
    assert set(report["modes"]) == {"full", "bm25"}
    for result in report["modes"].values():
        by_case = {r["case_id"]: r for r in result["cases"]}
        assert len(by_case) == result["escalation"]["support"] == 27
        assert result["escalation"]["actual_positive"] == 17
        assert not result["escalation"]["cases"]["fn"]
        assert result["numeric_difference"]["denominator"] == 108
        assert all(row["register_sha256"] in report["register_sha256"].values() for row in by_case.values())
        assert result["canonical"]["denominator"] == result["extraction"]["denominator"] == 270
        assert result["additional"]["numerator"] == result["additional"]["denominator"] == 2
        for key in ("status", "severity", "difference"):
            assert result[key]["denominator"] == 272
        assert by_case["CC-024"]["register_id"] == "REC-CC-024-B"
        assert by_case["CC-026"]["primary"].endswith("_amended.txt")
        assert by_case["CC-026"]["supporting_role"] == "notice"
        assert by_case["CC-026"]["unlabelled_controls"] == {"document_id": "PASS"}
        duplicate = by_case["CC-020"]
        assert duplicate["primary_sha256"] == duplicate["supporting_sha256"]
        assert duplicate["controls"]["document_id"]["status"] == "REVIEW"
        assert by_case["CC-027"]["supporting_role"] == "receipt"
        assert Decimal(by_case["CC-027"]["controls"]["payment_amount"]["difference"]) == -20
        assert Decimal(by_case["CC-021"]["controls"]["capital_call_amount"]["difference"]) == Decimal("0.005")
        for case, field in (("CC-007", "investor_name"), ("CC-025", "capital_call_amount")):
            control = by_case[case]["controls"][field]
            assert control["register_locations"] and not control["errors"]
        assert {"CC-007", "CC-020", "CC-025", "CC-027"} <= set(result["escalation"]["cases"]["tp"])


def test_register_selection_rejects_absent_or_duplicate_record_ids():
    row = SimpleNamespace(sheet="LP Register", record_id="id")
    ref = {"sheet": row.sheet, "record_id": row.record_id}
    assert packages._selected_row([row], ref) is row
    for candidates in ([], [row, row]):
        with pytest.raises(ValueError, match="exactly one"):
            packages._selected_row(candidates, ref)


@pytest.mark.parametrize("change", ["register", "notice"])
def test_hash_mismatch_prevents_run_and_preserves_previous_report(tmp_path, monkeypatch, change):
    if change == "register":
        key = next(iter(packages.REGISTER_SHA256))
        monkeypatch.setitem(packages.REGISTER_SHA256, key, "0" * 64)
    else:
        dataset = packages.load_gold_dataset()
        first = dataset.cases[0]
        changed = replace(first.primary_document, sha256="0" * 64)
        case = replace(first, documents=(changed,))
        monkeypatch.setattr(packages, "load_gold_dataset", lambda: replace(dataset, cases=(case,)))
    output = tmp_path / "previous.json"
    output.write_bytes(b"prior run")
    monkeypatch.setattr(packages, "_execute", lambda *args: pytest.fail("invalid sources reached extraction"))
    with pytest.raises(ValueError, match="hash mismatch"):
        packages.main(["--output", str(output)])
    assert output.read_bytes() == b"prior run"


def test_gold_labels_and_case_ids_only_affect_scoring(monkeypatch):
    dataset = packages.load_gold_dataset()
    first = dataset.cases[0]
    field = "capital_call_amount"
    altered = replace(
        first, case_id="relabelled", canonical_record={}, expected_values={field: "999"},
        expected_field_results={field: {"status": "MISMATCH", "severity": "HIGH", "difference": "999"}},
        expected_overall_status="MISMATCH", reviewer_label={"requires_human_review": True},
    )
    monkeypatch.setattr(packages, "load_gold_dataset", lambda: replace(dataset, cases=(altered,)))
    for result in packages.run_packages()["modes"].values():
        case, = result["cases"]
        assert case["overall"] == "PASS"
        assert case["extraction_errors"] == [field]
        assert case["controls"][field]["errors"] == ["status", "severity", "difference"]
        assert result["numeric_difference"]["numerator"] == 0
        assert result["escalation"]["cases"]["fn"] == ["relabelled"]
