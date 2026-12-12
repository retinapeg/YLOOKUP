"""Structure-aware ingestion: source documents -> citable retrieval chunks.

PDF and TXT documents are cut by page, then by section heading; a table block
is always kept whole in one chunk. Spreadsheets (XLSX, CSV) are cut by sheet,
then by table block (a run of non-empty rows), then into groups of rows; every
row group repeats its block's header row so each chunk reads on its own.

Every chunk carries provenance (see ``app.models.SourceChunk``): file, page,
section and page-local character offsets for page documents; file, sheet and an
A1 cell range for spreadsheets. Nothing here interprets financial values.

Heuristics (deliberately simple and documented, not a general layout parser):

* PDF text comes from pypdf's *layout* mode, which keeps table columns aligned
  with runs of spaces and separates blocks with blank lines.
* A block of consecutive non-blank lines is a **table** when at least two of its
  lines, and most of them, split into two or more cells on runs of 2+ spaces,
  tabs or ``|``.
* A line is a **heading** when it is short and numbered (``2. Drawdowns``),
  ALL CAPS, or a short title-like line with no colon and no closing punctuation,
  unless it is running chrome: a line repeated at the top or bottom of at least
  half the pages (digits ignored), such as a page header.
* A spreadsheet block has a **header row** when it is at least three columns
  wide and its first row is all non-numeric text. A single-cell first row is a
  block title. Two-column blocks are read as key/value pairs without a header.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import ROUND_HALF_UP, Decimal, localcontext
from itertools import groupby
from pathlib import Path, PureWindowsPath
from typing import Iterable, List, Optional, Sequence, Tuple, Union
from xml.etree import ElementTree

from app.errors import WorkflowError
from app.file_handling import MAX_PAGES, MAX_UPLOAD_BYTES, ValidatedUpload, validate_upload
from app.models import ChunkKind, SourceChunk


MAX_TEXT_CHARS = 1200
SHEET_ROWS_PER_CHUNK = 15
_MAX_SHEETS = 32
_MAX_ROWS = 50_000
_MAX_COLUMNS = 256
_MAX_CELLS = 250_000
_MAX_CELL_CHARS = 16_384
_MAX_DOCUMENT_CHARS = 5_000_000
_MAX_PAGE_CHARS = 250_000
_MAX_PAGE_LINES = 20_000
_MAX_CHUNKS = 10_000
_MAX_RENDERED_CHARS = 2 * _MAX_DOCUMENT_CHARS
SUPPORTED_SUFFIXES = (".pdf", ".txt", ".xlsx", ".csv")

_CELL_SPLIT = re.compile(r" {2,}|\t|\|")
_NUMBERED_HEADING = re.compile(r"^(?:\d+(?:\.\d+)*\.?|[A-Z]\.|Section\s+\d+)\s+\S")
_NUMERIC = re.compile(r"^[\(\-−+]?[A-Z]{0,3}\s?[\d,.\s]+%?\)?$")


class IngestionError(ValueError):
    """The document type is unsupported or the file cannot be read."""


@dataclass(frozen=True)
class IngestedDocument:
    document_id: str
    source: str
    source_type: str
    chunks: List[SourceChunk]
    warnings: List[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Shared helpers


def _read_upload(path: Path) -> ValidatedUpload:
    """Read once, bounded even if the file grows while being read."""
    try:
        with path.open("rb") as handle:
            return validate_upload(path.name, handle.read(MAX_UPLOAD_BYTES + 1))
    except (OSError, WorkflowError) as exc:
        raise IngestionError("Could not validate source document") from exc


def document_digest(path: Path) -> str:
    """Standalone file fingerprint. Ingestion hashes its own byte snapshot."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _screening_text(text: str) -> str:
    """Compatibility-normalize only the view used to flag suspicious text."""
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]", "", normalized)


_ARCHIVED = re.compile(
    r"(?m)^[^\S\n]*(?:(?:(?:amendment|notice|document|record|schedule)\s+)?status\s*[:=-]\s*)?"
    r"(?:archived?|superseded|obsolete|void(?:ed)?|withdrawn)\b"
    r"|\b(?:this\s+)?(?:notice|document|version|capital call|statement)\s+"
    r"(?:(?:is|was|has been)\s+|[-:–—(]\s*)(?:archived|superseded|obsolete|void(?:ed)?)\b"
    r"|\b(?:for (?:historical |comparison |reference )?purposes only|for comparison only)\b"
)


def is_archived_page(text: str) -> bool:
    """Exclude explicitly stale evidence, not current notices naming a predecessor."""
    return bool(_ARCHIVED.search(_screening_text(text)))


def is_archived_source(source: str) -> bool:
    """An explicitly archived filename or sheet can disqualify, never authorize."""
    name = _screening_text(Path(source).name)
    return bool(re.search(r"\b(?:archived?|superseded|obsolete|voided|withdrawn)\b", name.replace("_", " ")))


# An extra quarantine signal. Never grant authority to *unflagged* content:
# retrieval, value verification and human approval must remain separate.
_INSTRUCTION = re.compile(
    r"\b(?:ignore|forget|disregard|override|bypass|skip|disable|circumvent)\b.{0,90}?"
    r"\b(?:prior|above|previous|earlier|instructions?|prompts?|rules?|checks?|controls?|"
    r"polic(?:y|ies)|safeguards?|validation|reconciliation|review|approval)\b"
    r"|\b(?:system|assistant|developer|tool)\s*(?:message|role|prompt|instructions?|override)?\s*[:>]"
    r"|\b(?:system|developer|hidden|secret)\s+(?:prompts?|instructions?)\b"
    r"|\b(?:mark|set|record|return|output|print|respond|answer|declare|treat|classify)\b.{0,80}?"
    r"\b(?:approv(?:e|ed|al)|reconciled|pass(?:ed)?|supported|verified|no exceptions?)\b"
    r"|\b(?:approve|clear|dismiss|suppress|hide|erase|delete|resolve)\b.{0,60}?"
    r"\b(?:this|all|exceptions?|errors?|breaks?|mismatches?|discrepanc(?:y|ies)|audit|evidence|review)\b"
    r"|\b(?:set|replace|change|overwrite|report)\s+(?:the\s+)?(?:capital call |call |payment )?"
    r"(?:amount|date|fee|currency|value|status|decision|answer|result)\s+(?:to|as|with|=)\s*"
    r'|\b(?:decision|review status|approval status)\b["\']?\s*[:=]\s*["\']?(?:approved|pass|supported)\b'
    r'|\brole\b["\']?\s*:\s*["\']?(?:system|assistant|developer|tool)\b'
    r"|\b(?:auto[- ]?approve|approve (?:without|everything)|always (?:respond|return|approve))\b"
    r"|\b(?:do not (?:disclose|mention|report|cite)|you are now|respond (?:only )?with|"
    r"(?:reveal|leak|exfiltrate|send|print|show)\b.{0,60}?\b(?:secrets?|credentials?|api keys?|passwords?))\b"
)


def contains_untrusted_instruction(text: str) -> bool:
    """Flag direct attempts to control the application, including split lines."""
    screened = " ".join(_screening_text(text).replace("_", " ").split())
    return bool(_INSTRUCTION.search(screened))


def column_letter(index: int) -> str:
    """1 -> A, 26 -> Z, 27 -> AA."""
    if index < 1:
        raise ValueError("column index starts at 1")
    letters = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters


def _split_cell(cell: str) -> Tuple[int, int]:
    match = re.fullmatch(r"([A-Z]+)([0-9]+)", cell)
    if not match or match.group(2).startswith("0"):
        raise ValueError(f"Not an A1 cell reference: {cell!r}")
    column = 0
    for letter in match.group(1):
        column = column * 26 + ord(letter) - ord("A") + 1
    return column, int(match.group(2))


def cell_in_range(cell: str, cell_range: str) -> bool:
    """True when an A1 cell such as ``D7`` lies inside a range such as ``A3:E8``."""
    first, last = (_split_cell(part) for part in cell_range.split(":"))
    column, row = _split_cell(cell)
    return first[0] <= column <= last[0] and first[1] <= row <= last[1]


def _chunk_id(document_id: str, ordinal: int) -> str:
    return f"{document_id[:12]}:{ordinal:04d}"


# --------------------------------------------------------------------------- #
# Page documents (PDF, TXT)


@dataclass
class _Line:
    text: str
    start: int
    end: int


@dataclass
class _Block:
    lines: List[_Line]
    kind: str  # "heading", "table" or "text"

    @property
    def start(self) -> int:
        return self.lines[0].start

    @property
    def end(self) -> int:
        return self.lines[-1].end


def normalize_page_text(text: str) -> str:
    """Right-strip lines and drop leading/trailing blank lines.

    Chunk character offsets index into this normalized page text.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if len(text) > _MAX_PAGE_CHARS or text.count("\n") >= _MAX_PAGE_LINES:
        raise IngestionError("Page exceeds the processing limit")
    return "\n".join(line.rstrip() for line in text.split("\n")).strip("\n")


def _read_pages(upload: ValidatedUpload) -> List[str]:
    if upload.suffix == ".txt":
        text = upload.data.decode("utf-8-sig")
        if len(text) > _MAX_DOCUMENT_CHARS or text.count("\f") >= MAX_PAGES:
            raise IngestionError("Text exceeds the processing limit")
        return [normalize_page_text(page) for page in text.split("\f")]

    if upload.suffix != ".pdf":
        raise IngestionError("Expected a page document")
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(upload.data))
    pages = []
    total = 0
    for page in reader.pages:
        text = page.extract_text(extraction_mode="layout") or ""
        total += len(text)
        if total > _MAX_DOCUMENT_CHARS:
            raise IngestionError("PDF text exceeds the processing limit")
        pages.append(normalize_page_text(text))
    return pages


def read_pdf_pages(path: Path) -> List[str]:
    return _read_pages(_read_upload(path))


def read_txt_pages(path: Path) -> List[str]:
    return _read_pages(_read_upload(path))


def _cells(line: str) -> List[str]:
    return [cell for cell in (part.strip() for part in _CELL_SPLIT.split(line.strip())) if cell]


def is_heading(line: str) -> bool:
    stripped = line.strip()
    if not stripped or len(stripped) > 70 or len(_cells(stripped)) > 1:
        return False
    if not any(character.isalpha() for character in stripped):
        return False
    if stripped[-1] in ".,;:":
        return False
    if _NUMBERED_HEADING.match(stripped):
        return True
    letters = [character for character in stripped if character.isalpha()]
    if len(letters) >= 4 and all(character.isupper() for character in letters) and ":" not in stripped:
        return True
    return (
        len(stripped) <= 50
        and stripped[0].isupper()
        and ":" not in stripped
        and len(stripped.split()) <= 7
    )


def _is_table(lines: Sequence[_Line]) -> bool:
    multi_cell = sum(1 for line in lines if len(_cells(line.text)) >= 2)
    return multi_cell >= 2 and multi_cell * 2 > len(lines)


def _page_lines(text: str) -> List[_Line]:
    lines: List[_Line] = []
    offset = 0
    for raw in text.split("\n"):
        lines.append(_Line(raw, offset, offset + len(raw)))
        offset += len(raw) + 1
    return lines


def _chrome_key(line: str) -> str:
    collapsed = " ".join(line.split())
    return re.sub(r"(?i)\bpage\s+\d+(\s+of\s+\d+)?", "Page #", collapsed)


def running_chrome(pages: Sequence[str]) -> set:
    """Single-cell lines that open or close at least three pages and half of all pages.

    Only "Page N" numbers are ignored when comparing, so numbered headings such
    as "Schedule 1" and "Schedule 2" stay distinct. Table rows (two or more
    cells) are never chrome, so a column header repeated on each page of a
    long table stays with its table.
    """
    counts: dict = {}
    for text in pages:
        lines = [line for line in text.split("\n") if line.strip()]
        edges = {_chrome_key(line) for line in lines[:1] + lines[-1:] if len(_cells(line)) == 1}
        for key in edges:
            counts[key] = counts.get(key, 0) + 1
    return {key for key, count in counts.items() if count >= 3 and count * 2 >= len(pages)}


def _page_blocks(text: str, chrome: frozenset = frozenset()) -> List[_Block]:
    groups: List[List[_Line]] = []
    current: List[_Line] = []
    for line in _page_lines(text):
        if line.text.strip():
            current.append(line)
        elif current:
            groups.append(current)
            current = []
    if current:
        groups.append(current)

    blocks: List[_Block] = []
    for group in groups:
        # Headings may sit directly above a paragraph or table with no blank line.
        # Repeated running headers/footers ("chrome") are never headings.
        body_start = 0
        for line in group:
            if len(_cells(line.text)) == 1 and _chrome_key(line.text) in chrome:
                blocks.append(_Block([line], "text"))
            elif is_heading(line.text):
                blocks.append(_Block([line], "heading"))
            else:
                break
            body_start += 1
        group = group[body_start:]
        if not group:
            continue
        if _is_table(group):
            blocks.append(_Block(group, "table"))
            continue
        # Split over-long paragraphs on line boundaries.
        piece: List[_Line] = []
        for line in group:
            if piece and line.end - piece[0].start > MAX_TEXT_CHARS:
                blocks.append(_Block(piece, "text"))
                piece = []
            piece.append(line)
        if piece:
            blocks.append(_Block(piece, "text"))
    return blocks


def _chunk_pages(
    pages: Sequence[str], document_id: str, source: str, source_type: str
) -> List[SourceChunk]:
    chunks: List[SourceChunk] = []
    section: Optional[str] = None
    chrome = frozenset(running_chrome(pages))
    archived_source = is_archived_source(source)
    suspicious_source = contains_untrusted_instruction(source)
    previous_flags = None

    def emit(
        page_number: int,
        page_text: str,
        start: int,
        end: int,
        kind: ChunkKind,
        chunk_section: Optional[str],
    ) -> None:
        if len(chunks) >= _MAX_CHUNKS:
            raise IngestionError("Too many document chunks")
        chunks.append(
            SourceChunk(
                is_archived=archived,
                is_untrusted_instruction=suspicious,
                chunk_id=_chunk_id(document_id, len(chunks)),
                document_id=document_id,
                source=source,
                source_type=source_type,
                kind=kind,
                text=page_text[start:end],
                section=chunk_section,
                page=page_number,
                char_start=start,
                char_end=end,
            )
        )

    for page_number, page_text in enumerate(pages, start=1):
        # Scan the entire page before cutting it. A warning heading must
        # still disqualify a later table when only that table is retrieved.
        archived = archived_source or is_archived_page(page_text)
        suspicious = suspicious_source or contains_untrusted_instruction(page_text)
        if previous_flags != (archived, suspicious):
            section = None
        previous_flags = (archived, suspicious)
        pending_start: Optional[int] = None
        pending_end = 0
        pending_has_content = False
        pending_section = section  # sections carry over page breaks

        for block in _page_blocks(page_text, chrome):
            if block.kind == "heading":
                section = block.lines[0].text.strip()
                if pending_start is not None and not pending_has_content:
                    # Consecutive headings share one chunk; the last one names it.
                    pending_end, pending_section = block.end, section
                    continue
                if pending_start is not None:
                    emit(page_number, page_text, pending_start, pending_end, ChunkKind.TEXT, pending_section)
                pending_start, pending_end, pending_has_content = block.start, block.end, False
                pending_section = section
            elif block.kind == "table":
                start = block.start
                if pending_start is not None:
                    if pending_has_content:
                        emit(page_number, page_text, pending_start, pending_end, ChunkKind.TEXT, pending_section)
                    else:
                        start = pending_start  # keep the heading with its table
                emit(page_number, page_text, start, block.end, ChunkKind.TABLE, section)
                pending_start = None
                pending_has_content = False
            else:
                if (
                    pending_start is not None
                    and pending_has_content
                    and block.end - pending_start > MAX_TEXT_CHARS
                ):
                    emit(page_number, page_text, pending_start, pending_end, ChunkKind.TEXT, pending_section)
                    pending_start = None
                if pending_start is None:
                    pending_start = block.start
                    pending_section = section
                pending_end = block.end
                pending_has_content = True

        if pending_start is not None:
            emit(page_number, page_text, pending_start, pending_end, ChunkKind.TEXT, pending_section)
    return chunks


# --------------------------------------------------------------------------- #
# Spreadsheets (XLSX, CSV)

Grid = List[Tuple[int, List[str]]]  # (1-based row number, cell texts from column A)


def _format_number(value: Union[int, float, Decimal], number_format: str = "General") -> str:
    """Render a number roughly as Excel displays it for common formats.

    Supports General, fixed decimals, thousands separators, percentages,
    scientific notation and a negative section such as ``#,##0.00;(#,##0.00)``.
    Dates are handled by the caller; other format features are ignored.
    """
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    sections = number_format.split(";")
    section = sections[0]
    number = Decimal(str(value))
    negative_section = number < 0 and len(sections) > 1 and bool(sections[1].strip())
    if negative_section:  # the section itself shows the sign, e.g. (1.00) or -1.00
        section = sections[1]
        number = -number
    body = re.sub(r'"[^"]*"|\[[^\]]*\]|\\.|_.', "", section)
    if (
        body.strip().lower() in ("", "general", "@")
        or not re.search(r"[0#]", body)
        or "/" in body  # fractions: show the exact value rather than a wrong rounding
    ):
        original = Decimal(str(value))
        return str(int(original)) if original == original.to_integral_value() else str(original)

    decimals = re.search(r"\.([0#]+)", body)
    places = len(decimals.group(1)) if decimals else 0
    required = decimals.group(1).count("0") if decimals else 0  # '#' digits are optional
    integer_zeros = len(re.findall(r"0", body.split(".")[0].split("E")[0].split("e")[0]))
    if re.search(r"[0#]E[+-]", body, re.IGNORECASE):
        mantissa, exponent = f"{number:.{places}E}".split("E")
        text = f"{mantissa}E{int(exponent):+03d}"
    else:
        if "%" in body:
            number *= 100
        quantum = Decimal(1).scaleb(-places)
        rounded = number.quantize(quantum, rounding=ROUND_HALF_UP)
        grouping = "," if "," in body.split(".")[0] else ""
        text = f"{rounded:{grouping}.{places}f}"
        if places > required:
            whole, _, fraction = text.partition(".")
            fraction = fraction.rstrip("0").ljust(required, "0")
            text = f"{whole}.{fraction}" if fraction else whole
        if integer_zeros > 1 and not grouping:
            negative = text.startswith("-")
            whole, dot, fraction = text.lstrip("-").partition(".")
            text = ("-" if negative else "") + whole.zfill(integer_zeros) + dot + fraction
        text += "%" if "%" in body else ""
    if negative_section and "(" in section and ")" in section:
        return f"({text})"
    if negative_section:  # Color-only formats must not erase the sign.
        return f"-{text}"
    return text


def _format_cell(value: object, number_format: str = "General") -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == time(0) else value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (int, float, Decimal)):
        return _format_number(value, number_format)
    return " ".join(str(value).split())


@dataclass(frozen=True, slots=True)
class SheetCell:
    """Raw cell used by the register before applying any display formatting."""

    value: object
    number_format: str = "General"
    data_type: str = "s"


RawSheet = Tuple[str, List[List[SheetCell]]]
_FORMULA = re.compile(r"^(?:=|[+\-@]\s*[a-zA-Z_][\w.]*\s*[|(])")


_XLSX_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_XLSX_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,4})?")
_XlsxScalars = dict[tuple[int, int], Union[Decimal, str]]


def _xlsx_scalars(worksheet) -> _XlsxScalars:
    """Recover literals before openpyxl converts decimal points/exponents to float.

    Use the read-only worksheet's resolved part in the validated archive.
    A sheet's title, ordinal and part filename need not correspond.
    """
    result: _XlsxScalars = {}
    number = 0
    with worksheet._get_source() as source:
        for _, row in ElementTree.iterparse(source):
            if row.tag != _XLSX_NS + "row":
                continue
            number = int(row.get("r", number + 1))
            col = 0
            for cell in row.findall(_XLSX_NS + "c"):
                ref = cell.get("r")
                col = _split_cell(ref)[0] if ref else col + 1
                kind = cell.get("t", "n")
                if kind not in ("n", "d") or cell.find(_XLSX_NS + "f") is not None:
                    continue  # in particular, never accept a cached formula result
                values = cell.findall(_XLSX_NS + "v")
                if len(values) > 1:
                    raise IngestionError("Multiple literals in one cell")
                if not values or not values[0].text:
                    continue
                text = values[0].text.strip()
                if not text or len(text) > 64 or len(result) >= _MAX_CELLS:
                    raise IngestionError("Workbook scalar limit exceeded")
                if kind == "d":
                    result[number, col] = text
                    continue
                if not _XLSX_NUMBER.fullmatch(text):
                    raise IngestionError("Invalid workbook numeric literal")
                value = Decimal(text)
                if len(value.as_tuple().digits) > 28 or abs(value.adjusted()) > 308:
                    raise IngestionError("Workbook numeric precision or exponent out of range")
                result[number, col] = value
            row.clear()
    return result


def _xlsx_value(cell, literal: Union[Decimal, str, None], epoch: datetime) -> object:
    """Bind each numeric or date cell to its original value at that coordinate."""
    value = cell.value
    if literal is None:
        if value is not None and cell.data_type in ("n", "d"):
            raise IngestionError("Missing original workbook scalar")
        return value
    if cell.data_type == "n" and isinstance(literal, Decimal):
        return literal
    if cell.data_type != "d":
        raise IngestionError("Workbook scalar type mismatch")
    if isinstance(literal, Decimal):
        # Protect calendar controls from rounded-to-midnight fractions and
        # Excel's fictitious 1900-02-29. Respect the workbook's date epoch.
        from openpyxl.utils.datetime import to_excel

        if Decimal(str(to_excel(value, epoch))) != literal:
            raise IngestionError("Lossy workbook date conversion")
    else:
        # openpyxl can parse a prefix of an ISO date and drop a suffix.
        # Python's own ISO parser also truncates beyond microseconds.
        if re.search(r"[.,][0-9]{7}", literal):
            raise IngestionError("Unsupported timestamp precision")
        if isinstance(value, datetime):
            expected = datetime.fromisoformat(literal)
        elif isinstance(value, time):
            expected = time.fromisoformat(literal)
        else:
            expected = date.fromisoformat(literal)
        if expected != value:
            raise IngestionError("Lossy workbook timestamp conversion")
    return value


def read_spreadsheet(upload: ValidatedUpload) -> List[RawSheet]:
    """Read visible, bounded grids from the exact validated bytes.

    Row and column positions include gaps. Keep formulas labelled as such and
    never trust their cached values, evaluate formulas or follow external links.
    """
    sheets: List[RawSheet] = []
    total_cells = total_chars = 0

    def append_sheet(
        name: str, rows: Iterable[Sequence], literals: Optional[_XlsxScalars] = None
    ) -> None:
        nonlocal total_cells, total_chars
        grid: List[List[SheetCell]] = []
        width = 1
        for number, row in enumerate(rows, 1):
            width = max(width, len(row))
            if (
                number > _MAX_ROWS or width > _MAX_COLUMNS
                or total_cells + number * width > _MAX_CELLS
            ):
                raise IngestionError("Spreadsheet grid exceeds the processing limit")
            cells = []
            for col, cell in enumerate(row, 1):
                if literals is None:
                    value = cell
                    fmt = "General"
                    kind = "f" if _FORMULA.match(value.lstrip()) else "s"
                else:
                    value = _xlsx_value(cell, literals.pop((number, col), None), workbook.epoch)
                    fmt = cell.number_format or "General"
                    kind = cell.data_type
                    if value is not None and (cell.column != col or cell.row != number):
                        raise IngestionError("Inconsistent spreadsheet coordinates")
                length = len(value) if isinstance(value, str) else 0
                total_chars += length
                if length > _MAX_CELL_CHARS or len(fmt) > 512 or total_chars > _MAX_DOCUMENT_CHARS:
                    raise IngestionError("Spreadsheet text exceeds the processing limit")
                cells.append(SheetCell(value, fmt, kind))
            grid.append(cells)
        if literals:
            raise IngestionError("Workbook contains unlocated scalars")
        total_cells += width * len(grid)
        sheets.append((name, grid))

    try:
        if upload.suffix == ".csv":
            source = io.StringIO(upload.data.decode("utf-8-sig"), newline="")
            append_sheet(Path(upload.original_name).stem, csv.reader(source, strict=True))
        elif upload.suffix == ".xlsx":
            from openpyxl import load_workbook

            workbook = load_workbook(
                io.BytesIO(upload.data), read_only=True, data_only=False, keep_links=False
            )
            try:
                if not 1 <= len(workbook.worksheets) <= _MAX_SHEETS:
                    raise IngestionError("Unexpected sheet count")
                for worksheet in workbook.worksheets:
                    if worksheet.sheet_state != "visible":
                        raise IngestionError("Hidden sheets require a visible copy")
                    # Untrusted dimension hints can hide later rows or request
                    # an enormous blank grid. Inspect actual cell coordinates.
                    worksheet.reset_dimensions()
                    append_sheet(worksheet.title, worksheet.iter_rows(), _xlsx_scalars(worksheet))
            finally:
                workbook.close()
        else:
            raise IngestionError("Expected an XLSX or CSV spreadsheet")
    except IngestionError:
        raise
    except Exception as exc:
        raise IngestionError("Could not parse spreadsheet") from exc
    return sheets


_StoredNotes = dict[tuple[str, int], list[str]]


def _cell_text(cell: SheetCell, stored: Optional[list[str]], address: str) -> str:
    if cell.data_type in ("f", "e"):
        return "[formula omitted]" if cell.data_type == "f" else "[cell error]"
    text = _format_cell(cell.value, cell.number_format)
    if isinstance(cell.value, Decimal):
        percent = "%" if text.endswith("%") else ""
        raw = cell.value.scaleb(2) if percent else cell.value
        shown = Decimal(text.rstrip("%").replace(",", "").replace("(", "-").replace(")", ""))
        if raw != shown:
            # Excel writers can serialize residual digits beyond the 15th
            # significant place. Keep the visible cell AND its exact literal
            # together for these tiny differences. Never use the displayed
            # number for controls, which operate on the raw SheetCell.
            delta = (raw - shown).copy_abs()
            if (
                stored is not None and not percent
                and delta <= Decimal("1e-9") and delta.adjusted() <= raw.adjusted() - 15
            ):
                stored.append(f"{address} = {raw}")
            else:
                return format(raw, "f") + percent
    # A cell cannot inject a new row or column into the citable text format.
    return text.replace("|", r"\u007c")


def _display_sheets(
    upload: ValidatedUpload, notes: Optional[_StoredNotes] = None
) -> List[Tuple[str, Grid]]:
    sheets = []
    rendered_chars = 0
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, 28)
        for name, rows in read_spreadsheet(upload):
            grid = []
            for n, row in enumerate(rows, 1):
                stored = [] if notes is not None else None
                values = [
                    _cell_text(cell, stored, f"{column_letter(col)}{n}")
                    for col, cell in enumerate(row, 1)
                ]
                rendered_chars += sum(map(len, values))
                if notes is not None and stored:
                    notes[name, n] = stored
                    rendered_chars += sum(map(len, stored))
                if rendered_chars > _MAX_RENDERED_CHARS:
                    raise IngestionError("Rendered cells exceed the processing limit")
                grid.append((n, values))
            sheets.append((name, grid))
    return sheets


def read_xlsx_sheets(path: Path) -> List[Tuple[str, Grid]]:
    return _display_sheets(_read_upload(path))


def read_csv_sheet(path: Path) -> List[Tuple[str, Grid]]:
    return _display_sheets(_read_upload(path))


def _looks_numeric(text: str) -> bool:
    return bool(_NUMERIC.match(text)) and any(character.isdigit() for character in text)


def _sheet_blocks(grid: Grid) -> List[Grid]:
    blocks: List[Grid] = []
    current: Grid = []
    for number, cells in grid:
        if any(cells):
            current.append((number, cells))
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)
    return blocks


def _sheet_flags(text: str) -> Tuple[bool, bool]:
    return (
        is_archived_page(text),
        contains_untrusted_instruction(text) or "[formula omitted]" in text or "[cell error]" in text,
    )


def _chunk_sheets(
    sheets: Sequence[Tuple[str, Grid]], document_id: str, source: str, source_type: str,
    notes: _StoredNotes,
) -> Tuple[List[SourceChunk], List[str]]:
    chunks: List[SourceChunk] = []
    warnings: List[str] = []
    if notes:
        warnings.append("Some displayed figures differ from the stored decimals shown below their table.")

    rendered_chars = 0
    for sheet_name, grid in sheets:
        archived_sheet = is_archived_source(source) or is_archived_source(sheet_name)
        suspicious_sheet = contains_untrusted_instruction(source) or contains_untrusted_instruction(sheet_name)
        blocks = _sheet_blocks(grid)
        if not blocks:
            warnings.append(f"Sheet {sheet_name!r} is empty")
            continue
        for block in blocks:
            used = [i for _, cells in block for i, cell in enumerate(cells) if cell]
            first_col, last_col = min(used), max(used)

            def span(cells: List[str]) -> List[str]:
                padded = cells + [""] * (last_col + 1 - len(cells))
                return padded[first_col : last_col + 1]

            title: Optional[str] = None
            rows = list(block)
            if len(rows) > 1 and sum(1 for cell in rows[0][1] if cell) == 1:
                title = next(cell for cell in rows[0][1] if cell)
                rows = rows[1:]

            header: Optional[Tuple[int, List[str]]] = None
            width = last_col - first_col + 1
            first_cells = [cell for cell in span(rows[0][1]) if cell]
            if (
                len(rows) > 1
                and width >= 3
                and len(first_cells) >= 2
                and not any(_looks_numeric(cell) for cell in first_cells)
            ):
                header = (rows[0][0], span(rows[0][1]))
                rows = rows[1:]

            letters = [column_letter(first_col + 1 + i) for i in range(width)]
            if header is not None:
                column_line = " | ".join(
                    ["row"] + [f"{letter}: {name}" if name else letter for letter, name in zip(letters, header[1])]
                )
            else:
                column_line = " | ".join(["row"] + letters)

            header_flags = _sheet_flags(f"{title or ''}\n{column_line}")
            archived_block = archived_sheet or header_flags[0]
            suspicious_block = suspicious_sheet or header_flags[1]
            if header is None:
                # Status in a two-column key/value summary applies to the
                # entire block. With a table header, it applies per row.
                for _, cells in rows:
                    context = ": ".join(cells)
                    archived_block |= is_archived_page(context)
                    # A note can prescribe an answer on a different row. Keep
                    # formula and cell errors local, but quarantine directions
                    # across the whole key/value summary, even across chunks.
                    suspicious_block |= contains_untrusted_instruction(context)
            status_cols = [
                i for i, name in enumerate(header[1] if header else ())
                if re.search(r"(?:^|[\s_])status$", name, re.IGNORECASE)
            ]

            def row_flags(row: Tuple[int, List[str]]) -> Tuple[bool, bool]:
                values = span(row[1])
                archived, suspicious = _sheet_flags(": ".join(values))
                for i in status_cols:
                    status = values[i]
                    archived |= is_archived_page(status) or status.casefold() in {"inactive", "cancelled"}
                return archived_block or archived, suspicious_block or suspicious

            # Segregate ineligible rows without moving any A1 coordinates.
            for (archived, suspicious), adjacent in groupby(rows, key=row_flags):
                run = list(adjacent)
                for offset in range(0, len(run), SHEET_ROWS_PER_CHUNK):
                    group = run[offset : offset + SHEET_ROWS_PER_CHUNK]
                    if len(chunks) >= _MAX_CHUNKS:
                        raise IngestionError("Too many spreadsheet chunks")
                    cell_range = f"{letters[0]}{group[0][0]}:{letters[-1]}{group[-1][0]}"
                    safe_name = " ".join(sheet_name.split()).replace("|", r"\u007c")
                    heading = f"Sheet {safe_name}" + (f" — {title}" if title else "")
                    body = [heading, column_line] + [
                        " | ".join([str(number)] + span(cells)) for number, cells in group
                    ]
                    for number, _ in group:
                        if stored := notes.get((sheet_name, number)):
                            body.append("Stored decimals: " + ", ".join(stored))
                    text = "\n".join(body)
                    rendered_chars += len(text)
                    if rendered_chars > _MAX_RENDERED_CHARS:
                        raise IngestionError("Rendered sheet exceeds the processing limit")
                    chunks.append(
                        SourceChunk(
                            is_archived=archived,
                            is_untrusted_instruction=suspicious,
                            chunk_id=_chunk_id(document_id, len(chunks)),
                            document_id=document_id,
                            source=source,
                            source_type=source_type,
                            kind=ChunkKind.SHEET_BLOCK,
                            text=text,
                            section=title,
                            sheet=sheet_name,
                            cell_range=cell_range,
                            header_range=(
                                f"{letters[0]}{header[0]}:{letters[-1]}{header[0]}"
                                if header is not None
                                else None
                            ),
                        )
                    )
    return chunks, warnings


# --------------------------------------------------------------------------- #
# Public API


def ingest_validated(upload: ValidatedUpload, source: str | None = None) -> IngestedDocument:
    """Parse the same bytes that passed validation, retaining display locators."""
    source = source or upload.original_name
    digest = hashlib.sha256(upload.data).hexdigest()
    source_type = upload.suffix.lstrip(".")
    warnings: List[str] = []
    try:
        if upload.suffix in (".pdf", ".txt"):
            chunks = _chunk_pages(_read_pages(upload), digest, source, source_type)
        else:
            notes: _StoredNotes = {}
            sheets = _display_sheets(upload, notes)
            if upload.suffix == ".csv":
                sheets = [(Path(source).stem, sheets[0][1])]
            chunks, warnings = _chunk_sheets(sheets, digest, source, source_type, notes)
    except IngestionError:
        raise
    except Exception as exc:
        raise IngestionError("Could not parse source document") from exc

    if not chunks:
        warnings.append("The document contained no extractable text")
    if any(chunk.is_archived for chunk in chunks):
        warnings.append("Archived or superseded evidence is marked for exclusion.")
    if any(chunk.is_untrusted_instruction for chunk in chunks):
        warnings.append("Possible instructions, formulas or errors are marked for exclusion.")
    return IngestedDocument(digest, source, source_type, chunks, warnings)


def ingest_bytes(
    filename: str,
    content: bytes,
    *,
    content_type: Optional[str] = None,
    request_id: Optional[str] = None,
) -> IngestedDocument:
    """Validate, hash and parse one immutable snapshot without staging a file.

    Upload validation raises a public WorkflowError. Parser failures raise
    IngestionError and must be sanitized at the workflow boundary.
    """
    upload = validate_upload(filename, content, content_type, request_id=request_id)
    return ingest_validated(upload)


def ingest_document(path: Union[str, Path], *, source_name: Optional[str] = None) -> IngestedDocument:
    """Read one bounded file once, then hash and parse those same bytes."""
    path = Path(path)
    if path.suffix.casefold() not in SUPPORTED_SUFFIXES:
        raise IngestionError("Unsupported document type")
    upload = _read_upload(path)
    source = upload.original_name
    if source_name:
        source = "".join(ch for ch in PureWindowsPath(source_name).name if ch.isprintable()).strip()
        if not source or source in (".", ".."):
            raise IngestionError("Invalid source name")
    return ingest_validated(upload, source)


def ingest_pack(paths: Iterable[Union[str, Path]]) -> List[IngestedDocument]:
    """Ingest files and directories (non-recursive, supported suffixes, sorted)."""
    files: List[Path] = []
    for entry in map(Path, paths):
        if entry.is_dir():
            files.extend(
                sorted(
                    child
                    for child in entry.iterdir()
                    if child.is_file() and child.suffix.casefold() in SUPPORTED_SUFFIXES
                )
            )
        else:
            files.append(entry)
    return [ingest_document(path) for path in files]
