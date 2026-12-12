"""Independent monetary review must compare the entire cited literal."""

from decimal import Decimal

import pytest

from app.evals.schema import load_gold_dataset
from app.extraction import extract_document
from app.models import (
    DocumentType,
    ExtractedField,
    FundRecord,
    ReconciliationItem,
    ReconciliationReport,
    ReconciliationStatus,
    Severity,
)
from app.reconciliation import reconcile_document
from app.review import OpenAICompatibleEvidenceReviewer, ReviewStatus, review_reconciliation


def _finding(literal, extracted, *, response=None):
    observed = Decimal(extracted)
    field = ReconciliationItem(
        field="capital_call_amount", expected=observed, observed=observed,
        status=ReconciliationStatus.PASS, severity=Severity.NONE,
        explanation="Record and extraction agree", difference=Decimal(0),
        provenance=ExtractedField(
            value=observed, source="notice.txt", page=1, confidence=1,
            evidence=f"Amount Due: {literal}",
        ),
    )
    report = ReconciliationReport(
        case_id="local", source_document="notice.txt", document_type=DocumentType.CAPITAL_CALL,
        results=[field], counts={"PASS": 1}, overall_status=ReconciliationStatus.PASS,
    )
    reviewer = OpenAICompatibleEvidenceReviewer(transport=lambda _: response) if response else None
    finding = review_reconciliation(report, reviewer=reviewer).findings[0]
    assert report.results[0].status is ReconciliationStatus.PASS
    assert finding.source_references[0].evidence == f"Amount Due: {literal}"
    return finding


def test_european_notice_has_no_spurious_zero_challenges():
    case = load_gold_dataset().case("CC-009")
    path = case.primary_document.path
    notice = extract_document(path, content=path.read_bytes(), case_id=case.case_id)
    report = reconcile_document(FundRecord.model_validate(case.canonical_record), notice)
    reviewed = review_reconciliation(report)
    assert report.overall_status is ReconciliationStatus.PASS
    for field, amount in (("commitment_amount", "10000000.00"), ("capital_call_amount", "625000.00")):
        finding = reviewed.finding_for(field)
        assert finding.reviewed_value == Decimal(amount)
        assert finding.status is ReviewStatus.SUPPORTED
        assert finding.challenged_value is None
        assert not finding.requires_human_review


@pytest.mark.parametrize(("literal", "amount"), [
    ("EUR 625.000,00.", "625000.00"),
    ("GBP 625,25", "625.25"),
    ("£625,000.25", "625000.25"),
    ("12.345,67 EUR", "12345.67"),
    ("GBP 12 345,67", "12345.67"),
    ("£12’345.67", "12345.67"),
    ("(GBP 12.345,67)", "-12345.67"),
    ("EUR −625.000,05", "-625000.05"),
    ("EUR 10.500,01 or 12,5% of commitment", "10500.01"),
    ("EUR 10.500,01 payable by 20 September 2026", "10500.01"),
    ("EUR 625.000,00 or EUR 625,000.00", "625000.00"),
])
def test_whole_localized_literals_survive_independent_review(literal, amount):
    finding = _finding(literal, amount)
    assert finding.status is ReviewStatus.SUPPORTED
    assert finding.challenged_value is None


@pytest.mark.parametrize(("literal", "extracted", "alternative"), [
    ("GBP 625.000,00", "0", "625000.00"),
    ("EUR 625.000,01", "625000.00", "625000.01"),
    ("EUR 625.000,00", "625000.005", "625000.00"),
    ("GBP 625,00", "62500", "625.00"),
    ("(GBP 12.345,67)", "12345.67", "-12345.67"),
])
def test_wrong_units_sign_or_fraction_remain_visible(literal, extracted, alternative):
    finding = _finding(literal, extracted)
    assert finding.status is ReviewStatus.CHALLENGE
    assert finding.challenged_value == Decimal(alternative)
    assert finding.requires_human_review


@pytest.mark.parametrize("literal", [
    "EUR 62.5.000,00", "EUR 10..000,00", "GBP 1,00,00", "GBP 0.005", "12,5%",
])
def test_invalid_grouping_or_percentage_does_not_yield_a_fragment(literal):
    finding = _finding(literal, "0")
    assert finding.status is ReviewStatus.INSUFFICIENT_EVIDENCE
    assert finding.challenged_value is None
    assert finding.requires_human_review


@pytest.mark.parametrize("response", [None, {"status": "SUPPORTED", "review_reason": "Unambiguous."}])
def test_competing_european_amounts_still_require_review(response):
    finding = _finding("EUR 625.000,00 or EUR 625.000,03", "625000.00", response=response)
    assert finding.status is ReviewStatus.CHALLENGE
    assert finding.challenged_value == Decimal("625000.03")
    assert finding.requires_human_review


def test_model_cannot_use_the_decimal_tail_as_a_challenged_amount():
    finding = _finding("GBP 625.000,00", "625000.00", response={
        "status": "CHALLENGE", "review_reason": "Alternative", "challenged_value": "0",
    })
    assert finding.status is ReviewStatus.CHALLENGE
    assert finding.challenged_value is None
    assert finding.requires_human_review


@pytest.mark.parametrize("competing", [
    "GBP 625.000,00",
    "EUR 62.5.000,00",
    "EUR 625..000,00",
])
@pytest.mark.parametrize("response", [None, {"status": "SUPPORTED", "review_reason": "Unambiguous."}])
def test_competing_units_or_broken_grouping_cannot_be_ignored(competing, response):
    finding = _finding(f"EUR 625.000,00 or {competing}", "625000.00", response=response)
    assert finding.status is ReviewStatus.INSUFFICIENT_EVIDENCE
    assert finding.challenged_value is None
    assert finding.requires_human_review
