"""The selected register can add a hold without hiding the notice comparison."""

from dataclasses import replace
from decimal import Decimal, localcontext
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.extraction import extract_document
from app.models import ReconciliationStatus, ReviewDecision, Severity
from app.reconciliation import reconcile_document
from app.register import parse_register
from app.review import review_reconciliation
from app.storage import AuditStore


FIXTURES = Path(__file__).resolve().parents[1] / "data" / "evals"


def _load(case, suffix="xlsx"):
    path = FIXTURES / f"investor_register.{suffix}"
    content = path.read_bytes()
    rows = parse_register(path.name, content)
    row = next(r for r in rows if r.record.case_id == case)
    notice = next((FIXTURES / "notices").glob(case.lower() + "_*.txt"))
    return content, row, notice


@pytest.mark.parametrize("mode", ["full", "bm25"])
@pytest.mark.parametrize("suffix", ["csv", "xlsx"])
@pytest.mark.parametrize("case,field,extra", [
    ("CC-007", "investor_name", "8:8"),
    ("CC-025", "capital_call_amount", "H28"),
])
def test_register_hold_survives_review_and_audit(
    monkeypatch, tmp_path, mode, suffix, case, field, extra,
):
    import streamlit_app as ui

    class State(dict):
        __getattr__ = dict.__getitem__
        __setattr__ = dict.__setitem__

    state = State(notice_mode=mode)
    monkeypatch.setattr(ui, "st", SimpleNamespace(session_state=state))
    content, row, notice = _load(case, suffix)
    ui._run_notice(
        filename=notice.name, content=notice.read_bytes(), content_type="text/plain",
        request_id=str(uuid4()), register_row=row, register_bytes=content,
    )
    item = next(r for r in state.report.results if r.field == field)
    assert item.register_locations == (f"{row.sheet}!{extra}",)
    assert item.status is ReconciliationStatus.REVIEW
    assert item.severity is Severity.HIGH
    assert state.review_report.finding_for(field).requires_human_review
    assert item.provenance.evidence in notice.read_text()
    if field == "capital_call_amount":
        assert item.expected == item.observed == Decimal("700000")
        assert item.difference == 0
        assert "GBP 625,000" in item.explanation and "GBP 75,000" in item.explanation
    else:
        assert "Other active register rows" in item.explanation
    assert state.document_id != ui._document_scope_id(
        notice.read_bytes(), row.record, state.document, row,
    )
    store = AuditStore(tmp_path / "audit.db")
    event = ui._new_audit_event(
        item, ReviewDecision.NEEDS_INVESTIGATION,
        "Contact the administrator about the register.", request_id=str(uuid4()),
    )
    store.append(event)
    saved, = store.list_events(document_id=state.document_id)
    assert saved.register_sha256 == row.document_id
    assert saved.register_location.endswith(f"{row.sheet}!{extra}")
    assert f"{row.sheet}!{row.evidence[field].cell}" in saved.register_location


def test_balance_excess_and_signed_variance_are_independent_at_fractional_cents():
    _, row, path = _load("CC-025")
    notice = extract_document(path, case_id=row.record.case_id)
    # Extra precision belongs to the register. Three decimal places on an
    # untyped notice are deliberately treated as ambiguous grouping.
    record = row.record.model_copy(update={"capital_call_amount": Decimal("624999.995")})
    limit = row.remaining_commitment.model_copy(update={
        "value": Decimal("624999.995"), "evidence": "624999.995",
    })
    row = replace(row, record=record, remaining_commitment=limit)
    amount = notice.fields["capital_call_amount"]
    amount.value = Decimal("625000.00")
    amount.evidence = "Capital Call Amount: GBP 625000.00"
    with localcontext() as ctx:
        ctx.prec = 4
        report = reconcile_document(record, notice, register_row=row)
    result = next(r for r in report.results if r.field == "capital_call_amount")
    assert result.status is ReconciliationStatus.MISMATCH
    assert result.difference == Decimal("0.005")
    assert "Notice call exceeds" in result.explanation and "by GBP 0.005" in result.explanation


def test_no_cross_currency_balance_comparison_or_implicit_row_change():
    _, row, path = _load("CC-025")
    doc = extract_document(path, case_id=row.record.case_id)
    record = row.record.model_copy(update={"capital_call_amount": Decimal("625000")})
    with pytest.raises(ValueError, match="register row"):
        reconcile_document(record, doc, register_row=row)
    row = replace(row, record=record)
    doc.fields["currency"].value = "USD"
    doc.fields["capital_call_amount"].evidence = "Capital Call Amount: USD 700000.00"
    report = reconcile_document(record, doc, register_row=row)
    assert not any(r.register_locations for r in report.results)
    assert any(r.field == "currency" for r in report.exceptions)


def test_same_investor_with_distinct_sleeves_has_no_duplicate_identity_hold():
    _, row, path = _load("CC-024")
    doc = extract_document(path, case_id=row.record.case_id)
    report = reconcile_document(row.record, doc, register_row=row)
    assert not report.exceptions
    assert not any(f.requires_human_review for f in review_reconciliation(report).findings)
