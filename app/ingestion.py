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
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple, Union

from app.models import ChunkKind, SourceChunk


MAX_TEXT_CHARS = 1200
SHEET_ROWS_PER_CHUNK = 15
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


def document_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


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
    if not match:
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
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def read_pdf_pages(path: Path) -> List[str]:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    return [
        normalize_page_text(page.extract_text(extraction_mode="layout") or "")
        for page in reader.pages
    ]


def read_txt_pages(path: Path) -> List[str]:
    return [normalize_page_text(page) for page in path.read_text(encoding="utf-8").split("\f")]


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
        while group:
            if len(_cells(group[0].text)) == 1 and _chrome_key(group[0].text) in chrome:
                blocks.append(_Block([group[0]], "text"))
            elif is_heading(group[0].text):
                blocks.append(_Block([group[0]], "heading"))
            else:
                break
            group = group[1:]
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

    def emit(
        page_number: int,
        page_text: str,
        start: int,
        end: int,
        kind: ChunkKind,
        chunk_section: Optional[str],
    ) -> None:
        chunks.append(
            SourceChunk(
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
    if negative_section and "-" in body:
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


def read_xlsx_sheets(path: Path) -> List[Tuple[str, Grid]]:
    from openpyxl import load_workbook

    workbook = load_workbook(str(path), data_only=True)
    sheets: List[Tuple[str, Grid]] = []
    try:
        for worksheet in workbook.worksheets:
            grid: Grid = []
            for row in worksheet.iter_rows():
                texts = [_format_cell(cell.value, cell.number_format) for cell in row]
                grid.append((row[0].row, texts))
            sheets.append((worksheet.title, grid))
    finally:
        workbook.close()
    return sheets


def read_csv_sheet(path: Path) -> List[Tuple[str, Grid]]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        grid = [
            (number, [" ".join(cell.split()) for cell in row])
            for number, row in enumerate(csv.reader(handle), start=1)
        ]
    return [(path.stem, grid)]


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


def _chunk_sheets(
    sheets: Sequence[Tuple[str, Grid]], document_id: str, source: str, source_type: str
) -> Tuple[List[SourceChunk], List[str]]:
    chunks: List[SourceChunk] = []
    warnings: List[str] = []

    for sheet_name, grid in sheets:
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

            for offset in range(0, len(rows), SHEET_ROWS_PER_CHUNK):
                group = rows[offset : offset + SHEET_ROWS_PER_CHUNK]
                cell_range = f"{letters[0]}{group[0][0]}:{letters[-1]}{group[-1][0]}"
                heading = f"Sheet {sheet_name}" + (f" — {title}" if title else "")
                body = [heading, column_line] + [
                    " | ".join([str(number)] + span(cells)) for number, cells in group
                ]
                chunks.append(
                    SourceChunk(
                        chunk_id=_chunk_id(document_id, len(chunks)),
                        document_id=document_id,
                        source=source,
                        source_type=source_type,
                        kind=ChunkKind.SHEET_BLOCK,
                        text="\n".join(body),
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


def ingest_document(path: Union[str, Path], *, source_name: Optional[str] = None) -> IngestedDocument:
    """Read one document and cut it into citable chunks."""
    path = Path(path)
    suffix = path.suffix.casefold()
    if suffix not in SUPPORTED_SUFFIXES:
        raise IngestionError(f"Unsupported document type: {suffix or 'none'}")
    source = source_name or path.name
    source_type = suffix.lstrip(".")
    try:
        document_id = document_digest(path)
    except OSError as exc:
        raise IngestionError(f"Could not read {source}: {type(exc).__name__}") from exc
    warnings: List[str] = []

    try:
        if suffix in (".pdf", ".txt"):
            pages = read_pdf_pages(path) if suffix == ".pdf" else read_txt_pages(path)
            chunks = _chunk_pages(pages, document_id, source, source_type)
            if not chunks:
                warnings.append("The document contained no extractable text")
        else:
            sheets = read_xlsx_sheets(path) if suffix == ".xlsx" else read_csv_sheet(path)
            chunks, warnings = _chunk_sheets(sheets, document_id, source, source_type)
    except IngestionError:
        raise
    except Exception as exc:  # parser failures become one explicit, typed error
        raise IngestionError(f"Could not read {source}: {type(exc).__name__}") from exc

    return IngestedDocument(document_id, source, source_type, chunks, warnings)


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
