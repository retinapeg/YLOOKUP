"""Read a register snapshot into explicit, independently selectable records.

This adapter never sees the notice. Cases and investor names need not be unique.
The caller selects a physical row and retains its register digest and locators.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from uuid import uuid4

from app.errors import WorkflowError, WorkflowErrorCode, WorkflowStage
from app.file_handling import ValidatedUpload, validate_upload
from app.ingestion import (
    SheetCell,
    column_letter,
    contains_untrusted_instruction,
    is_archived_source,
    read_spreadsheet,
)
from app.models import ExtractedField, FundRecord
from app.normalization import normalize_currency_code, normalize_monetary_value


@dataclass(frozen=True, slots=True, repr=False)
class RegisterRow:
    """One selectable row. Its scope is (document_id, sheet, row_number)."""

    record: FundRecord
    record_id: str
    row_number: int
    sheet: str
    document_id: str
    source: str
    evidence: dict[str, ExtractedField]


_REQUIRED = {
    "fund_name", "investor_name", "commitment_amount", "capital_call_amount",
    "call_date", "due_date", "currency", "document_type",
}


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or not value.strip().isprintable():
        raise ValueError("expected a non-empty text cell")
    text = value.strip()
    if text.startswith(("=", "@", "+", "-")):
        raise ValueError("formula-like text in register")
    return text


def _date(value: object) -> date:
    if isinstance(value, datetime):
        if value.time() != time.min:
            raise ValueError("a register date cannot contain a time")
        return value.date()
    if isinstance(value, date):
        return value
    text = _text(value)
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        raise ValueError("expected ISO register date")
    return date.fromisoformat(text)


def _money(cell: SheetCell, currency: str) -> Decimal:
    value = cell.value
    if "%" in cell.number_format:
        raise ValueError("percentage in monetary column")
    if isinstance(value, str):
        # The exported register may preserve fractional cents. A single
        # three-digit suffix after a short integer could instead be grouping.
        # Use the same Unicode normalization as the monetary parser.
        # A sign or currency around a literal cannot resolve its scale.
        text = unicodedata.normalize("NFKC", value).strip()
        if re.fullmatch(r"\D*[0-9]{1,3}[.,][0-9]{3}\D*", text):
            raise ValueError("ambiguous monetary grouping")
        if re.fullmatch(r"[0-9]{4,}\.[0-9]{3}", text):
            value = Decimal(text)
    # Apply the same magnitude bound as the text normalizer to typed
    # spreadsheet amounts and fractional-cent exports. Decimal context is
    # process-local configuration, not a financial acceptance policy.
    money = normalize_monetary_value(value)
    if money.amount.adjusted() >= 26:
        raise ValueError("amount exceeds control precision")
    if money.currency is not None and money.currency != currency:
        raise ValueError("money and register currency do not agree")
    if not isinstance(value, str):
        # In Excel's [$£-809] the dollar introduces a locale directive.
        # Only the following pound sign is a currency marker.
        markers = re.findall(
            r'\[\$([^-\]]*)(?:-[^\]]*)?\]|"([A-Za-z]{3})"|([£€$])',
            cell.number_format,
        )
        for directive, literal, symbol in markers:
            token = directive or literal or symbol
            if token and currency != normalize_currency_code(token):
                raise ValueError("cell format and register currency do not agree")
    return money.amount


def _blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _record(fields: dict[str, SheetCell]) -> tuple[FundRecord, str]:
    def optional(key: str) -> SheetCell | None:
        cell = fields.get(key)
        return None if cell is None or _blank(cell.value) else cell

    case_id = optional("case_id") or optional("record_id")
    if case_id is None:
        raise ValueError("missing register row identifier")
    record_id = optional("record_id") or case_id
    currency = normalize_currency_code(_text(fields["currency"].value))
    fee = optional("management_fee")
    reference = optional("bank_account_reference")
    record = FundRecord(
        case_id=_text(case_id.value),
        fund_name=_text(fields["fund_name"].value),
        investor_name=_text(fields["investor_name"].value),
        commitment_amount=_money(fields["commitment_amount"], currency),
        capital_call_amount=_money(fields["capital_call_amount"], currency),
        call_date=_date(fields["call_date"].value),
        due_date=_date(fields["due_date"].value),
        currency=currency,
        bank_account_reference=_text(reference.value) if reference else None,
        management_fee=_money(fee, currency) if fee else None,
        document_type=_text(fields["document_type"].value).upper(),
    )

    return record, _text(record_id.value)


def _read_rows(upload: ValidatedUpload) -> list[RegisterRow]:
    sheets = read_spreadsheet(upload)
    if len(sheets) > 1:
        sheets = [pair for pair in sheets if pair[0].casefold() == "lp register"]
    if len(sheets) != 1:
        raise ValueError("expected a single register worksheet")

    sheet, grid = sheets[0]
    if is_archived_source(upload.original_name) or is_archived_source(sheet):
        raise ValueError("archived register")
    digest = hashlib.sha256(upload.data).hexdigest()
    rows: list[RegisterRow] = []
    columns: dict[str, int] = {}
    used_columns: set[int] = set()
    for number, cells in enumerate(grid, start=1):
        if any(cell.data_type in ("f", "e") for cell in cells):
            raise ValueError("formulas and error cells are unsupported")
        texts = [cell.value for cell in cells if isinstance(cell.value, str)]
        if contains_untrusted_instruction(" ".join(texts)):
            raise ValueError("instruction in register")
        if all(_blank(cell.value) for cell in cells):
            continue
        if not columns:
            for i, cell in enumerate(cells):
                if _blank(cell.value):
                    continue
                key = "_".join(_text(cell.value).casefold().split())
                if key in columns:
                    raise ValueError("duplicate register header")
                columns[key] = i
            if not _REQUIRED.issubset(columns) or not {"record_id", "case_id"}.intersection(columns):
                raise ValueError("missing required register headers")
            used_columns = set(columns.values())
            continue

        if any(i not in used_columns and not _blank(cell.value) for i, cell in enumerate(cells)):
            raise ValueError("data outside the register headers")
        fields = {key: cells[i] for key, i in columns.items() if i < len(cells)}
        if "record_status" in columns and _text(fields["record_status"].value).upper() != "ACTIVE":
            continue

        record, record_id = _record(fields)
        evidence = {}
        for key, value in record.reconciliation_values().items():
            location = f"{column_letter(columns[key] + 1)}{number}" if key in columns else None
            # Preserve the raw scalar, not the cell's rounded display format.
            raw = fields[key].value if value is not None else None
            if isinstance(raw, datetime):
                raw = raw.date()
            evidence[key] = ExtractedField(
                value=value,
                source=upload.original_name,
                source_type=upload.suffix[1:],
                document_id=digest,
                sheet=sheet,
                cell=location,
                evidence=str(raw) if raw is not None else None,
                confidence=1.0 if value is not None else 0.0,
                extractor="register",
                abstention_reason=None if value is not None else (
                    "Register cell is blank." if location else "Register column is absent."
                ),
            )
        rows.append(RegisterRow(
            record=record, record_id=record_id, row_number=number,
            sheet=sheet, document_id=digest, source=upload.original_name, evidence=evidence,
        ))
    if not rows:
        raise ValueError("no active register rows")
    return rows


def parse_register(
    filename: str,
    content: bytes,
    *,
    content_type: str | None = None,
    request_id: str | None = None,
) -> list[RegisterRow]:
    """Parse an XLSX/CSV snapshot or fail closed with a safe workflow error.

    Select the LP Register worksheet or the workbook's sole worksheet.
    The first non-empty row must name the fields in _REQUIRED and one of
    case_id or record_id. Typed Excel dates and YYYY-MM-DD text are accepted.
    Optional columns include management_fee and bank_account_reference.
    If record_status is present, only ACTIVE rows are selectable.
    Return all candidates in source order, including duplicate case IDs.
    """
    request_id = request_id or str(uuid4())
    upload = validate_upload(filename, content, content_type, request_id=request_id)
    if upload.suffix not in {".xlsx", ".csv"}:
        raise WorkflowError(
            WorkflowErrorCode.UNSUPPORTED_FILE_TYPE,
            stage=WorkflowStage.FILE_VALIDATION,
            request_id=request_id,
        )
    try:
        return _read_rows(upload)
    except WorkflowError:
        raise
    except Exception as exc:
        raise WorkflowError(
            WorkflowErrorCode.MALFORMED_XLSX,
            stage=WorkflowStage.XLSX_PARSING,
            request_id=request_id,
        ) from exc
