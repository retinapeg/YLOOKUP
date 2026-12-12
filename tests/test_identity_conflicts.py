"""A series in a capital-call heading can block, but never fill, a fund name."""

from io import BytesIO
from pathlib import Path

import pytest
from reportlab.pdfgen.canvas import Canvas

from app.extraction import (
    OpenAICompatibleExtractor,
    extract_document,
    extract_indexed_document,
    extract_text,
)
from app.ingestion import ingest_bytes
from app.models import ExtractionMethod, ReconciliationStatus
from app.reconciliation import reconcile_document
from app.retrieval import HybridIndex, RetrievedChunk
from app.sample_data import load_fund_record


def test_ambiguous_notice_reaches_review_with_the_label_intact():
    path = Path(__file__).parents[1] / "data/evals/notices/cc-014_ambiguous_fund_name.txt"
    record = load_fund_record()
    source = ingest_bytes(path.name, path.read_bytes())
    index = HybridIndex.build_sparse([source])
    for document in (
        extract_document(path, case_id=record.case_id),
        extract_indexed_document(index, case_id=record.case_id, mode="bm25"),
    ):
        field = document.fields["fund_name"]
        assert field.value is None and field.confidence == 0
        assert field.evidence == "Fund Name: Northstar Growth Fund"
        assert field.source == path.name and field.page == 1
        assert "fund series" in field.abstention_reason
        assert any(field.abstention_reason in warning for warning in document.warnings)
        report = reconcile_document(record, document)
        fund = next(item for item in report.results if item.field == "fund_name")
        assert fund.status is ReconciliationStatus.REVIEW
        assert fund.provenance == field
        if document.retrieval is not None:
            assert field.document_id == source.document_id
            assert field.chunk_id in document.retrieval["fund_name"]
            assert path.read_text()[field.char_start:field.char_end] == field.evidence


@pytest.mark.parametrize(("heading", "label"), [
    ("MEADOW   PARTNERS VII", "Meadow Partners"),
    ("Meadow Partners III", "Meadow Partners II"),
    ("Oriole Growth Fund 12", "Oriole Growth Fund 11"),
    ("Oriole Growth Fund 1", "Oriole Growth Fund"),
])
def test_series_disagreement_cannot_be_resolved_by_a_model(heading, label):
    citation = f"Fund Name:   {label}"
    content = f"{heading}\nAMENDED CAPITAL CALL NOTICE - CALL 02\n{citation}".encode()
    calls = []

    def provider(prompt):
        calls.append(prompt)
        return {"fields": {"fund_name": {
            "page": 1, "value": label, "confidence": 1, "evidence": citation,
        }}}

    model = OpenAICompatibleExtractor(transport=provider)
    index = HybridIndex.build_sparse([ingest_bytes("notice.txt", content)])
    for document in (
        extract_document("notice.txt", content=content, extractor=model),
        extract_indexed_document(index, case_id="test", mode="bm25", extractor=model),
    ):
        field = document.fields["fund_name"]
        assert field.value is None and field.evidence == citation
        assert field.method is ExtractionMethod.DETERMINISTIC
        assert "fund series" in field.abstention_reason
    assert calls and not any(call.startswith("Extract only fund_name.") for call in calls)


@pytest.mark.parametrize(("heading", "label"), [
    ("MEADOW PARTNERS III", "Meadow   Partners III"),
    ("MEADOW PARTNERS", "Meadow Partners II"),
    ("Co-Investment Holdings III", "Meadow Partners II"),
    ("Meadow Partners 2024", "Meadow Partners"),
    ("Meadow Partners LP", "Meadow Partners"),
    ("Meadow Partners III\nOther heading", "Meadow Partners"),
    ("Meadow Partners III\f", "Meadow Partners"),
])
def test_only_immediately_adjacent_same_stem_qualified_headings_can_veto(heading, label):
    document = extract_text(f"{heading}\nCapital Call Notice\nFund: {label}")
    field = document.fields["fund_name"]
    assert field.value == label and field.abstention_reason is None
    assert field.evidence == f"Fund: {label}"


def test_no_inference_or_cross_notice_contamination_from_qualifiers():
    title = "Meadow Partners IV\nCAPITAL CALL NOTICE"
    assert extract_text(title).value_for("fund_name") is None
    archived = f"Archived example\n{title}\fCapital Call Notice\nFund: Meadow Partners"
    assert extract_text(archived).value_for("fund_name") == "Meadow Partners"
    distribution = "Meadow Partners IV\nDISTRIBUTION NOTICE\nFund: Meadow Partners"
    assert extract_text(distribution).value_for("fund_name") == "Meadow Partners"


def test_heading_outside_top_k_vetoes_but_keeps_selected_label_provenance():
    label = "Fund Name: Meadow Partners"
    content = f"Meadow Partners II\nCapital Call Notice\f{label}".encode()
    index = HybridIndex.build_sparse([ingest_bytes("notice.txt", content)])
    document = extract_indexed_document(index, case_id="test", mode="bm25", top_k=1)
    field = document.fields["fund_name"]
    assert document.retrieval["fund_name"] == [index.chunks[1].chunk_id]
    assert field.value is None and "pages 1 and 2" in field.abstention_reason
    assert field.page == 2 and field.evidence == label
    assert field.chunk_id == index.chunks[1].chunk_id
    assert (field.char_start, field.char_end) == (0, len(label))


def test_pdf_series_mismatch_uses_the_original_label_for_both_paths():
    output = BytesIO()
    canvas = Canvas(output)
    for counter, line in enumerate((
        "Sunrise Credit IV", "CAPITAL CALL NOTICE", "Fund Name: Sunrise Credit III",
    )):
        canvas.drawString(50, 740 - 16 * counter, line)
    canvas.save()
    content = output.getvalue()
    index = HybridIndex.build_sparse([ingest_bytes("notice.pdf", content)])
    for document in (
        extract_document("notice.pdf", content=content),
        extract_indexed_document(index, case_id="test", mode="full"),
        extract_indexed_document(index, case_id="test", mode="bm25"),
    ):
        field = document.fields["fund_name"]
        assert field.value is None and "fund series" in field.abstention_reason
        assert field.evidence == "Fund Name: Sunrise Credit III"
        assert field.source_type == "application/pdf" and field.page == 1


def test_repeated_page_header_keeps_its_position_across_a_chunk_boundary():
    content = (
        b"Meadow Partners II\nCAPITAL CALL NOTICE\nFund Name: Meadow Partners"
        b"\fMeadow Partners II\nNotice ID: 7\fMeadow Partners II\nCall Date: 2027-03-29"
    )
    index = HybridIndex.build_sparse([ingest_bytes("notice.txt", content)])
    assert index.chunks[0].text == "Meadow Partners II"
    assert index.chunks[1].text.startswith("CAPITAL CALL NOTICE")
    for mode in ("bm25", "full"):
        field = extract_indexed_document(index, case_id="test", mode=mode).fields["fund_name"]
        assert field.value is None and "fund series" in field.abstention_reason
        assert field.chunk_id == index.chunks[1].chunk_id
        assert field.evidence == "Fund Name: Meadow Partners"


def test_ranked_hits_cannot_manufacture_heading_adjacency(monkeypatch):
    content = (
        b"Meadow Partners II\nBackground\nSeparate schedule of unrelated names.\n\n"
        b"CAPITAL CALL NOTICE\nFund Name: Meadow Partners"
        b"\fMeadow Partners II\nDates\fMeadow Partners II\nTerms"
    )
    index = HybridIndex.build_sparse([ingest_bytes("notice.txt", content)])
    assert "unrelated names" in index.chunks[1].text
    hits = [
        RetrievedChunk(index.chunks[0], 1, 1.0, 1, None),
        RetrievedChunk(index.chunks[2], 2, 0.9, 2, None),
    ]
    monkeypatch.setattr(index, "search", lambda *args, **kwargs: hits)
    field = extract_indexed_document(index, case_id="test", mode="bm25").fields["fund_name"]
    assert field.value == "Meadow Partners"
    assert field.abstention_reason is None
