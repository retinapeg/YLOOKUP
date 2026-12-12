"""Bind typed workbook values to the decimal literals stored in worksheet XML."""

import io
import zipfile
from datetime import date
from decimal import Decimal
from xml.etree import ElementTree as ET

import pytest
from openpyxl import Workbook

from app.errors import WorkflowError
from app.file_handling import validate_upload
from app.ingestion import IngestionError, ingest_bytes, read_spreadsheet, read_xlsx_sheets
from app.register import parse_register

_SHEET = "xl/worksheets/sheet2.xml"
_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def _register(literal, *, formula=False, date_literal=None, iso_dates=False, implicit=False):
    # openpyxl also rounds on write. Insert the literal in the original
    # XML to exercise the reader independently of any writer's precision.
    book = Workbook(iso_dates=iso_dates)
    book.active.title = "Cover"
    book.active["A1"] = 108.25
    sheet = book.create_sheet("LP Register")
    sheet.append([
        "case_id", "fund_name", "investor_name", "currency", "call_date", "due_date",
        "commitment_amount", "capital_call_amount", "document_type",
    ])
    sheet.append([])
    sheet.append([
        "CC-X", "Example", "Client", "GBP", date(2026, 2, 16), date(2026, 3, 5),
        3, "=1+1" if formula else 2, "CAPITAL_CALL",
    ])
    sheet["H3"].number_format = "#,##0.00"
    buffer = io.BytesIO()
    book.save(buffer)
    book.close()

    out = io.BytesIO()
    with zipfile.ZipFile(buffer) as source, zipfile.ZipFile(out, "w") as target:
        for name in source.namelist():
            data = source.read(name)
            if name == _SHEET:
                root = ET.fromstring(data)
                amount = root.find(f".//{_NS}c[@r='H3']")
                amount.find(f"{_NS}v").text = literal
                if implicit:
                    del amount.attrib["r"]
                    del amount.attrib["t"]
                if date_literal is not None:
                    root.find(f".//{_NS}c[@r='F3']/{_NS}v").text = date_literal
                data = ET.tostring(root, encoding="utf-8")
            target.writestr(name, data)
    return out.getvalue()


@pytest.mark.parametrize("literal", [
    "10000000000000000.50", "1.00000000000000005E+16", "1.005", "624999.995",
    "99999999999999999999999999.99",
])
@pytest.mark.parametrize("implicit", [False, True])
def test_numeric_xml_retains_exact_decimal_scale_and_origin(literal, implicit):
    content = _register(literal, implicit=implicit)
    sheets = read_spreadsheet(validate_upload("terms.xlsx", content))
    assert sheets[0][1][0][0].value == Decimal("108.25")
    amount = sheets[1][1][2][7]
    assert isinstance(amount.value, Decimal)
    assert amount.value.as_tuple() == Decimal(literal).as_tuple()
    row, = parse_register("terms.xlsx", content)
    assert row.record.capital_call_amount == Decimal(literal)
    assert row.evidence["capital_call_amount"].evidence == str(Decimal(literal))
    assert row.evidence["capital_call_amount"].cell == "H3"
    assert row.record.due_date == date(2026, 3, 5)
    assert row.sheet == "LP Register" and row.row_number == 3


def test_retrieval_text_cannot_round_large_half_unit_down_to_zero_fraction():
    content = _register("10000000000000000.50")
    chunk = next(
        c for c in ingest_bytes("terms.xlsx", content).chunks
        if c.sheet == "LP Register" and c.cell_range == "A3:I3"
    )
    assert "10,000,000,000,000,000.50" in chunk.text


@pytest.mark.parametrize("literal", [
    "1E-1000", "1e500", "NaN", "-Infinity", "1_001.50", "12345678901234567890123456789",
])
def test_invalid_or_unsupported_numeric_literals_fail_closed(literal):
    content = _register(literal)
    with pytest.raises(IngestionError):
        ingest_bytes("terms.xlsx", content)
    with pytest.raises(WorkflowError):
        parse_register("terms.xlsx", content)


def test_cached_formula_number_never_becomes_evidence():
    content = _register("10000000000000000.50", formula=True)
    amount = read_spreadsheet(validate_upload("terms.xlsx", content))[1][1][2][7]
    assert amount.data_type == "f" and amount.value == "=1+1"
    assert all("10000000000000000" not in c.text for c in ingest_bytes("terms.xlsx", content).chunks)
    with pytest.raises(WorkflowError):
        parse_register("terms.xlsx", content)


@pytest.mark.parametrize("serial", ["60", "46000.999999999999999", "46001.000000000000001"])
def test_invalid_or_rounded_calendar_days_cannot_pass_as_exact_dates(serial):
    content = _register("200.50", date_literal=serial)
    with pytest.raises(WorkflowError):
        parse_register("terms.xlsx", content)


@pytest.mark.parametrize("fraction", ["000001", "0000001"])
def test_iso_calendar_dates_survive_but_lossy_timestamp_does_not(fraction):
    row, = parse_register("terms.xlsx", _register("200.50", iso_dates=True))
    assert row.record.due_date == date(2026, 3, 5)
    content = _register("200.50", iso_dates=True, date_literal=f"2026-03-05T00:00:00.{fraction}")
    with pytest.raises(WorkflowError):
        parse_register("terms.xlsx", content)


def test_report_shows_stored_decimal_when_excel_display_hides_trailing_digits(tmp_path):
    literal = "245678.1200000001"
    content = _register(literal)
    row, = parse_register("terms.xlsx", content)
    assert row.record.capital_call_amount == Decimal(literal)
    path = tmp_path / "terms.xlsx"
    path.write_bytes(content)
    assert read_xlsx_sheets(path)[1][1][2][1][7] == literal
    document = ingest_bytes("terms.xlsx", content)
    chunk = next(c for c in document.chunks if c.sheet == "LP Register" and c.cell_range == "A3:I3")
    assert "245,678.12" in chunk.text
    assert "H3 = 245678.1200000001" in chunk.text
    assert any("stored decimal" in warning for warning in document.warnings)
