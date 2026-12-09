from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError
from reportlab.pdfgen.canvas import Canvas

from app.ingestion import (
    MAX_TEXT_CHARS,
    SHEET_ROWS_PER_CHUNK,
    IngestionError,
    _format_number,
    cell_in_range,
    column_letter,
    ingest_document,
    ingest_pack,
    is_heading,
    read_pdf_pages,
    read_txt_pages,
)
from app.models import ChunkKind, SourceChunk


ROOT = Path(__file__).resolve().parents[1]
PACKS = ROOT / "data" / "rag_packs"
MANIFEST = json.loads((PACKS / "manifest.json").read_text(encoding="utf-8"))
DIGEST = "a" * 64


def _cell_text(chunk: SourceChunk, cell: str) -> str:
    """Read one cell back out of a sheet chunk's text by its exact A1 coordinate."""
    column = cell.rstrip("0123456789")
    row = cell[len(column):]
    lines = chunk.text.split("\n")
    letters = [part.split(":")[0] for part in lines[1].split(" | ")[1:]]
    for line in lines[2:]:
        parts = line.split(" | ")
        if parts[0] == row:
            return parts[1 + letters.index(column)]
    raise AssertionError(f"row {row} not in {chunk.cell_range}")


def _render(fact: dict) -> str:
    """How the generator prints a fact's value in both PDF and workbook."""
    if fact["kind"] == "money":
        return f"{Decimal(fact['value']):,.2f}"
    return fact["value"]


# --------------------------------------------------------------------------- #
# Model


def test_chunk_requires_exactly_one_locator():
    with pytest.raises(ValidationError):
        SourceChunk(chunk_id="x", document_id=DIGEST, source="a.pdf", source_type="pdf",
                    kind=ChunkKind.TEXT, text="t")
    with pytest.raises(ValidationError):
        SourceChunk(chunk_id="x", document_id=DIGEST, source="a.pdf", source_type="pdf",
                    kind=ChunkKind.TEXT, text="t", page=1, char_start=0, char_end=1,
                    sheet="S", cell_range="A1:B2")
    with pytest.raises(ValidationError):
        SourceChunk(chunk_id="x", document_id=DIGEST, source="a.xlsx", source_type="xlsx",
                    kind=ChunkKind.SHEET_BLOCK, text="t", sheet="S")


def test_citations_name_page_section_or_sheet_range():
    page = SourceChunk(chunk_id="x", document_id=DIGEST, source="r.pdf", source_type="pdf",
                       kind=ChunkKind.TABLE, text="t", page=3, section="2. Drawdowns",
                       char_start=0, char_end=1)
    sheet = SourceChunk(chunk_id="y", document_id=DIGEST, source="b.xlsx", source_type="xlsx",
                        kind=ChunkKind.SHEET_BLOCK, text="t", sheet="Fees", cell_range="A2:E9")
    assert page.citation() == "r.pdf p.3 §2. Drawdowns"
    assert sheet.citation() == "b.xlsx [Fees!A2:E9]"


def test_cell_helpers():
    assert [column_letter(i) for i in (1, 26, 27, 52)] == ["A", "Z", "AA", "AZ"]
    assert cell_in_range("D7", "A3:E8")
    assert not cell_in_range("F7", "A3:E8")
    assert not cell_in_range("D9", "A3:E8")
    assert cell_in_range("AA10", "Z1:AB20")


# --------------------------------------------------------------------------- #
# Page documents


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("2. Capital activity", True),
        ("CAPITAL CALL NOTICE", True),
        ("Purpose of call", True),
        ("Fund Name: Northstar Growth Fund II", False),
        ("The drawdown will fund approved portfolio investments.", False),
        ("Call      Call date      Amount", False),
        ("", False),
    ],
)
def test_heading_detection(line, expected):
    assert is_heading(line) is expected


def test_txt_sections_tables_and_offsets(tmp_path):
    text = (
        "1. Overview\nThe fund reports in GBP.\n\n"
        "2. Drawdowns\n\nCall   Date         Amount\n01     2025-03-04   100.00\n02     2025-09-04   200.00\n\n"
        "A closing paragraph.\fPage two continues the section."
    )
    path = tmp_path / "doc.txt"
    path.write_text(text, encoding="utf-8")
    document = ingest_document(path)
    kinds = [(chunk.kind, chunk.page, chunk.section) for chunk in document.chunks]
    assert kinds == [
        (ChunkKind.TEXT, 1, "1. Overview"),
        (ChunkKind.TABLE, 1, "2. Drawdowns"),
        (ChunkKind.TEXT, 1, "2. Drawdowns"),
        (ChunkKind.TEXT, 2, "2. Drawdowns"),  # sections carry across page breaks
    ]
    table = document.chunks[1]
    assert table.text.startswith("2. Drawdowns")  # heading stays with its table
    assert "01     2025-03-04   100.00" in table.text and "200.00" in table.text
    pages = read_txt_pages(path)
    for chunk in document.chunks:
        assert pages[chunk.page - 1][chunk.char_start : chunk.char_end] == chunk.text


def test_heading_directly_above_a_table_names_its_section(tmp_path):
    path = tmp_path / "doc.txt"
    path.write_text(
        "1. Overview\nSome text.\n\n2. Drawdowns\nCall   Date         Amount\n"
        "01     2025-01-01   100.00\n02     2025-02-01   200.00\n\nAfter the table.",
        encoding="utf-8",
    )
    chunks = ingest_document(path).chunks
    table = next(chunk for chunk in chunks if chunk.kind is ChunkKind.TABLE)
    assert table.section == "2. Drawdowns" and table.text.startswith("2. Drawdowns")
    assert chunks[-1].section == "2. Drawdowns"


def test_running_page_header_does_not_replace_the_carried_section(tmp_path):
    path = tmp_path / "doc.txt"
    pages = ["ACME REPORT HEADER\n1. Intro\nText here.", "ACME REPORT HEADER\nMore intro text.",
             "ACME REPORT HEADER\n2. Next\nOther text."]
    path.write_text("\f".join(pages), encoding="utf-8")
    sections = [(chunk.page, chunk.section) for chunk in ingest_document(path).chunks]
    assert (2, "1. Intro") in sections
    assert all(section != "ACME REPORT HEADER" for _, section in sections)


def test_repeated_table_header_stays_with_its_table(tmp_path):
    header = "Company   Sector   Cost"
    pages = [f"Holdings\n{header}\nA Ltd   Tech   1.00\nB Ltd   Tech   2.00"] + [
        f"{header}\nC{n} Ltd   Tech   3.00\nD{n} Ltd   Tech   4.00" for n in range(3)
    ]
    path = tmp_path / "doc.txt"
    path.write_text("\f".join(pages), encoding="utf-8")
    chunks = ingest_document(path).chunks
    assert [chunk.kind for chunk in chunks] == [ChunkKind.TABLE] * 4
    assert all(header in chunk.text for chunk in chunks)


@pytest.mark.parametrize(
    "pages",
    [
        ["Schedule 1\nText one.", "Schedule 2\nText two.", "Schedule 3\nText three."],
        ["Summary\nFirst.", "Summary\nSecond."],
    ],
)
def test_numbered_or_two_page_headings_are_not_chrome(tmp_path, pages):
    path = tmp_path / "doc.txt"
    path.write_text("\f".join(pages), encoding="utf-8")
    sections = [chunk.section for chunk in ingest_document(path).chunks]
    assert sections == [page.split("\n")[0] for page in pages]


@pytest.mark.parametrize(
    ("value", "number_format", "expected"),
    [
        (0.05, "0.00%", "5.00%"),
        (1234.56, "#,##0", "1,235"),
        (-5, "#,##0.00;(#,##0.00)", "(5.00)"),
        (5, "#,##0.00;(#,##0.00)", "5.00"),
        (-5, "#,##0.00", "-5.00"),
        (123456.0, "0.00E+00", "1.23E+05"),
        (15000000, "#,##0.00", "15,000,000.00"),
        (1234.5, "General", "1234.5"),
        (2.5, "# ?/?", "2.5"),
        (1234.0, "#,##0.##", "1,234"),
        (1234.5, "#,##0.##", "1,234.5"),
        (12, "00000", "00012"),
        (-5, "#,##0.00_);(#,##0.00)", "(5.00)"),
        (-3.0, "General", "-3"),
    ],
)
def test_numbers_render_with_their_display_format(value, number_format, expected):
    assert _format_number(value, number_format) == expected


def test_long_paragraph_is_split_on_line_boundaries(tmp_path):
    line = "word " * 30
    path = tmp_path / "long.txt"
    path.write_text("Notes\n" + "\n".join([line.strip()] * 40), encoding="utf-8")
    chunks = ingest_document(path).chunks
    assert len(chunks) > 1
    assert all(len(chunk.text) <= MAX_TEXT_CHARS + len(line) for chunk in chunks)
    assert all(chunk.section == "Notes" for chunk in chunks)


@pytest.mark.parametrize("pack", MANIFEST["packs"], ids=lambda pack: pack["pack"])
def test_page_chunks_cover_every_line_exactly_once(pack):
    path = PACKS / pack["pack"] / "quarterly_report.pdf"
    pages = read_pdf_pages(path)
    chunks = ingest_document(path).chunks
    for number, page_text in enumerate(pages, start=1):
        spans = sorted((c.char_start, c.char_end) for c in chunks if c.page == number)
        for (_, end), (start, _) in zip(spans, spans[1:]):
            assert end <= start, "chunks overlap"
        offset = 0
        for line in page_text.split("\n"):
            if line.strip():
                assert any(start <= offset and offset + len(line) <= end for start, end in spans)
            offset += len(line) + 1


@pytest.mark.parametrize("pack", MANIFEST["packs"], ids=lambda pack: pack["pack"])
def test_pdf_tables_are_kept_whole(pack):
    document = ingest_document(PACKS / pack["pack"] / "quarterly_report.pdf")
    tables = [chunk for chunk in document.chunks if chunk.kind is ChunkKind.TABLE]
    assert len(tables) == 5  # drawdowns, distributions, fees, top holdings, capital account
    drawdowns = next(chunk for chunk in tables if "Due date" in chunk.text)
    facts = {fact["id"]: fact for fact in pack["facts"]}
    assert _render(facts["first_call_amount"]) in drawdowns.text
    assert _render(facts["latest_call_amount"]) in drawdowns.text
    assert drawdowns.page == 2


def test_pdf_without_text_is_reported(tmp_path):
    path = tmp_path / "blank.pdf"
    canvas = Canvas(str(path))
    canvas.showPage()
    canvas.save()
    document = ingest_document(path)
    assert document.chunks == []
    assert document.warnings == ["The document contained no extractable text"]


# --------------------------------------------------------------------------- #
# Spreadsheets


def test_csv_header_detection_and_key_value_blocks(tmp_path):
    path = tmp_path / "register.csv"
    rows = ["Name,Amount,Date"] + [f"LP {n},{n}00.00,2026-01-0{n % 9 + 1}" for n in range(1, 21)]
    rows += [",,", "Fund,Example Fund", "Currency,GBP"]
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    chunks = ingest_document(path).chunks
    table = [chunk for chunk in chunks if chunk.header_range == "A1:C1"]
    assert [chunk.cell_range for chunk in table] == [
        f"A2:C{1 + SHEET_ROWS_PER_CHUNK}",
        f"A{2 + SHEET_ROWS_PER_CHUNK}:C21",
    ]
    assert all("row | A: Name | B: Amount | C: Date" in chunk.text for chunk in table)
    key_value = chunks[-1]
    assert key_value.header_range is None and key_value.cell_range == "A23:B24"
    assert "23 | Fund | Example Fund" in key_value.text


@pytest.mark.parametrize("pack", MANIFEST["packs"], ids=lambda pack: pack["pack"])
def test_workbook_blocks_repeat_headers(pack):
    chunks = ingest_document(PACKS / pack["pack"] / "capital_account.xlsx").chunks
    holdings = [chunk for chunk in chunks if chunk.sheet == "Holdings"]
    assert len(holdings) >= 2
    assert len({chunk.header_range for chunk in holdings}) == 1
    assert all("A: Company" in chunk.text and "D: Fair value" in chunk.text for chunk in holdings)
    drawdowns = [chunk for chunk in chunks if chunk.sheet == "Drawdowns"]
    assert [chunk.section for chunk in drawdowns] == ["Drawdown schedule", "Distributions"]


# --------------------------------------------------------------------------- #
# Provenance against the generated manifest


@pytest.mark.parametrize("pack", MANIFEST["packs"], ids=lambda pack: pack["pack"])
def test_every_gold_location_has_a_chunk_that_shows_the_value(pack):
    folder = PACKS / pack["pack"]
    chunks = [chunk for document in ingest_pack([folder]) for chunk in document.chunks]
    for fact in pack["facts"]:
        value = _render(fact)
        for location in fact["locations"]:
            if "page" in location:
                matches = [c for c in chunks if c.source == location["file"]
                           and c.page == location["page"] and value in c.text]
            else:
                matches = [
                    c for c in chunks
                    if c.source == location["file"] and c.sheet == location["sheet"]
                    and cell_in_range(location["cell"], c.cell_range)
                ]
                assert all(_cell_text(c, location["cell"]) == value for c in matches), (fact["id"], location)
            # A page can repeat a value (text and table); a cell lives in exactly one row group.
            assert len(matches) >= 1 if "page" in location else len(matches) == 1, (fact["id"], location)


def test_manifest_hashes_match_checked_in_files():
    for pack in MANIFEST["packs"]:
        for name, digest in pack["files"].items():
            assert hashlib.sha256((PACKS / pack["pack"] / name).read_bytes()).hexdigest() == digest


def test_chunk_ids_are_stable_and_unique():
    first = [c.chunk_id for d in ingest_pack([PACKS / "pack-01"]) for c in d.chunks]
    second = [c.chunk_id for d in ingest_pack([PACKS / "pack-01"]) for c in d.chunks]
    assert first == second and len(set(first)) == len(first)


def test_existing_fixtures_ingest_and_unknown_types_fail(tmp_path):
    documents = ingest_pack([ROOT / "data" / "evals" / "notices", ROOT / "data" / "sample_documents",
                             ROOT / "data" / "demo" / "northstar_growth_fund_ii"])
    assert len(documents) >= 30 and all(document.chunks for document in documents)
    with pytest.raises(IngestionError):
        ingest_document(tmp_path / "notes.docx")
    with pytest.raises(IngestionError):
        ingest_document(tmp_path / "missing.pdf")
