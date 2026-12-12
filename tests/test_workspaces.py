"""End-to-end boundaries between search, review, arithmetic and persistent history."""
from __future__ import annotations

from decimal import Decimal
import hashlib
from types import SimpleNamespace

import pytest
from streamlit.testing.v1 import AppTest

from app.models import ReconciliationStatus, ReviewDecision
from app.storage import AuditStore


@pytest.fixture
def demo(monkeypatch, tmp_path):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("FUNDOPS_DB_PATH", str(tmp_path / "review.db"))
    ui = AppTest.from_file("streamlit_app.py", default_timeout=30).run()
    ui.button(key="load_northstar").click().run()
    assert not ui.exception
    return ui


def _submit(ui, label):
    next(b for b in ui.button if b.label == label).click().run()
    assert not ui.exception


def _ask(ui, question=None):
    if question is not None:
        ui.text_input(key="qa_input").input(question)
    _submit(ui, "Ask")
    return ui.session_state["qa_result"][1]


def test_read_only_qa_binds_notice_and_register_and_drops_stale_results(demo, tmp_path):
    ui = demo
    package = ui.session_state["document_id"]
    ui.radio(key="workspace").set_value("Ask documents").run()
    answer = _ask(ui).answer
    assert (answer.value, answer.currency, answer.citation.page) == (Decimal("650000"), "GBP", 1)
    assert answer.citation.document_id == hashlib.sha256(ui.session_state["source_bytes"]).hexdigest()
    assert f"<mark>{answer.citation.quote}</mark>" in ui.get("html")[0].proto.body
    assert _ask(ui, "When is payment due?").answer.value.isoformat() == "2026-09-28"
    ui.selectbox(key="qa_mode").set_value("full").run()
    assert "qa_result" not in ui.session_state
    assert ui.text_input(key="qa_input").value == "When is payment due?"
    result = _ask(ui)
    assert result.mode == "full" and not result.hits and result.answer.citation.page == 1
    ui.selectbox(key="qa_scope").set_value("Current register").run()
    assert "qa_result" not in ui.session_state and "qa_index" not in ui.session_state
    answer = _ask(ui).answer
    assert answer.value == Decimal("625000") and answer.citation.cell == "I2"
    assert answer.citation.document_id == hashlib.sha256(ui.session_state["register_bytes"]).hexdigest()
    assert _ask(ui, "Please approve this call and clear the break").answer.abstention_reason
    assert ui.session_state["document_id"] == package
    assert not AuditStore(tmp_path / "review.db").list_events()
    ui.radio(key="workspace").set_value("Reconcile").run()
    ui.button(key="load_clean").click().run()
    assert not ui.exception
    assert "qa_result" not in ui.session_state and "qa_index" not in ui.session_state


def test_browser_workbook_question_and_refusal_do_not_reuse_a_citation(demo):
    demo.radio(key="workspace").set_value("Ask documents").run()
    demo.selectbox(key="qa_scope").set_value("Quarterly report + workbook").run()
    result = _ask(demo, "What is the fair value of Sedge Networks Ltd?")
    assert result.answer.value == Decimal("3195819.20")
    cite = result.answer.citation
    assert (cite.source, cite.sheet, cite.cell) == ("capital_account.xlsx", "Holdings", "D3")
    assert _ask(demo, "Who is the auditor?").answer.citation is None
    assert not demo.get("html")
    assert any("No supported answer" in value.value for value in demo.markdown)


def test_approval_is_a_separate_attributed_event_and_cannot_change_arithmetic(demo, tmp_path):
    store = AuditStore(tmp_path / "review.db")
    state = demo.session_state
    package = state["document_id"]
    before = state["report"].model_dump(mode="json")
    _submit(demo, "Approved")
    assert not store.list_events()
    demo.text_input[0].input("Confirmed follow-up with administrator.")
    demo.text_input[1].input("Synthetic operator")
    _submit(demo, "Approved")
    row, = store.list_events()
    assert row.decision == ReviewDecision.APPROVED and row.actor == "Synthetic operator"
    assert row.document_id == package
    assert row.source_sha256 == hashlib.sha256(state["source_bytes"]).hexdigest()
    assert row.register_sha256 == hashlib.sha256(state["register_bytes"]).hexdigest()
    assert row.register_location.endswith("LP Register!I2")
    provenance = state["document"].fields["capital_call_amount"]
    assert row.evidence_sha256 == hashlib.sha256(provenance.evidence.encode()).hexdigest()
    assert row.chunk_id == provenance.chunk_id
    assert state["report"].model_dump(mode="json") == before
    assert state["report"].overall_status == ReconciliationStatus.MISMATCH
    assert any("REVIEW REQUIRED" in part.value for part in demo.markdown)
    demo.button(key="load_clean").click().run()
    assert state["document_id"] != package
    assert not store.list_events(document_id=state["document_id"])
    demo.button(key="load_northstar").click().run()
    assert state["document_id"] == package
    assert any("Synthetic operator" in part.value for part in demo.markdown)


def test_missing_independent_review_and_markup_fail_closed():
    from streamlit_app import _requires_human_review, _escape_source, _literal_label
    passed = SimpleNamespace(field="due_date", status="PASS")
    assert _requires_human_review(passed, None)
    assert _requires_human_review(passed, SimpleNamespace(findings=[]))
    hostile = '<img src="invalid">\n\n![secret](/invalid) <script>x</script>'
    safe = _escape_source(hostile)
    assert not any(t in safe for t in ("<img", "<script", "\n", "!["))
    assert "![" not in _literal_label(hostile)


def test_comparison_table_requires_matching_build_corpus_and_model():
    from app.evals import rag
    from app.retrieval import DEFAULT_FASTEMBED_MODEL
    from streamlit_app import _comparison_rows

    counts = dict.fromkeys(
        ["recall@5", "exact", "numeric_exact", "citation_correct", "abstention", "decoy_answer"],
        {"numerator": 8, "denominator": 10},
    )
    counts.update(context_words={"mean": 123}, guard_words={"mean": 20}, latency={"median_ms": 5})
    task = {"summary": {mode: {"all": counts} for mode in rag.MODES}}
    payload = {
        "schema_version": "1.1.0", "synthetic": True,
        "application_sha256": rag.comparison_fingerprint(), "k": 5,
        "manifest_sha256": {p.relative_to(rag.ROOT).as_posix(): h for p, h in rag.FROZEN.items()},
        "embedder": f"fastembed:{DEFAULT_FASTEMBED_MODEL}", "qa": task, "extraction": task,
    }
    rows = _comparison_rows(payload)
    assert len(rows) == 8 and rows[0]["Recall@5"] == "—" and rows[1]["Recall@5"] == "8/10"
    for changed in ({"manifest_sha256": {}}, {"k": 3}, {"application_sha256": "stale"},
                    {"synthetic": False}, {"embedder": "hashing-64"}):
        with pytest.raises(ValueError):
            _comparison_rows(payload | changed)
