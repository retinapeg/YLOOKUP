"""Deterministic reconciliation rules for extracted fund documents."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, localcontext
from typing import TYPE_CHECKING, Mapping
import unicodedata

from .models import (
    DocumentType,
    ExtractedDocument,
    ExtractedField,
    FieldValue,
    FundRecord,
    ReconciliationItem,
    ReconciliationReport,
    ReconciliationStatus,
    Severity,
    SupportingEvidence,
)
from .normalization import (
    AmbiguousValueError,
    NormalizationError,
    NormalizedMoney,
    UnsupportedValueError,
    format_amount,
    normalize_currency_code,
    normalize_monetary_evidence,
    normalize_monetary_value,
)

if TYPE_CHECKING:
    from .register import RegisterRow


NUMERIC_FIELDS = frozenset(
    {"commitment_amount", "capital_call_amount", "management_fee"}
)
DATE_FIELDS = frozenset({"call_date", "due_date"})

_FIELD_SEVERITY: dict[str, Severity] = {
    "fund_name": Severity.HIGH,
    "investor_name": Severity.HIGH,
    "commitment_amount": Severity.HIGH,
    "capital_call_amount": Severity.HIGH,
    "call_date": Severity.MEDIUM,
    "due_date": Severity.HIGH,
    "currency": Severity.HIGH,
    "bank_account_reference": Severity.MEDIUM,
    "management_fee": Severity.MEDIUM,
    "document_type": Severity.MEDIUM,
}


def _is_missing(value: FieldValue) -> bool:
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    normalized = " ".join(value.split()).casefold()
    return normalized in {"", "n/a", "na", "not available", "not provided", "—", "-"}


def _normalize_text(value: object) -> str:
    raw = getattr(value, "value", value)
    normalized = unicodedata.normalize("NFKC", str(raw))
    return " ".join(normalized.split()).casefold()


def _normalize_reference(value: object) -> str:
    return "".join(character for character in _normalize_text(value) if character.isalnum())


def _as_decimal(value: object) -> Decimal:
    return normalize_monetary_value(value).amount


def _normalized_currency_or_none(value: object) -> str | None:
    if _is_missing(value):
        return None
    try:
        return normalize_currency_code(value)
    except NormalizationError:
        return None


def _monetary_context(
    expected_currency: object,
    observed_currency: object,
    currency_status: ReconciliationStatus | None,
) -> dict[str, object]:
    return {
        "expected_currency": _normalized_currency_or_none(expected_currency),
        "observed_currency": _normalized_currency_or_none(observed_currency),
        "currency_status": currency_status,
    }


def _normalize_extracted_money(extracted: ExtractedField) -> NormalizedMoney:
    """Cross-check a structured amount against its cited source evidence."""

    normalized = normalize_monetary_value(extracted.value)
    if not extracted.evidence:
        return normalized

    if "%" in extracted.evidence:
        raise UnsupportedValueError("percentage evidence is not a monetary amount")
    try:
        evidence = normalize_monetary_evidence(extracted.evidence)
    except UnsupportedValueError:
        # OCR-corrupted evidence cannot validate or invalidate an already
        # structured numeric value. Evidence support remains the independent
        # reviewer's concern; ambiguous or parseable contradictory evidence
        # still forces reconciliation to abstain below.
        return normalized
    if evidence.amount != normalized.amount:
        raise AmbiguousValueError(
            "structured monetary value conflicts with its source evidence"
        )
    if (
        normalized.currency is not None
        and evidence.currency is not None
        and normalized.currency != evidence.currency
    ):
        raise AmbiguousValueError(
            "structured monetary currency conflicts with its source evidence"
        )
    return NormalizedMoney(
        amount=normalized.amount,
        currency=normalized.currency or evidence.currency,
    )


def _as_date(value: object) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip())


def _difference(observed: Decimal, expected: Decimal) -> Decimal:
    """Keep fractional cents even with a small ambient decimal context."""
    with localcontext() as ctx:
        scale = min(expected.as_tuple().exponent, observed.as_tuple().exponent)
        magnitude = max(expected.adjusted(), observed.adjusted())
        ctx.prec = max(ctx.prec, magnitude - scale + 2)
        return observed - expected


def _money(value: Decimal, currency: str) -> str:
    return f"{currency} {format_amount(value)}"


def _low_confidence_severity(
    field_name: str,
    expected: FieldValue,
    extracted: ExtractedField,
    base_severity: Severity,
) -> Severity:
    """Keep matching low-confidence noise low, but prioritize uncertain breaks."""

    observed = extracted.value
    try:
        if field_name in NUMERIC_FIELDS:
            values_match = (
                _as_decimal(expected) == _normalize_extracted_money(extracted).amount
            )
        elif field_name in DATE_FIELDS:
            values_match = _as_date(expected) == _as_date(observed)
        elif field_name == "currency":
            values_match = (
                normalize_currency_code(expected)
                == normalize_currency_code(observed)
            )
        elif field_name == "bank_account_reference":
            values_match = (
                _normalize_reference(expected) == _normalize_reference(observed)
            )
        else:
            values_match = _normalize_text(expected) == _normalize_text(observed)
    except (NormalizationError, TypeError, ValueError):
        return base_severity
    return Severity.LOW if values_match else base_severity


def reconcile_field(
    field_name: str,
    expected: FieldValue,
    extracted: ExtractedField | None,
    *,
    currency: str = "",
    observed_currency: str | None = None,
    currency_status: ReconciliationStatus | None = None,
    numeric_tolerance: Decimal = Decimal("0"),
    confidence_threshold: float = 0.80,
) -> ReconciliationItem:
    """Compare one field without invoking an LLM or any external service."""

    observed = extracted.value if extracted else None
    base_severity = _FIELD_SEVERITY.get(field_name, Severity.MEDIUM)
    monetary_context = (
        _monetary_context(currency, observed_currency, currency_status)
        if field_name in NUMERIC_FIELDS
        else {}
    )

    if extracted is not None and extracted.abstention_reason is not None:
        return ReconciliationItem(
            field=field_name,
            expected=expected,
            observed=observed,
            status=ReconciliationStatus.REVIEW,
            severity=base_severity,
            explanation=(
                "Extraction abstained from this field: "
                f"{extracted.abstention_reason}"
            ),
            provenance=extracted,
            **monetary_context,
        )

    if _is_missing(expected) and _is_missing(observed):
        return ReconciliationItem(
            field=field_name,
            expected=expected,
            observed=observed,
            status=ReconciliationStatus.PASS,
            severity=Severity.NONE,
            explanation="No value is expected and none is present in the document",
            provenance=extracted,
            **monetary_context,
        )

    if _is_missing(observed):
        return ReconciliationItem(
            field=field_name,
            expected=expected,
            observed=None,
            status=ReconciliationStatus.MISSING,
            severity=base_severity,
            explanation="Expected value is missing from the document",
            provenance=extracted,
            **monetary_context,
        )

    if _is_missing(expected):
        return ReconciliationItem(
            field=field_name,
            expected=None,
            observed=observed,
            status=ReconciliationStatus.REVIEW,
            severity=Severity.LOW,
            explanation="Document contains a value that is absent from the fund record",
            provenance=extracted,
            **monetary_context,
        )

    if extracted is not None and extracted.confidence < confidence_threshold:
        return ReconciliationItem(
            field=field_name,
            expected=expected,
            observed=observed,
            status=ReconciliationStatus.REVIEW,
            severity=_low_confidence_severity(
                field_name, expected, extracted, base_severity
            ),
            explanation=(
                "Extraction confidence is below the control threshold; "
                "deterministic comparison abstained"
            ),
            provenance=extracted,
            **monetary_context,
        )

    if field_name in NUMERIC_FIELDS:
        try:
            expected_number = _as_decimal(expected)
            observed_money = _normalize_extracted_money(extracted)
            observed_number = observed_money.amount
            if monetary_context["observed_currency"] is None:
                monetary_context["observed_currency"] = observed_money.currency
            elif (
                observed_money.currency is not None
                and observed_money.currency
                != monetary_context["observed_currency"]
            ):
                raise AmbiguousValueError(
                    "amount evidence conflicts with the document currency"
                )
        except NormalizationError:
            return ReconciliationItem(
                field=field_name,
                expected=expected,
                observed=observed,
                status=ReconciliationStatus.REVIEW,
                severity=base_severity,
                explanation=(
                    "Extracted number could not be normalized safely; "
                    "deterministic comparison abstained"
                ),
                provenance=extracted,
                **monetary_context,
            )

        difference = _difference(observed_number, expected_number)
        if difference.copy_abs() <= numeric_tolerance:
            if currency_status is ReconciliationStatus.PASS:
                explanation = (
                    "Document numeric units match the fund record; currency "
                    "matches in the separate currency control"
                )
            elif currency_status is not None:
                explanation = (
                    "Document numeric units match the fund record; monetary "
                    "equivalence is not asserted because the separate currency "
                    f"control is {currency_status.value}"
                )
            else:
                explanation = (
                    "Document numeric units match the fund record; currency is "
                    "controlled separately"
                )
            return ReconciliationItem(
                field=field_name,
                expected=expected_number,
                observed=observed_number,
                status=ReconciliationStatus.PASS,
                severity=Severity.NONE,
                difference=difference,
                explanation=explanation,
                provenance=extracted,
                **monetary_context,
            )

        direction = "higher" if difference > 0 else "lower"
        if currency_status in (None, ReconciliationStatus.PASS):
            difference_description = _money(difference.copy_abs(), currency)
        else:
            difference_description = f"{difference.copy_abs():f} numeric units"
        return ReconciliationItem(
            field=field_name,
            expected=expected_number,
            observed=observed_number,
            status=ReconciliationStatus.MISMATCH,
            severity=base_severity,
            difference=difference,
            explanation=(
                f"Document numeric value is {difference_description} {direction} "
                "than the fund record; currency is controlled separately"
            ),
            provenance=extracted,
            **monetary_context,
        )

    if field_name in DATE_FIELDS:
        try:
            expected_date = _as_date(expected)
            observed_date = _as_date(observed)
        except (TypeError, ValueError):
            return ReconciliationItem(
                field=field_name,
                expected=expected,
                observed=observed,
                status=ReconciliationStatus.REVIEW,
                severity=base_severity,
                explanation="Extracted value could not be interpreted as an ISO date",
                provenance=extracted,
            )

        difference = (observed_date - expected_date).days
        if difference == 0:
            return ReconciliationItem(
                field=field_name,
                expected=expected_date,
                observed=observed_date,
                status=ReconciliationStatus.PASS,
                severity=Severity.NONE,
                difference=0,
                explanation="Document date matches the fund record",
                provenance=extracted,
            )

        direction = "later" if difference > 0 else "earlier"
        unit = "day" if abs(difference) == 1 else "days"
        return ReconciliationItem(
            field=field_name,
            expected=expected_date,
            observed=observed_date,
            status=ReconciliationStatus.MISMATCH,
            severity=base_severity,
            difference=difference,
            explanation=(
                f"Document date is {abs(difference)} {unit} {direction} than the fund record"
            ),
            provenance=extracted,
        )

    if field_name == "currency":
        try:
            expected_code = normalize_currency_code(expected)
            observed_code = normalize_currency_code(observed)
        except NormalizationError:
            return ReconciliationItem(
                field=field_name,
                expected=expected,
                observed=observed,
                status=ReconciliationStatus.REVIEW,
                severity=base_severity,
                explanation=(
                    "Extracted currency is unsupported; deterministic comparison "
                    "abstained"
                ),
                provenance=extracted,
            )

        if expected_code == observed_code:
            return ReconciliationItem(
                field=field_name,
                expected=expected,
                observed=observed,
                status=ReconciliationStatus.PASS,
                severity=Severity.NONE,
                explanation="Document currency matches the fund record",
                provenance=extracted,
            )
        return ReconciliationItem(
            field=field_name,
            expected=expected,
            observed=observed,
            status=ReconciliationStatus.MISMATCH,
            severity=base_severity,
            explanation="Document currency does not match the fund record",
            provenance=extracted,
        )

    if field_name == "document_type":
        try:
            expected_type = DocumentType(str(getattr(expected, "value", expected)).upper())
            observed_type = DocumentType(str(getattr(observed, "value", observed)).upper())
        except ValueError:
            return ReconciliationItem(
                field=field_name,
                expected=expected,
                observed=observed,
                status=ReconciliationStatus.REVIEW,
                severity=base_severity,
                explanation=(
                    "Extracted document type is unsupported; deterministic "
                    "comparison abstained"
                ),
                provenance=extracted,
            )
        if observed_type is DocumentType.UNKNOWN and expected_type is not DocumentType.UNKNOWN:
            return ReconciliationItem(
                field=field_name,
                expected=expected,
                observed=observed,
                status=ReconciliationStatus.REVIEW,
                severity=base_severity,
                explanation=(
                    "Document type is unknown; deterministic comparison abstained"
                ),
                provenance=extracted,
            )

    if field_name == "bank_account_reference":
        values_match = _normalize_reference(expected) == _normalize_reference(observed)
    else:
        values_match = _normalize_text(expected) == _normalize_text(observed)

    if values_match:
        return ReconciliationItem(
            field=field_name,
            expected=expected,
            observed=observed,
            status=ReconciliationStatus.PASS,
            severity=Severity.NONE,
            explanation="Document value matches the fund record",
            provenance=extracted,
        )

    return ReconciliationItem(
        field=field_name,
        expected=expected,
        observed=observed,
        status=ReconciliationStatus.MISMATCH,
        severity=base_severity,
        explanation="Document value does not match the fund record",
        provenance=extracted,
    )


def _register_control(item: ReconciliationItem, row: RegisterRow) -> ReconciliationItem:
    """An independent register constraint can escalate, never clear a break."""
    record = row.record
    if item.field == "investor_name" and row.ambiguous_rows:
        locations = tuple(f"{row.sheet}!{n}:{n}" for n in row.ambiguous_rows)
        reason = (
            "Other active register rows share the record ID or the case, investor, "
            "fund and payment reference. Confirm the authoritative row against "
            + ", ".join(locations) + "."
        )
    elif item.field == "capital_call_amount" and row.remaining_commitment:
        limit = row.remaining_commitment
        balance = limit.value
        # Only accept the separately parsed literal in the exact selected register.
        if (not isinstance(balance, Decimal) or not balance.is_finite() or balance < 0
                or limit.document_id != row.document_id or limit.sheet != row.sheet
                or not limit.cell):
            raise ValueError("invalid remaining commitment evidence")
        locations = (f"{limit.sheet}!{limit.cell}",)
        amount = record.capital_call_amount
        comparison = "Register call"
        # Never compare units across currencies or rely on an ungrounded amount.
        if (item.currency_status == ReconciliationStatus.PASS and item.difference is not None
                and item.provenance is not None):
            observed = _normalize_extracted_money(item.provenance).amount
            if observed > amount:
                amount, comparison = observed, "Notice call"
        if amount > balance:
            excess = _difference(amount, balance)
            reason = (
                f"{comparison} exceeds the remaining commitment of "
                f"{_money(balance, record.currency)} at {locations[0]} "
                f"by {_money(excess, record.currency)}."
            )
        elif balance > record.commitment_amount:
            reason = (
                f"Remaining commitment of {_money(balance, record.currency)} "
                f"at {locations[0]} exceeds the total commitment."
            )
        else:
            return item
    else:
        return item

    status = ReconciliationStatus.REVIEW if item.status == ReconciliationStatus.PASS else item.status
    return item.model_copy(update={
        "status": status, "severity": Severity.HIGH, "register_locations": locations,
        "explanation": f"{reason} {item.explanation}",
    })


def _supporting_control(
    record: FundRecord, source: SupportingEvidence,
) -> ReconciliationItem:
    """Check one explicitly selected second notice or receipt, without a model."""
    missing = ExtractedField(
        source=source.source, document_id=source.document_id, confidence=0,
        abstention_reason="No eligible supporting evidence could be verified.",
    )
    if source.role == "notice":
        first = source.primary_notice_id
        second = source.fields.get("document_id")
        unknown = not (first and first.value and second and second.value)
        duplicate = source.primary_sha256 == source.document_id or (
            not unknown and _normalize_text(first.value) == _normalize_text(second.value)
        )
        if duplicate:
            reason = "The two notices have identical bytes or the same notice ID. Check for a duplicate."
        elif unknown:
            reason = "A unique notice ID could not be verified in both files."
        else:
            reason = "The two selected notices have different IDs."
        if first:
            reason += f" Primary notice ID on page {first.page}: {first.value}."
        hold = duplicate or unknown or source.requires_source_review
        return ReconciliationItem(
            field="document_id", expected="Distinct notice IDs",
            observed=second.value if second else None, provenance=second or missing,
            status=ReconciliationStatus.REVIEW if hold else ReconciliationStatus.PASS,
            severity=Severity.HIGH if hold else Severity.NONE, explanation=reason,
        )

    amount = source.fields.get("payment_amount")
    investor = source.fields.get("investor_name")
    reference = source.fields.get("bank_account_reference")
    receipt = source.fields.get("receipt_id")
    item = ReconciliationItem(
        field="payment_amount", expected=record.capital_call_amount,
        observed=amount.value if amount else None, provenance=amount or missing,
        expected_currency=record.currency, status=ReconciliationStatus.REVIEW,
        severity=Severity.HIGH, explanation=(
            "Check the receipt title, receipt ID, investor, payment reference and amount. "
            "A single, current receipt with explicit currency is required."
        ),
    )
    if (not amount or not investor or not reference or not receipt or not receipt.value
            or source.requires_source_review):
        return item
    try:
        # Re-read the whole receipt literal. The permissive compatibility
        # fallback for older OCR observations is never used for settlement.
        payment = normalize_monetary_evidence(amount.evidence)
        if payment.amount != amount.value or payment.amount < 0 or not payment.currency:
            return item
    except NormalizationError:
        return item
    item.observed_currency = payment.currency
    if (_normalize_text(investor.value) != _normalize_text(record.investor_name)
            or not record.bank_account_reference or not reference.value
            or not _normalize_reference(record.bank_account_reference)
            or _normalize_reference(reference.value) != _normalize_reference(record.bank_account_reference)):
        item.explanation = "The receipt investor or payment reference does not match the register."
        return item
    if payment.currency != record.currency:
        item.currency_status = ReconciliationStatus.MISMATCH
        item.explanation = "The receipt and register currencies differ. No conversion or subtraction was made."
        return item
    item.currency_status = ReconciliationStatus.PASS
    item.difference = _difference(payment.amount, record.capital_call_amount)
    if item.difference:
        item.status = ReconciliationStatus.MISMATCH
        direction = "shortfall" if item.difference < 0 else "overpayment"
        item.explanation = (
            f"Receipt {direction} of {_money(item.difference.copy_abs(), record.currency)} "
            "against the selected register call. Check settlement independently."
        )
    else:
        item.status = ReconciliationStatus.PASS
        item.severity = Severity.NONE
        item.explanation = "The selected receipt amount, currency, reference and investor match the register."
    return item


def reconcile_document(
    fund_record: FundRecord | Mapping[str, object],
    document: ExtractedDocument | Mapping[str, object],
    *,
    register_row: RegisterRow | None = None,
    supporting: SupportingEvidence | None = None,
    numeric_tolerance: Decimal = Decimal("0"),
    confidence_threshold: float = 0.80,
) -> ReconciliationReport:
    """Reconcile all canonical fields in a stable, deterministic order."""

    if not isinstance(fund_record, FundRecord):
        fund_record = FundRecord.model_validate(fund_record)
    if not isinstance(document, ExtractedDocument):
        document = ExtractedDocument.model_validate(document)

    if fund_record.case_id != document.case_id:
        raise ValueError("fund record and extracted document case_id values must match")

    extracted_fields = dict(document.fields)
    if "document_type" not in extracted_fields:
        extracted_fields["document_type"] = ExtractedField(
            value=document.document_type.value,
            source=document.source_document,
            page=None,
            confidence=0.90,
            evidence=None,
            method=document.extraction_method,
        )

    record_values = fund_record.reconciliation_values()
    currency_field = extracted_fields.get("currency")
    currency_result = reconcile_field(
        "currency",
        record_values["currency"],
        currency_field,
        confidence_threshold=confidence_threshold,
    )
    document_currency = currency_field.value if currency_field is not None else None

    results = []
    for field_name, expected in record_values.items():
        if field_name == "currency":
            results.append(currency_result)
            continue
        results.append(
            reconcile_field(
                field_name,
                expected,
                extracted_fields.get(field_name),
                currency=fund_record.currency,
                observed_currency=document_currency,
                currency_status=currency_result.status,
                numeric_tolerance=numeric_tolerance,
                confidence_threshold=confidence_threshold,
            )
        )

    if register_row is not None:
        if register_row.record != fund_record:
            raise ValueError("selected register row does not match the expected record")
        results = [_register_control(item, register_row) for item in results]

    if supporting is not None:
        if (supporting.primary_source != document.source_document
                or document.source_sha256 != supporting.primary_sha256
                or any(f.document_id and f.document_id != supporting.primary_sha256
                       for f in document.fields.values())):
            raise ValueError("supporting evidence belongs to a different primary notice")
        results.append(_supporting_control(fund_record, supporting))

    counts = {status.value: 0 for status in ReconciliationStatus}
    for result in results:
        counts[result.status.value] += 1

    if counts[ReconciliationStatus.MISMATCH.value]:
        overall = ReconciliationStatus.MISMATCH
    elif counts[ReconciliationStatus.MISSING.value]:
        overall = ReconciliationStatus.MISSING
    elif counts[ReconciliationStatus.REVIEW.value]:
        overall = ReconciliationStatus.REVIEW
    else:
        overall = ReconciliationStatus.PASS

    return ReconciliationReport(
        case_id=document.case_id or fund_record.case_id,
        source_document=document.source_document,
        document_type=document.document_type,
        overall_status=overall,
        requires_source_review=(
            document.requires_source_review or bool(supporting and supporting.requires_source_review)
        ),
        results=results,
        counts=counts,
    )


# Backwards-friendly name for callers that treat extraction as another record.
reconcile_records = reconcile_document
