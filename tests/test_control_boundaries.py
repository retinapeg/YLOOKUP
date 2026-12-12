"""Evidence and financial representation checks independent of evaluation fixtures."""

import csv
from datetime import date
from decimal import Decimal, localcontext
from io import BytesIO, StringIO

import pytest
from openpyxl import Workbook

from app.errors import WorkflowError
from app.extraction import (
    OpenAICompatibleExtractor,
    extract_document,
    extract_indexed_document,
    extract_text,
)
from app.ingestion import ingest_bytes
from app.models import ExtractionMethod, ReconciliationStatus
from app.reconciliation import reconcile_document
from app.register import parse_register
from app.retrieval import HybridIndex


def _register_bytes(amount, suffix):
    headers = [
        "case_id", "fund_name", "investor_name", "currency", "commitment_amount",
        "capital_call_amount", "call_date", "due_date", "document_type",
    ]
    row = [
        "025", "Example Fund", "Sample Partner", "GBP", "9000000.00",
        amount, "2026-01-01", "2026-01-15", "CAPITAL_CALL",
    ]
    if suffix == "csv":
        stream = StringIO()
        csv.writer(stream).writerows([headers, row])
        return stream.getvalue().encode()
    stream = BytesIO()
    workbook = Workbook()
    workbook.active.append(headers)
    workbook.active.append(row)
    workbook.save(stream)
    workbook.close()
    return stream.getvalue()


@pytest.mark.parametrize("suffix", ["csv", "xlsx"])
@pytest.mark.parametrize("amount", [
    "£625.005", "GBP 625.005", "+625.005", "625.005 GBP", "625,005 £",
    "GBP +625.005", "ＧＢＰ ６２５．００５",
])
def test_register_cannot_disambiguate_three_digits_with_a_currency_or_sign(suffix, amount):
    with pytest.raises(WorkflowError):
        parse_register(f"register.{suffix}", _register_bytes(amount, suffix))


@pytest.mark.parametrize(("amount", "expected"), [
    ("£625,005.00", "625005.00"),
    ("625.005,00 GBP", "625005.00"),
    ("625000.005", "625000.005"),
    ("+GBP 625.05", "625.05"),
    (625.005, "625.005"),
])
def test_unambiguous_excel_amounts_still_preserve_fractional_cents(amount, expected):
    row, = parse_register("register.xlsx", _register_bytes(amount, "xlsx"))
    assert row.record.capital_call_amount == Decimal(expected)
    assert row.evidence["capital_call_amount"].evidence == str(amount)


@pytest.mark.parametrize("indexed", [True, False])
def test_model_whitespace_cannot_remove_currency_conflict(indexed):
    original = "Capital Call Amount: EUR 625 000"
    content = f"Currency: GBP\n{original}".encode()
    model = OpenAICompatibleExtractor(transport=lambda prompt: {"fields": {
        "capital_call_amount": {
            "page": 1, "value": "625000", "confidence": 1.0,
            "evidence": "Capital Call Amount: EUR 625\t000",
        }
    }})
    row, = parse_register("register.csv", _register_bytes("625000", "csv"))
    if indexed:
        index = HybridIndex.build_sparse([ingest_bytes("notice.txt", content)])
        document = extract_indexed_document(
            index, case_id=row.record.case_id, mode="bm25", extractor=model,
        )
    else:
        document = extract_document(
            "notice.txt", content=content, case_id=row.record.case_id, extractor=model,
        )
    field = document.fields["capital_call_amount"]
    assert field.method is ExtractionMethod.OPENAI_COMPATIBLE
    assert field.evidence == original
    result = reconcile_document(row.record, document)
    amount = next(i for i in result.results if i.field == "capital_call_amount")
    assert amount.status is ReconciliationStatus.REVIEW
    assert amount.difference is None


@pytest.mark.parametrize(("field", "label", "statement", "proposal"), [
    ("capital_call_amount", "Amount Due: GBP 625000", "The capital call amount is GBP 650000.", "625000"),
    ("capital_call_amount", "Amount Due: GBP 625000", "The capital call amount is USD 625000.", "625000"),
    ("management_fee", "Management Fee: GBP 12.50", "The management fee is GBP 13.50.", "12.50"),
    ("due_date", "Due Date: 2026-01-15", "Payment is due by 20 January 2026.", "2026-01-15"),
])
def test_contested_label_cannot_be_selected_by_model_or_short_context(field, label, statement, proposal):
    content = f"{label}\f{statement}".encode()
    model = OpenAICompatibleExtractor(transport=lambda prompt: {"fields": {
        field: {"page": 1, "value": proposal, "confidence": 1.0, "evidence": label},
    }})
    index = HybridIndex.build_sparse([ingest_bytes("notice.txt", content)])
    for document in (
        extract_document("notice.txt", content=content, extractor=model),
        extract_indexed_document(index, case_id="025", mode="bm25", top_k=1, extractor=model),
    ):
        value = document.fields[field]
        assert value.value is None
        assert "conflicting" in value.abstention_reason


def test_consistent_statement_and_prior_period_do_not_replace_the_citation():
    label = "Amount Due: GBP 625,000.00"
    document = extract_text(
        f"{label}\nThe capital call amount is GBP 625000.\n"
        "The previous capital call amount was GBP 12.00.\n"
        "Due Date: 2026-01-15\nPayment is due by 15 January 2026."
    )
    assert document.value_for("capital_call_amount") == Decimal("625000")
    assert document.fields["capital_call_amount"].evidence == label
    assert document.value_for("due_date") == date(2026, 1, 15)


@pytest.mark.parametrize("currency", ["Currency: GBP", "Commitment: GBP 9000000"])
def test_unmarked_label_cannot_hide_direct_conflict_with_document_currency(currency):
    original = f"{currency}\nAmount Due: 625000\nThe capital call amount is USD 625000."
    field = extract_text(original).fields["capital_call_amount"]
    assert field.value is None
    assert "conflicting" in field.abstention_reason
    consistent = extract_text(original.replace("USD", "GBP"))
    assert consistent.value_for("capital_call_amount") == Decimal("625000")
    assert consistent.fields["capital_call_amount"].evidence == "Amount Due: 625000"


def test_document_type_label_must_agree_with_an_explicit_notice_title():
    document = extract_text("Distribution Notice\nDocument Type: Capital Call")
    assert document.document_type.value == "UNKNOWN"
    assert document.value_for("document_type") is None
    assert "conflicting" in document.fields["document_type"].abstention_reason


@pytest.mark.parametrize("precision", [5, 100])
def test_register_limits_and_fractional_cents_are_independent_of_decimal_context(precision):
    with localcontext() as context:
        context.prec = precision
        row, = parse_register("register.csv", _register_bytes("625000.005", "csv"))
        assert row.record.capital_call_amount == Decimal("625000.005")
        with pytest.raises(WorkflowError):
            parse_register("register.csv", _register_bytes("1" + "0" * 26 + ".005", "csv"))
