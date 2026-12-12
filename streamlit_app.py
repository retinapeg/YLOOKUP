from __future__ import annotations

import html
import hashlib
import re
import io
import json
import os
from collections.abc import Mapping
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

import pandas as pd
import streamlit as st

from app.errors import WorkflowError, WorkflowErrorCode, WorkflowStage
from app.evals import EvaluationConfig, run_evaluation
from app.ask import AnswerResult, answer_text, ask, local_index
from app.extraction import (
    OpenAICompatibleExtractor, extract_document,
    extract_indexed_document, extract_supporting_document,
)
from app.ingestion import IngestedDocument, ingest_bytes, ingest_validated
from app.normalization import format_amount
from app.register import RegisterRow, parse_register
from app.retrieval import FastEmbedEmbedder, HybridIndex
from app.file_handling import validate_upload
from app.models import AuditEvent, ReviewDecision, SupportingEvidence
from app.observability import new_request_id, observe_workflow_stage
from app.reconciliation import reconcile_document
from app.review import OpenAICompatibleEvidenceReviewer, review_reconciliation
from app.sample_data import (
    DEMO_FILES,
    DEMO_RECORD_FILES,
    DEMO_REGISTER_FILES,
    load_fund_record,
)
from app.storage import AuditStore


ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("FUNDOPS_DB_PATH", str(ROOT / "data" / "fundops.db")))
AMOUNT_FIELDS = {"commitment_amount", "capital_call_amount", "management_fee", "payment_amount"}
FIELD_LABELS = {
    "payment_amount": "Receipt amount",
    "document_id": "Notice ID check",
    "receipt_id": "Receipt ID",
    "remaining_commitment_amount": "Remaining commitment",
    "document_type": "Document type",
    "fund_name": "Fund name",
    "investor_name": "Investor name",
    "commitment_amount": "Commitment",
    "capital_call_amount": "Capital call",
    "call_date": "Call date",
    "due_date": "Due date",
    "currency": "Currency",
    "bank_account_reference": "Bank / account reference",
    "management_fee": "Management fee",
    "__reviewer_escalation__": "Reviewer escalation",
}
STATUS_LABELS = {
    "PASS": "PASS",
    "MISMATCH": "MISMATCH",
    "MISSING": "MISSING",
    "REVIEW": "REVIEW",
}
ACTION_TO_DECISION = {
    "Approved": ReviewDecision.APPROVED,
    "Rejected": ReviewDecision.REJECTED,
    "Needs investigation": ReviewDecision.NEEDS_INVESTIGATION,
}
DECISION_LABELS = {
    ReviewDecision.APPROVED.value: "Approved",
    ReviewDecision.REJECTED.value: "Rejected",
    ReviewDecision.NEEDS_INVESTIGATION.value: "Needs investigation",
}


st.set_page_config(
    page_title="FundOps Control Room",
    page_icon="◆",
    layout="wide",
    initial_sidebar_state="collapsed",
)


def _css() -> None:
    theme = (ROOT / ".streamlit/fundops.css").read_text(encoding="utf-8")
    st.markdown(f"<style>{theme}</style>", unsafe_allow_html=True)


def _value(value: Any) -> Any:
    return getattr(value, "value", value)


def _clean(value: Any) -> str:
    if value is None or value == "":
        return "—"
    return str(_value(value))


def _escape(value: Any) -> str:
    return _escape_source(_clean(value))


def _literal_label(value: Any) -> str:
    """Neutralize links, images and formatting in Markdown-only widget labels."""
    return re.sub(r"([\\`*_{}\[\]()<>!|~$])", r"\\\1", str(value).replace("\n", " "))


def _currency(record: Any) -> str:
    return _clean(getattr(record, "currency", "GBP")) if record else "GBP"


def _currency_code(value: Any, fallback: str) -> str:
    if value in (None, ""):
        return fallback
    normalized = str(_value(value)).strip().upper()
    return normalized if len(normalized) == 3 and normalized.isalpha() else fallback


def _document_currency(document: Any, fallback: str) -> str:
    return _currency_code(
        _field_value(document, "currency") if document is not None else None,
        fallback,
    )


def _item_currencies(
    item: Any,
    record: Any,
    document: Any,
) -> tuple[str, str]:
    """Return truthful units for the canonical and incoming numeric values."""

    expected_fallback = _currency(record)
    expected = _currency_code(
        getattr(item, "expected_currency", None),
        expected_fallback,
    )
    if item is not None and hasattr(item, "observed_currency"):
        # Canonical reports explicitly use None when the incoming unit was not
        # established. Do not relabel that numeric value with the fund unit.
        observed = _currency_code(getattr(item, "observed_currency"), "")
    else:
        observed = _document_currency(document, "")
    return expected, observed


def _format_value(field: str, value: Any, currency: str = "GBP") -> str:
    if value is None or value == "":
        return "—"
    value = _value(value)
    if field in AMOUNT_FIELDS:
        try:
            amount = Decimal(str(value).replace(",", ""))
            rendered = format_amount(amount)
            return (
                f"{currency} {rendered}"
                if currency
                else f"{rendered} · currency unverified"
            )
        except (InvalidOperation, ValueError):
            pass
    if field in {"call_date", "due_date"}:
        try:
            parsed = date.fromisoformat(str(value))
            return parsed.strftime("%d %b %Y")
        except ValueError:
            pass
    if field == "document_type":
        return str(value).replace("_", " ").title()
    return str(value)


def _format_difference(
    item: Any,
    currency: str,
    observed_currency: Optional[str] = None,
) -> str:
    difference = getattr(item, "difference", None)
    if difference is None:
        return "—"
    field = str(getattr(item, "field", ""))
    if field in AMOUNT_FIELDS:
        if not observed_currency:
            return "Not comparable without a verified incoming currency"
        if observed_currency and observed_currency.casefold() != currency.casefold():
            return "Not comparable across currencies"
        try:
            amount = Decimal(str(difference))
            sign = "+" if amount > 0 else "−" if amount < 0 else ""
            return f"{currency} {sign}{format_amount(amount.copy_abs())}"
        except InvalidOperation:
            return _clean(difference)
    if field in {"call_date", "due_date"}:
        try:
            days = int(difference)
            sign = "+" if days > 0 else ""
            unit = "day" if abs(days) == 1 else "days"
            return f"{sign}{days} {unit}"
        except (TypeError, ValueError):
            return _clean(difference)
    return _clean(difference)


def _field_value(document: Any, field: str) -> Any:
    extracted = getattr(document, "fields", {}).get(field)
    if extracted is not None:
        return getattr(extracted, "value", None)
    if field == "document_type":
        return _value(getattr(document, "document_type", None))
    return None


def _item_status(item: Any) -> str:
    return str(_value(getattr(item, "status", "REVIEW"))).upper()


def _display_status(item: Any) -> str:
    return STATUS_LABELS.get(_item_status(item), "AMBIGUOUS")


def _item_severity(item: Any) -> str:
    return str(_value(getattr(item, "severity", "MEDIUM"))).upper()


def _report_items(report: Any) -> list[Any]:
    return list(getattr(report, "results", getattr(report, "items", [])))


def _field_label(field: str) -> str:
    return FIELD_LABELS.get(field, field.replace("_", " ").title())


def _review_finding(review_report: Any, field: str) -> Any:
    if review_report is None:
        return None
    finder = getattr(review_report, "finding_for", None)
    if callable(finder):
        return finder(field)
    return next(
        (
            finding
            for finding in getattr(review_report, "findings", [])
            if str(getattr(finding, "field", "")) == field
        ),
        None,
    )


def _requires_human_review(item: Any, review_report: Any) -> bool:
    if _item_status(item) != "PASS":
        return True
    field = str(getattr(item, "field", ""))
    finding = _review_finding(review_report, field)
    return finding is None or bool(getattr(finding, "requires_human_review", True))


def _escalated_items(report: Any, review_report: Any) -> list[Any]:
    return [
        item
        for item in _report_items(report)
        if _requires_human_review(item, review_report)
    ]


def _default_selected_field(report: Any, review_report: Any = None) -> Optional[str]:
    items = _report_items(report)
    candidates = [
        item
        for item in items
        if _requires_human_review(item, review_report)
        and _item_severity(item) == "HIGH"
    ]
    if not candidates:
        candidates = [
            item for item in items if _requires_human_review(item, review_report)
        ]
    if not candidates:
        candidates = items
    return str(getattr(candidates[0], "field", "")) if candidates else None


def _lookup(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(key, default)
    return getattr(value, key, default)


def _evaluation_view(payload: Any) -> dict[str, Any]:
    """Adapt the real evaluation artifact without inventing performance values."""

    if payload is None:
        return {"available": False, "metrics": {}, "failure_cases": []}
    try:
        summary = _lookup(payload, "summary")
        extraction = _lookup(summary, "extraction")
        exceptions = _lookup(_lookup(summary, "exception_detection"), "field_level")
        rule_correctness = _lookup(
            _lookup(_lookup(summary, "reconciliation"), "isolated_rule_correctness"),
            "rule_correctness",
        )
        abstention = _lookup(
            _lookup(extraction, "missing_abstention"),
            "correct_abstention_rate",
        )
        reviewer = _lookup(_lookup(summary, "reviewer"), "escalation")
        reviewer_metrics = _lookup(reviewer, "end_to_end")
        operating = _lookup(summary, "operating")
        total_latency = _lookup(_lookup(operating, "latency_ms"), "total")
        gates = _lookup(summary, "regression_gates")
        failures = _lookup(
            payload,
            "failures",
            _lookup(_lookup(summary, "failure_analysis"), "worst_failed_cases", []),
        )
        return {
            "available": True,
            "label": _lookup(summary, "label"),
            "generated_at": _lookup(payload, "generated_at"),
            "artifact_provenance": {
                "schema_version": _lookup(payload, "schema_version"),
                "git_commit": _lookup(_lookup(payload, "run", {}), "git_commit"),
                "git_worktree_dirty": _lookup(
                    _lookup(payload, "run", {}), "git_worktree_dirty"
                ),
                "execution_mode": _lookup(_lookup(payload, "run", {}), "mode"),
            },
            "dataset": _lookup(payload, "dataset", {}),
            "metrics": {
                "field_accuracy": _lookup(extraction, "exact_normalized_field_accuracy"),
                "exception_recall": _lookup(exceptions, "recall"),
                "exception_precision": _lookup(exceptions, "precision"),
                "rule_correctness": rule_correctness,
                "abstention": abstention,
                "cases_evaluated": _lookup(_lookup(summary, "sample_size"), "selected_cases"),
                "latency_ms": _lookup(total_latency, "median_ms"),
                "reviewer_recall": _lookup(reviewer_metrics, "recall"),
                "reviewer_precision": _lookup(reviewer_metrics, "precision"),
            },
            "gates": gates,
            "operating": operating,
            "failure_cases": list(failures or []),
        }
    except (KeyError, TypeError):
        return {"available": False, "metrics": {}, "failure_cases": []}


def _rate_value(value: Any) -> Any:
    return _lookup(value, "value") if isinstance(value, Mapping) else value


def _rate_fraction(value: Any) -> str:
    if not isinstance(value, Mapping):
        return ""
    numerator = _lookup(value, "numerator")
    denominator = _lookup(value, "denominator")
    if numerator is None or denominator is None:
        return ""
    return f"{int(numerator):,}/{int(denominator):,}"


def _format_eval_metric(key: str, value: Any) -> str:
    if value is None:
        return "—"
    if key in {
        "field_accuracy",
        "exception_recall",
        "exception_precision",
        "rule_correctness",
        "abstention",
        "reviewer_recall",
        "reviewer_precision",
    }:
        try:
            number = float(_rate_value(value))
            percentage = number * 100 if 0 <= number <= 1 else number
            return f"{percentage:.1f}%"
        except (TypeError, ValueError):
            return _clean(value)
    if key == "cases_evaluated":
        try:
            return f"{int(value):,}"
        except (TypeError, ValueError):
            return _clean(value)
    if key == "latency_ms":
        try:
            return f"{float(value):,.0f} ms"
        except (TypeError, ValueError):
            return _clean(value)
    return _clean(value)


@st.cache_data(show_spinner=False)
def _run_fixture_evaluation() -> dict[str, Any]:
    """Run the checked-in synthetic corpus through the current local code."""

    return run_evaluation(
        EvaluationConfig(output_path=None, mode="fixture", enable_reviewer=True),
        write_output=False,
    )


@st.cache_resource
def _audit_store(db_path: str) -> AuditStore:
    return AuditStore(Path(db_path))


def _review_map(
    store: AuditStore,
    case_id: str,
    document_id: str,
    fields: list[str],
) -> dict[str, AuditEvent]:
    latest: dict[str, AuditEvent] = {}
    for field in fields:
        event = store.latest_decision(
            case_id,
            field,
            document_id=document_id,
        )
        if event is not None:
            latest[field] = event
    return latest


def _document_scope_id(
    content: bytes, record: Any, document: Any, register_row: RegisterRow | None = None,
    report: Any = None, supporting: SupportingEvidence | None = None,
) -> str:
    """Bind a decision to evidence, not time, filenames on disk or UI state."""
    extraction = document.model_dump(
        mode="json", exclude={"fields": {"__all__": {"timestamp"}}},
    )
    # Keep old, register-free full-document packages addressable. New optional
    # coordinates have no meaning when absent.
    extraction.pop("source_sha256", None)  # the exact bytes are already included
    if not extraction["requires_source_review"]:
        extraction.pop("requires_source_review")
    if extraction.get("retrieval") is None:
        extraction.pop("retrieval", None)
    for field in extraction["fields"].values():
        for key in ("document_id", "chunk_id", "char_start", "char_end"):
            if field.get(key) is None:
                field.pop(key, None)
    parts = [
        content, record.model_dump_json().encode(),
        json.dumps(extraction, sort_keys=True, separators=(",", ":")).encode(),
    ]
    if supporting:
        parts.append(json.dumps(
            supporting.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
        ).encode())
    if register_row:
        parts.append(json.dumps([
            register_row.document_id, register_row.sheet, register_row.row_number,
        ], separators=(",", ":")).encode())
        # A newly detected register hold needs a fresh human review even if
        # the underlying file and ten observed notice fields have not changed.
        holds = [
            (item.field, item.status.value, item.register_locations, item.explanation)
            for item in getattr(report, "results", ()) if item.register_locations
        ]
        if holds:
            parts.append(json.dumps(holds, separators=(",", ":")).encode())
    return "sha256:" + hashlib.sha256(b"\0".join(parts)).hexdigest()


def _scope_token() -> str:
    document_id = str(st.session_state.get("document_id", "unspecified"))
    return hashlib.sha256(document_id.encode("utf-8")).hexdigest()[:12]


def _selected_extractor() -> OpenAICompatibleExtractor | None:
    if st.session_state.get("use_ai_extraction", False):
        return OpenAICompatibleExtractor()
    return None


def _selected_reviewer() -> OpenAICompatibleEvidenceReviewer | None:
    if st.session_state.get("use_ai_review", False):
        return OpenAICompatibleEvidenceReviewer()
    return None


def _extraction_stage(extractor: OpenAICompatibleExtractor | None) -> WorkflowStage:
    if extractor is not None and extractor.available:
        return WorkflowStage.AI_EXTRACTION
    return WorkflowStage.DETERMINISTIC_EXTRACTION


@st.cache_resource(show_spinner=False)
def _local_embedder() -> FastEmbedEmbedder:
    """Only the shared local model is cached. Source indexes stay in the session."""
    return FastEmbedEmbedder()


def _index_documents(documents: list[IngestedDocument], mode: str) -> HybridIndex:
    embedder = _local_embedder() if mode in {"dense", "hybrid"} else None
    return local_index(documents, mode, embedder=embedder)


def _run_notice(
    *,
    filename: str,
    content: bytes,
    content_type: str | None,
    request_id: str,
    demo: str | None = None,
    register_row: RegisterRow | None = None,
    register_bytes: bytes | None = None,
    supporting_upload: Any = None, supporting_role: str | None = None,
) -> str:
    """Publish only after all four observable stages succeed."""
    st.session_state.workflow_request_id = request_id
    register_path = None
    with observe_workflow_stage(request_id, WorkflowStage.FILE_VALIDATION):
        notice = validate_upload(filename, content, content_type, request_id=request_id)
        if notice.suffix not in {".pdf", ".txt"}:
            raise WorkflowError(
                WorkflowErrorCode.UNSUPPORTED_FILE_TYPE, request_id=request_id,
                stage=WorkflowStage.FILE_VALIDATION,
            )
        if demo:
            register_path = DEMO_REGISTER_FILES[demo]
            register_bytes = register_path.read_bytes()
            rows = parse_register(register_path.name, register_bytes, request_id=request_id)
            # The prepared packages deliberately identify one physical LP row.
            register_row = next(row for row in rows if row.sheet == "LP Register" and row.row_number == 2)
            snapshot = load_fund_record(DEMO_RECORD_FILES[demo])
            if register_row.record.reconciliation_values() != snapshot.reconciliation_values():
                raise ValueError("Bundled register and canonical snapshot disagree")
        elif register_row is None:
            register_row = st.session_state.get("register_row")
            register_bytes = st.session_state.get("register_bytes")
            register_path = st.session_state.get("register_path")
        if register_row is not None:
            if (not register_bytes or
                    hashlib.sha256(register_bytes).hexdigest() != register_row.document_id):
                raise ValueError("Selected register no longer matches the supplied bytes")
            record = register_row.record
        else:
            # Explicit fallback to the named, already displayed canonical record.
            record = st.session_state.record
        source = ingest_validated(notice)
        related = supporting = None
        if supporting_upload is not None or supporting_role:
            if supporting_upload is None or supporting_role not in {"notice", "receipt"}:
                raise ValueError("A second source needs both a role and a file")
            related = validate_upload(
                supporting_upload.name, supporting_upload.getvalue(),
                getattr(supporting_upload, "type", None), request_id=request_id,
            )
            if related.suffix not in {".pdf", ".txt"}:
                raise WorkflowError(
                    WorkflowErrorCode.UNSUPPORTED_FILE_TYPE, request_id=request_id,
                    stage=WorkflowStage.FILE_VALIDATION,
                )
            supporting = extract_supporting_document(
                source, ingest_validated(related), role=supporting_role,
            )
    mode = st.session_state.get("notice_mode", "bm25")
    # An instruction in either input blocks provider access across the package.
    extractor = None if supporting and supporting.requires_source_review else _selected_extractor()
    with observe_workflow_stage(request_id, _extraction_stage(extractor)):
        index = _index_documents([source], mode)
        if mode == "full" or not index.chunks:
            document = extract_document(
                notice.original_name, content=notice.data, case_id=record.case_id, extractor=extractor,
            )
        else:
            document = extract_indexed_document(
                index, case_id=record.case_id, mode=mode, extractor=extractor,
            )
    with observe_workflow_stage(request_id, WorkflowStage.RECONCILIATION):
        report = reconcile_document(record, document, register_row=register_row, supporting=supporting)
    with observe_workflow_stage(request_id, WorkflowStage.INDEPENDENT_REVIEW):
        review_report = review_reconciliation(report, reviewer=_selected_reviewer())
    document_id = _document_scope_id(notice.data, record, document, register_row, report, supporting)
    locators = {
        name: f"{evidence.sheet}!{evidence.cell}"
        for name, evidence in register_row.evidence.items() if evidence.cell
    } if register_row else {}
    if supporting and supporting.role == "receipt" and "capital_call_amount" in locators:
        locators["payment_amount"] = locators["capital_call_amount"]
    if register_row and register_row.remaining_commitment:
        limit = register_row.remaining_commitment
        locators["remaining_commitment_amount"] = f"{limit.sheet}!{limit.cell}"
    st.session_state.update({
        "record": record, "document": document, "report": report,
        "review_report": review_report, "document_id": document_id,
        "case_name": record.investor_name, "source_display_name": notice.original_name,
        "source_bytes": notice.data, "source_download_name": notice.original_name,
        "selected_field": _default_selected_field(report, review_report),
        "show_upload": False, "register_path": register_path, "register_cells": locators,
        "register_bytes": register_bytes, "register_row": register_row,
        "supporting": supporting, "supporting_bytes": related.data if related else None,
        "notice_index": index, "notice_source": source, "processed_mode": mode,
        "untrusted_notice": report.requires_source_review, "is_demo": bool(demo),
        "flash": "Reconciliation complete",
    })
    for key in ("upload_error", "qa_result", "qa_index", "qa_package", "qa_input"):
        st.session_state.pop(key, None)
    return request_id


def _set_case(case: str, *, request_id: Optional[str] = None) -> str:
    path = DEMO_FILES[case]
    return _run_notice(
        filename=path.name, content=path.read_bytes(), content_type="application/pdf",
        request_id=request_id or new_request_id(), demo=case,
    )


def _process_upload(
    uploaded: Any, *, request_id: Optional[str] = None,
    register_row: RegisterRow | None = None, register_bytes: bytes | None = None,
    supporting_upload: Any = None, supporting_role: str | None = None,
) -> str:
    return _run_notice(
        filename=uploaded.name, content=uploaded.getvalue(), content_type=getattr(uploaded, "type", None),
        request_id=request_id or new_request_id(), register_row=register_row, register_bytes=register_bytes,
        supporting_upload=supporting_upload, supporting_role=supporting_role,
    )


def _capture_upload_error(
    error: BaseException,
    *,
    request_id: Optional[str] = None,
) -> dict[str, str]:
    message = (
        error.public_message
        if isinstance(error, WorkflowError)
        else "The workflow could not be completed. Check the package and try again."
    )
    correlation_id = request_id or (
        error.request_id if isinstance(error, WorkflowError) else new_request_id()
    )
    payload = {"message": message, "request_id": correlation_id}
    st.session_state.workflow_request_id = correlation_id
    st.session_state.upload_error = payload
    return payload


def _render_upload_error() -> None:
    error = st.session_state.get("upload_error")
    if not error:
        return
    st.error(f"{error['message']} Reference: {error['request_id']}")


MODES = {
    "bm25": "BM25 · keyword search",
    "dense": "Dense · local embeddings",
    "hybrid": "Hybrid · BM25 + dense",
    "full": "Full document",
}
MODE_NAMES = {"bm25": "BM25", "dense": "Dense", "hybrid": "Hybrid", "full": "Full document"}


def _render_header() -> str:
    brand, nav, settings = st.columns([3.8, 2.4, 1.05], vertical_alignment="center")
    with brand:
        st.markdown(
            '<div class="brand"><span class="symbol" aria-hidden="true"><i></i><i></i><i></i></span>'
            '<span>FundOps<span class="brand-light"> Control Room</span></span></div>',
            unsafe_allow_html=True,
        )
    with nav:
        workspace = st.radio(
            "Workspace", ["Reconcile", "Ask documents"], horizontal=True,
            label_visibility="collapsed", key="workspace",
        )
    with settings:
        with st.popover("Settings", use_container_width=True):
            st.markdown("#### Notice processing")
            st.selectbox("Extraction context", list(MODES), format_func=MODES.get, key="notice_mode")
            st.caption("Applies when you next load a notice. BM25 and full document work offline. "
                       "Dense and hybrid download local model weights on first use.")
            ai_available = bool(os.getenv("OPENAI_API_KEY"))
            st.markdown("#### Optional model access")
            if ai_available:
                st.caption("Enabling a model sends source text to the configured provider. "
                           "Only use documents approved for that service.")
            else:
                st.caption("Set OPENAI_API_KEY before launch to enable provider calls.")
            st.checkbox("Use OpenAI-compatible extraction", disabled=not ai_available, key="use_ai_extraction")
            st.checkbox("Use OpenAI-compatible evidence review", disabled=not ai_available, key="use_ai_review")
            st.caption("Control comparisons always use local rules. Only a person can record a decision.")
    return workspace


def _load_demo(case: str) -> None:
    request_id = new_request_id()
    try:
        with st.spinner("Reading the notice and register…"):
            _set_case(case, request_id=request_id)
    except Exception as exc:
        _capture_upload_error(exc, request_id=request_id)
        return
    st.rerun()


def _render_actions() -> None:
    loaded = st.session_state.get("document") is not None
    if not loaded and not st.session_state.get("show_upload"):
        st.markdown(
            '<section class="welcome"><div class="welcome-copy"><div class="eyebrow">Capital calls</div>'
            '<h1>Review a capital call</h1><p>Check a notice against the investor register, '
            'inspect the source behind each difference and record your decision.</p>'
            '<div class="welcome-note"><b>Try the Northstar case</b>'
            '<span>Two high-priority exceptions · Synthetic documents</span></div></div>'
            '<div class="preview" aria-label="Northstar sample package">'
            '<div class="preview-id"><b>Northstar Growth Fund II</b><span>CALL 04</span></div>'
            '<div class="file-row"><span class="file-type pdf">PDF</span><div>'
            '<b>Capital call notice</b><small>2 pages · Incoming amount and due date</small></div></div>'
            '<div class="file-row"><span class="file-type">XLSX</span><div>'
            '<b>Investor register</b><small>LP Register · Alderstone Civic Pension Partnership</small></div></div>'
            '</div></section>',
            unsafe_allow_html=True,
        )
    columns = st.columns([1.45, 1.5, 1.56, 3.1], vertical_alignment="center")
    if columns[0].button("Load Demo Case", type="secondary" if loaded else "primary",
                         use_container_width=True, key="load_northstar"):
        _load_demo("discrepancy")
    if columns[1].button("Load Clean Match", use_container_width=True, key="load_clean"):
        _load_demo("matching")
    if columns[2].button("Close upload" if st.session_state.show_upload else "Upload Document",
                         use_container_width=True, key="toggle_upload"):
        st.session_state.show_upload = not st.session_state.show_upload
        st.session_state.pop("upload_error", None)
        st.rerun()
    with columns[3]:
        provider = "Provider enabled" if (
            st.session_state.get("use_ai_extraction") or st.session_state.get("use_ai_review")
        ) else "Local processing"
        next_mode = MODE_NAMES[st.session_state.get("notice_mode", "bm25")]
        st.markdown(
            f'<div class="local-state"><span></span>{provider} &nbsp; · &nbsp; {next_mode} for new notices</div>',
            unsafe_allow_html=True,
        )
    if st.session_state.show_upload:
        _render_upload()
    elif not loaded:
        st.markdown(
            '<div class="next-steps">'
            '<div><b>01 &nbsp; Compare</b><p>Use a PDF or text notice and select a row in an XLSX or CSV register.</p></div>'
            '<div><b>02 &nbsp; Check evidence</b><p>Select any field to see its source. Ask documents for a page or cell citation.</p></div>'
            '<div><b>03 &nbsp; Record a decision</b><p>Explain how to resolve the exception. The original comparison stays visible.</p></div>'
            '</div>', unsafe_allow_html=True,
        )
    _render_upload_error()


def _render_upload() -> None:
    with st.container(border=True):
        st.markdown("### Process a notice")
        st.caption("Choose the expected record independently of the notice. Files stay in this session. "
                   "The upload limit is 10 MiB per file.")
        left, right = st.columns(2)
        notice = left.file_uploader("Capital call notice · PDF or TXT", type=["pdf", "txt"], key="main_upload")
        register = right.file_uploader(
            "Investor register · XLSX or CSV", type=["xlsx", "csv"], key="main_register",
            help="Use the bundled register headers. Use one visible sheet or a sheet named LP Register.",
        )
        row, snapshot = None, None
        if register:
            snapshot = register.getvalue()
            try:
                rows = parse_register(register.name, snapshot, content_type=register.type)
            except WorkflowError as exc:
                st.error(f"{exc.public_message} Reference: {exc.request_id}")
                st.caption("Use the register template with active rows, literal amounts and ISO dates.")
                return
            row = st.selectbox(
                "Select the authoritative row", rows, index=None,
                format_func=lambda r: (
                    f"{r.sheet} · row {r.row_number} · {r.record_id} · {r.record.investor_name} · "
                    f"{_format_value('capital_call_amount', r.record.capital_call_amount, r.record.currency)}"
                ), key=f"register_pick_{rows[0].document_id[:16]}",
                placeholder="Choose by record and physical row",
            )
            if row and row.ambiguous_rows:
                st.warning(
                    "Check the selected record against other active rows "
                    + ", ".join(map(str, row.ambiguous_rows))
                    + ". The investor match will require a human decision."
                )
        else:
            record = st.session_state.record
            source = st.session_state.get("register_row")
            title = (f"{source.source} · {source.sheet} row {source.row_number}" if source
                     else "Bundled Albion record")
            st.markdown(
                f'<div class="annotation"><b>Expected record</b> &nbsp; {_escape(title)}<br>'
                f'{_escape(record.investor_name)} · '
                f'{_escape(_format_value("capital_call_amount", record.capital_call_amount, record.currency))} · '
                f'Due {_escape(_format_value("due_date", record.due_date))}</div>',
                unsafe_allow_html=True,
            )
        options = {"None": None, "Compare a payment receipt": "receipt", "Check another notice ID": "notice"}
        role = options[st.selectbox("Supporting check (optional)", list(options), key="supporting_check")]
        related = None
        if role:
            related = st.file_uploader(
                "Payment receipt · PDF or TXT" if role == "receipt" else "Second notice · PDF or TXT",
                type=["pdf", "txt"], key=f"supporting_{role}",
            )
            st.caption("This check uses both selected files locally. It cannot replace a notice value.")
        run, template = st.columns([1, 1])
        if run.button("Extract & reconcile", type="primary", use_container_width=True,
                      disabled=not notice or (register is not None and row is None)
                      or (role is not None and related is None), key="main_process"):
            request_id = new_request_id()
            try:
                with st.spinner("Validating source evidence and checking controls…"):
                    _process_upload(
                        notice, request_id=request_id, register_row=row, register_bytes=snapshot,
                        supporting_upload=related, supporting_role=role,
                    )
            except Exception as exc:
                _capture_upload_error(exc, request_id=request_id)
            else:
                st.rerun()
        template.download_button(
            "Download register template", DEMO_REGISTER_FILES["discrepancy"].read_bytes(),
            file_name="investor_register.xlsx", use_container_width=True,
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )


def _render_passage(text: str) -> None:
    # Streamlit serializes even collapsed sections on every rerun.
    st.code(text[:6000], language="text", wrap_lines=True)
    if len(text) > 6000:
        st.caption("Showing the first 6,000 characters. Check the original for the complete passage.")


def _render_answer(result: AnswerResult, question: str) -> None:
    answer = result.answer
    citation = answer.citation
    html_question = _escape(question)
    st.markdown(
        '<div class="answer-card"><div class="eyebrow">Answer from source</div>'
        f'<h2>{_escape(answer_text(answer))}</h2><p>{html_question}</p></div>',
        unsafe_allow_html=True,
    )
    if citation:
        st.markdown(
            '<div class="quote"><div class="quote-source">'
            f'{_escape(citation.location())}</div><div class="quoted-text">{_escape(citation.quote)}</div></div>',
            unsafe_allow_html=True,
        )
        with st.expander("Verify citation"):
            source = next(c for c in result.context if c.chunk_id == citation.chunk_id)
            st.text(citation.location())
            if citation.char_start is not None:
                st.caption(f"Normalized page characters {citation.char_start}–{citation.char_end} "
                           "(exclusive end). Highlighted below.")
            if citation.char_start is None:
                start = source.text.find(citation.quote)
            else:
                start = citation.char_start - source.char_start
            end = start + len(citation.quote)
            if start < 0 or source.text[start:end] != citation.quote:
                st.error("The citation could not be verified. Check the original source.")
                return
            before, match, after = source.text[:start], source.text[start:end], source.text[end:]
            if len(before) > 500 or len(after) > 750:
                st.caption("Showing nearby text. The full location is recorded above.")
                before, after = before[-500:], after[:750]
            # st.markdown replaces a raw preformatted block with its own
            # renderer and loses the selected span. Feed only escaped text to
            # the sanitized HTML widget and keep the source line breaks.
            st.html(
                f'<div class="source-preview">{_escape_source(before)}<mark>{_escape_source(match)}</mark>'
                f'{_escape_source(after)}</div>'
            )
            st.text(f"Source SHA-256   {citation.document_id}\nChunk           {source.chunk_id}")
    else:
        st.warning(answer.abstention_reason)
        st.caption("Try a single named item or period. Switch to the full document to check for omitted evidence.")
    context_n = len(result.context)
    st.caption(
        f"{MODE_NAMES[result.mode]} · {context_n} passages · {result.context_words:,} words inspected. "
        "Answers are limited to the selected evidence. They cannot change a comparison or decision."
    )
    if result.hits:
        with st.expander("Inspect ranked evidence"):
            for hit in result.hits:
                c = hit.chunk
                ranks = [f"#{hit.rank}", c.citation()]
                if hit.bm25_rank:
                    ranks.append(f"BM25 #{hit.bm25_rank}")
                if hit.dense_rank:
                    ranks.append(f"Dense #{hit.dense_rank}")
                if c.is_archived:
                    ranks.append("Excluded · archived")
                if c.is_untrusted_instruction:
                    ranks.append("Excluded · untrusted content")
                st.text("   ·   ".join(ranks))
                _render_passage(c.text)


def _escape_source(text: str) -> str:
    """HTML-escape untrusted text without replacing any whitespace or empty string."""
    # No Markdown blocks or images in interpolated source data.
    return (html.escape(text, quote=True).replace("\n", "&#10;").replace("\r", "&#13;")
            .replace("[", "&#91;").replace("]", "&#93;"))


def _ask_workspace() -> None:
    st.markdown(
        '<div class="question-head"><div class="eyebrow">Document search</div>'
        '<h1>Ask documents</h1><p>Look up one stated fact. Check its original page or spreadsheet cell.</p></div>',
        unsafe_allow_html=True,
    )
    options = []
    if st.session_state.get("notice_source"):
        options.append("Current notice")
    if st.session_state.get("register_row"):
        options.append("Current register")
    options += ["Northstar notice", "Quarterly report + workbook", "Upload a document pack"]
    sources, methods = st.columns([1.42, 1])
    scope = sources.selectbox("Evidence source", options, key="qa_scope")
    mode = methods.selectbox("Search method", list(MODES), format_func=MODES.get, key="qa_mode")
    examples = ["What is the capital call amount?", "When is payment due?", "What is the payment reference?"]
    inputs: list[tuple[str, bytes, str | None]] = []
    if scope == "Upload a document pack":
        uploads = st.file_uploader(
            "PDF, TXT, CSV or XLSX · Up to 8 files and 25 MiB total",
            type=["pdf", "txt", "csv", "xlsx"], accept_multiple_files=True, key="qa_upload",
        )
        if len(uploads) > 8 or sum(f.size for f in uploads) > 25 * 1024 * 1024:
            st.error("Use up to eight files with a combined size of 25 MiB or less.")
            return
        inputs = [(f.name, f.getvalue(), f.type) for f in uploads]
    elif scope == "Quarterly report + workbook":
        pack = st.selectbox("Synthetic reporting package", [f"pack-{n:02}" for n in range(1, 5)])
        folder = ROOT / "data" / "rag_packs" / pack
        inputs = [(name, (folder / name).read_bytes(), None)
                  for name in ("quarterly_report.pdf", "capital_account.xlsx")]
        examples = ["What management fee was charged for Q3 2026?",
                    "What is the annual management fee rate?", "What is the net IRR since inception?"]
    elif scope == "Current register":
        row = st.session_state.register_row
        inputs = [(row.source, st.session_state.register_bytes, None)]
        examples = [f"What is the capital call amount for {row.record.investor_name}?",
                    f"What is the payment deadline for {row.record.investor_name}?"]
    elif scope == "Current notice":
        inputs = [(st.session_state.source_download_name, st.session_state.source_bytes, None)]
    else:
        path = DEMO_FILES["discrepancy"]
        inputs = [(path.name, path.read_bytes(), "application/pdf")]
    if mode in {"hybrid", "dense"}:
        st.caption("FastEmbed runs locally. The first use downloads model weights. Documents stay on this device.")
    if not inputs:
        st.session_state.pop("qa_package", None)
        st.info("Add files above to start a private search in this session.")
        st.session_state.pop("qa_result", None)
        st.session_state.pop("qa_index", None)
        return
    # Include both names and bytes. Equal content under an archive name cannot
    # silently inherit a result for the active notice, and vice versa.
    identity = (scope, tuple((name, hashlib.sha256(data).hexdigest()) for name, data, _ in inputs))
    if identity != st.session_state.get("qa_package"):
        st.session_state.pop("qa_index", None)
        st.session_state.pop("qa_result", None)
        st.session_state.qa_package = identity
        st.session_state.qa_input = examples[0]
    elif "qa_input" not in st.session_state:
        previous = st.session_state.get("qa_result")
        st.session_state.qa_input = previous[0] if previous else examples[0]
    if mode != st.session_state.get("qa_method"):
        # A method switch keeps the question for comparison but never shows
        # the previous method's result under the new heading.
        st.session_state.pop("qa_result", None)
        st.session_state.qa_method = mode
    if scope == "Current register":
        st.caption("Search covers the whole register. Name the investor and verify the row in the citation.")
    with st.form("ask_form"):
        search, submit = st.columns([4, 1], vertical_alignment="bottom")
        question = search.text_input("Question", key="qa_input", max_chars=500, placeholder=examples[0])
        run = submit.form_submit_button("Ask", type="primary", use_container_width=True)
    st.caption("Try another question · " + examples[1] if len(examples) > 1 and scope != "Current register"
               else "Select a single investor, fund, call number or reporting period.")
    if run:
        st.session_state.pop("qa_result", None)
        if not question.strip():
            st.warning("Enter a question about these documents.")
            return
        try:
            with st.spinner("Finding and checking source evidence…"):
                index = st.session_state.get("qa_index")
                if index is None and scope == "Current notice":
                    index = st.session_state.notice_index
                if index is None or (mode in {"dense", "hybrid"} and index.embedder is None):
                    documents = [ingest_bytes(name, data, content_type=mime) for name, data, mime in inputs]
                    index = _index_documents(documents, mode)
                st.session_state.qa_index = index
                result = ask(index, question, mode=mode, k=5)
                st.session_state.qa_result = (question, result)
        except Exception as exc:
            if isinstance(exc, WorkflowError):
                st.error(f"{exc.public_message} Reference: {exc.request_id}")
            else:
                st.error("Search could not complete. Check file types and unique filenames, "
                         f"or try BM25 without a model. Reference: {new_request_id()}")
    if saved := st.session_state.get("qa_result"):
        _render_answer(saved[1], saved[0])
    else:
        st.markdown(
            '<div class="search-ready"><b>Ready to search</b><div>' +
            " &nbsp; · &nbsp; ".join(_escape(name) for name, _, _ in inputs) +
            '</div><p>Ask for a value, date or reference. Unsupported questions and '
            'conflicting evidence lead to an explicit abstention.</p></div>', unsafe_allow_html=True,
        )


def _render_metric(label: str, value: Any, note: str, tone: str = "") -> None:
    st.markdown(
        f"""
        <div class="metric-card">
          <div class="metric-label">{_escape(label)}</div>
          <div class="metric-value {tone}">{_escape(value)}</div>
          <div class="metric-note">{_escape(note)}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def _render_case_status(report: Any, document: Any, review_report: Any = None) -> None:
    overall = str(_value(getattr(report, "overall_status", "REVIEW"))).upper()
    is_pass = overall == "PASS" and not _escalated_items(report, review_report)
    label = "ALL CONTROLS PASSED" if is_pass else "REVIEW REQUIRED"
    status_class = "match" if is_pass else "mismatch"
    source = st.session_state.get("source_display_name") or Path(
        str(getattr(document, "source_document", "Document"))
    ).name
    case_id = str(getattr(report, "case_id", "Case"))
    investor = st.session_state.get("case_name", case_id)
    method = MODE_NAMES.get(st.session_state.get("processed_mode"), "Reconciliation")
    case_type = "Synthetic demo · " if st.session_state.get("is_demo") else ""
    generated_at = getattr(report, "generated_at", None)
    completed = (
        generated_at.astimezone(timezone.utc).strftime("%d %b %Y %H:%M UTC")
        if isinstance(generated_at, datetime)
        else "just now"
    )
    st.markdown(
        f"""
        <div class="case-strip {'pass' if is_pass else ''}">
          <div>
            <div class="case-name">{_escape(investor)}</div>
            <div class="case-meta">{case_type}{_escape(case_id)} · {_escape(source)} · {_escape(method)} · {_escape(completed)}</div>
          </div>
          <span class="status status-{status_class}">{_escape(label)}</span>
        </div>
        """,
        unsafe_allow_html=True,
    )


def _render_flagship_break(report: Any, record: Any, document: Any = None) -> None:
    amount_item = next(
        (
            item
            for item in _report_items(report)
            if str(getattr(item, "field", "")) == "capital_call_amount"
            and _item_status(item) != "PASS"
        ),
        None,
    )
    if amount_item is None:
        return

    provenance = getattr(amount_item, "provenance", None)
    register_row = st.session_state.get("register_row")
    register_name = register_row.source if register_row else "Canonical record"
    register_cell = st.session_state.get("register_cells", {}).get(
        "capital_call_amount", "Selected record"
    )
    source = _display_source_name(
        getattr(provenance, "source", getattr(report, "source_document", "notice.pdf"))
    )
    location = _source_location(provenance)
    expected_currency, observed_currency = _item_currencies(
        amount_item,
        record,
        document or st.session_state.get("document"),
    )
    expected = _format_value(
        "capital_call_amount", getattr(amount_item, "expected", None), expected_currency
    )
    observed = _format_value(
        "capital_call_amount", getattr(amount_item, "observed", None), observed_currency
    )
    variance = _format_difference(
        amount_item,
        expected_currency,
        observed_currency,
    )
    st.markdown(
        "<div class=\"break-card\">"
        '<div class="break-head"><div>'
        '<div class="break-kicker">CAPITAL CALL · FINANCIAL CONTROL</div>'
        f'</div><span class="status status-mismatch">{_escape(_item_severity(amount_item))} SEVERITY</span></div>'
        '<div class="break-grid">'
        f'<div class="break-cell"><div class="break-label">Expected capital call</div><div class="break-value">{_escape(expected)}</div></div>'
        f'<div class="break-cell"><div class="break-label">Incoming notice</div><div class="break-value">{_escape(observed)}</div></div>'
        f'<div class="break-cell"><div class="break-label">Deterministic variance</div><div class="break-value red">{_escape(variance)}</div></div>'
        "</div>"
        f'<div class="break-sources"><strong>Register</strong> · {_escape(register_name)} · {_escape(register_cell)} &nbsp;|&nbsp; '
        f'<strong>Notice</strong> · {_escape(source)} · {_escape(location)} &nbsp;|&nbsp; '
        '<strong>Tolerance</strong> · zero</div>'
        "</div>",
        unsafe_allow_html=True,
    )


def _render_summary(
    report: Any,
    review_by_field: Mapping,
    review_report: Any = None,
) -> None:
    items = _report_items(report)
    exceptions = _escalated_items(report, review_report)
    high_risk = [item for item in exceptions if _item_severity(item) == "HIGH"]
    awaiting = [
        item for item in exceptions if str(getattr(item, "field", "")) not in review_by_field
    ]
    metrics = [
        ("Notices processed", 1, "Current package", ""),
        ("Fields reconciled", len(items), "Deterministic controls", "green"),
        ("Exceptions", len(exceptions), "Requiring attention", "red" if exceptions else "green"),
        ("High-risk exceptions", len(high_risk), "Priority queue", "red" if high_risk else "green"),
        ("Awaiting review", len(awaiting), "No human decision", "amber" if awaiting else "green"),
    ]
    for column, metric in zip(st.columns(5), metrics):
        with column:
            _render_metric(*metric)


def _table_items(report: Any, review_report: Any = None) -> list[Any]:
    return sorted(
        _report_items(report),
        key=lambda item: (
            not _requires_human_review(item, review_report),
            _item_severity(item) != "HIGH",
        ),
    )


def _review_status(
    item: Any,
    review_by_field: Mapping,
    review_report: Any = None,
) -> str:
    if not _requires_human_review(item, review_report):
        return "Not required"
    field = str(getattr(item, "field", ""))
    event = review_by_field.get(field)
    if event is None:
        return "Awaiting review"
    return DECISION_LABELS.get(event.decision.value, event.decision.value.replace("_", " ").title())


def _display_source_name(raw_source: Any) -> str:
    return Path(str(raw_source or st.session_state.get("source_display_name") or "Source")).name


def _evidence_download(item: Any) -> tuple[str, bytes] | None:
    """Resolve the cited source by role and digest, including identical basenames."""
    secondary = item.field in {"document_id", "payment_amount"}
    origin = st.session_state.get("supporting" if secondary else "notice_source")
    data = st.session_state.get("supporting_bytes" if secondary else "source_bytes")
    if origin is None or not data:
        return None
    evidence = getattr(item, "provenance", None)
    if (getattr(evidence, "source", origin.source) != origin.source
            or (getattr(evidence, "document_id", None) or origin.document_id) != origin.document_id
            or hashlib.sha256(data).hexdigest() != origin.document_id):
        return None
    return origin.source, data


def _table_frame(
    report: Any,
    record: Any,
    review_by_field: Mapping,
    review_report: Any = None,
    document: Any = None,
) -> tuple[pd.DataFrame, list[Any]]:
    items = _table_items(report, review_report)
    document = document or st.session_state.get("document")
    rows = []
    for item in items:
        provenance = getattr(item, "provenance", None)
        source = getattr(provenance, "source", None) or getattr(report, "source_document", "—")
        page = getattr(provenance, "page", None)
        source_label = _display_source_name(source)
        if page is not None:
            source_label = f"{source_label} · p.{page}"
        field = str(getattr(item, "field", ""))
        expected_currency, observed_currency = _item_currencies(
            item,
            record,
            document,
        )
        rows.append(
            {
                "Field": _field_label(field),
                "Expected": _format_value(
                    field,
                    getattr(item, "expected", None),
                    expected_currency,
                ),
                "Observed": _format_value(
                    field,
                    getattr(item, "observed", None),
                    observed_currency,
                ),
                "Status": _display_status(item),
                "Severity": _item_severity(item),
                "Source": source_label,
                "Review status": _review_status(item, review_by_field, review_report),
            }
        )
    return pd.DataFrame(rows), items


def _status_style(value: Any) -> str:
    return {
        "PASS": "background-color:#e8f3ee;color:#17634f;font-weight:750",
        "MISMATCH": "background-color:#fbe8e6;color:#a2352e;font-weight:800",
        "MISSING": "background-color:#fff2dc;color:#8d570f;font-weight:800",
        "REVIEW": "background-color:#f1ecfa;color:#65508e;font-weight:800",
    }.get(str(value), "")


def _severity_style(value: Any) -> str:
    if str(value) == "HIGH":
        return "color:#a2352e;font-weight:800"
    if str(value) == "MEDIUM":
        return "color:#8d570f;font-weight:750"
    return "color:#63716c;font-weight:650"


def _review_style(value: Any) -> str:
    if str(value) == "Awaiting review":
        return "background-color:#fff2dc;color:#8d570f;font-weight:750"
    if str(value) == "Investigating":
        return "background-color:#f1ecfa;color:#65508e;font-weight:750"
    return "color:#46534f;font-weight:650"


def _selected_item(report: Any) -> Optional[Any]:
    items = _report_items(report)
    selected = st.session_state.get("selected_field")
    return next(
        (item for item in items if str(getattr(item, "field", "")) == selected),
        items[0] if items else None,
    )


def _render_reconciliation_table(
    report: Any,
    record: Any,
    review_by_field: Mapping,
    review_report: Any = None,
    document: Any = None,
) -> None:
    frame, items = _table_frame(
        report,
        record,
        review_by_field,
        review_report,
        document,
    )
    if frame.empty:
        st.info("No reconciliation fields were returned for this package.")
        return
    styled = (
        frame.style.map(_status_style, subset=["Status"])
        .map(_severity_style, subset=["Severity"])
        .map(_review_style, subset=["Review status"])
    )
    dataframe_args = {
        "use_container_width": True,
        "hide_index": True,
        "height": min(465, 38 * (len(frame) + 1) + 6),
        "column_order": ["Field", "Expected", "Observed", "Status", "Severity", "Review status"],
        "column_config": {
            "Field": st.column_config.TextColumn("Field"),
            "Expected": st.column_config.TextColumn("Expected"),
            "Observed": st.column_config.TextColumn("Observed"),
            "Status": st.column_config.TextColumn("Status"),
            "Severity": st.column_config.TextColumn("Severity", width="small"),
            "Review status": st.column_config.TextColumn("Review status"),
        },
    }
    event = st.dataframe(
        styled,
        on_select="rerun",
        selection_mode="single-row",
        key=f"reconciliation_table_{_scope_token()}",
        **dataframe_args,
    )
    selection = getattr(event, "selection", None)
    selected_rows = (
        selection.get("rows", [])
        if isinstance(selection, Mapping)
        else getattr(selection, "rows", [])
    )
    if selected_rows:
        row = int(selected_rows[0])
        if 0 <= row < len(items):
            st.session_state.selected_field = str(getattr(items[row], "field", ""))


def _optional_attr(value: Any, *names: str) -> Any:
    for name in names:
        candidate = _lookup(value, name)
        if candidate not in (None, ""):
            return candidate
    return None


def _source_location(provenance: Any) -> str:
    sheet = _optional_attr(provenance, "sheet", "sheet_name")
    cell = _optional_attr(provenance, "cell", "cell_reference")
    if sheet or cell:
        parts = [f"Sheet {sheet}" if sheet else None, f"Cell {cell}" if cell else None]
        return " · ".join(part for part in parts if part)
    page = _optional_attr(provenance, "page")
    kind = "TXT" if str(_optional_attr(provenance, "source") or "").lower().endswith(".txt") else "PDF"
    return f"{kind} page {page}" if page is not None else "No cited location"


def _drawer_row(label: str, value: Any) -> str:
    return (
        '<div class="drawer-row">'
        f'<div class="drawer-label">{_escape(label)}</div>'
        f'<div class="drawer-value">{_escape(value)}</div>'
        "</div>"
    )


def _render_evidence_drawer(item: Any, report: Any) -> None:
    if item is None:
        st.info("Select a field to inspect its source evidence.")
        return
    field = str(getattr(item, "field", ""))
    provenance = getattr(item, "provenance", None)
    raw_source = _optional_attr(provenance, "source") or getattr(report, "source_document", "Not provided")
    method = _optional_attr(provenance, "method", "extraction_method")
    confidence = _optional_attr(provenance, "confidence")
    evidence = _optional_attr(provenance, "evidence")
    with st.container(border=True):
        st.markdown(
            f'<div class="drawer-kicker">Source evidence</div><div class="drawer-title">{_escape(_field_label(field))}</div>',
            unsafe_allow_html=True,
        )
        st.markdown(
            _drawer_row("Source document", _display_source_name(raw_source))
            + _drawer_row("Location", _source_location(provenance))
            + _drawer_row(
                "Extractor",
                str(_value(method)).replace("_", " ").title() if method else "Not provided",
            )
            + _drawer_row(
                "Extraction confidence",
                f"{float(confidence):.0%} · Uncalibrated" if confidence is not None else "Not provided",
            )
            + _drawer_row("Register cell", st.session_state.get("register_cells", {}).get(field, "—")),
            unsafe_allow_html=True,
        )
        if confidence is not None:
            st.progress(float(confidence))
        st.markdown('<div class="drawer-label">Evidence snippet</div>', unsafe_allow_html=True)
        st.markdown(
            f'<div class="evidence">{_escape(evidence or "No evidence snippet was returned.")}</div>',
            unsafe_allow_html=True,
        )


def _render_reconciliation_workspace(
    report: Any,
    record: Any,
    review_by_field: Mapping,
    review_report: Any = None,
    document: Any = None,
) -> None:
    st.caption("Select a field to check its evidence. Exceptions appear first.")
    table_col, evidence_col = st.columns([4.2, 1.45])
    with table_col:
        _render_reconciliation_table(
            report,
            record,
            review_by_field,
            review_report,
            document,
        )
    with evidence_col:
        _render_evidence_drawer(_selected_item(report), report)


def _audit_scalar(value: Any) -> Optional[str]:
    if value is None:
        return None
    value = _value(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def _new_audit_event(
    item: Any,
    decision: ReviewDecision,
    note: str,
    *,
    request_id: str,
    actor: str = "Local reviewer",
) -> AuditEvent:
    report = st.session_state.report
    document = st.session_state.document
    case_id = str(
        getattr(report, "case_id", getattr(document, "document_id", getattr(document, "id", "case")))
    )
    provenance = getattr(item, "provenance", None)
    review_report = st.session_state.get("review_report")
    finding = (
        review_report.finding_for(str(getattr(item, "field", "")))
        if review_report is not None
        else None
    )
    reviewer_status = None
    if finding is not None:
        reviewer_status = (
            f"{finding.status.value} / "
            f"{str(_value(finding.review_method)).replace('_', ' ')}"
        )
    expected_currency, observed_currency = _item_currencies(
        item,
        st.session_state.record,
        document,
    )
    register = st.session_state.get("register_row")
    origin = st.session_state.get("notice_source")
    if item.field in {"document_id", "payment_amount"}:
        origin = st.session_state.get("supporting") or origin
    register_cell = st.session_state.get("register_cells", {}).get(item.field)
    if register_cell and getattr(item, "register_locations", ()):
        register_cell = " · ".join((register_cell, *item.register_locations))
    evidence = getattr(provenance, "evidence", None)
    kwargs = {
        "source_sha256": origin.document_id if origin else None,
        "register_sha256": register.document_id if register else None,
        "register_location": f"{register.source} · {register_cell}" if register and register_cell else None,
        "evidence_sha256": hashlib.sha256(evidence.encode()).hexdigest() if evidence else None,
        "chunk_id": getattr(provenance, "chunk_id", None),
        "case_id": case_id,
        "document_id": st.session_state.get("document_id", "unspecified"),
        "source_document": origin.source if origin else getattr(document, "source_document", None),
        "source_location": _source_location(provenance),
        "field": getattr(item, "field", "unknown"),
        "expected_value": _audit_scalar(getattr(item, "expected", None)),
        "observed_value": _audit_scalar(getattr(item, "observed", None)),
        "expected_currency": expected_currency or None,
        "observed_currency": observed_currency or None,
        "difference": _audit_scalar(getattr(item, "difference", None)),
        "reviewer_status": reviewer_status,
        "request_id": request_id,
        "decision": decision,
        "note": note.strip(),
        "actor": actor.strip(),
        "created_at": datetime.now(timezone.utc),
    }
    model_fields = getattr(AuditEvent, "model_fields", {})
    return AuditEvent(
        **{key: value for key, value in kwargs.items() if not model_fields or key in model_fields}
    )


def _render_exception_detail(
    report: Any,
    record: Any,
    store: AuditStore,
    review_by_field: Mapping,
    review_report: Any = None,
    document: Any = None,
) -> None:
    exceptions = _escalated_items(report, review_report)
    if not exceptions:
        st.success("All controls passed. No exceptions require human review.")
        return

    fields = [str(getattr(item, "field", "")) for item in exceptions]
    by_field = {str(getattr(item, "field", "")): item for item in exceptions}
    selected = st.session_state.get("selected_field")
    default_index = fields.index(selected) if selected in fields else 0
    selected_field = st.selectbox(
        "Exception",
        fields,
        index=default_index,
        format_func=lambda field: f"{_field_label(field)} · {_display_status(by_field[field])}",
        key=(
            f"exception_selector_{getattr(report, 'case_id', 'case')}_"
            f"{_scope_token()}"
        ),
    )
    item = by_field[selected_field]
    provenance = getattr(item, "provenance", None)
    evidence = _optional_attr(provenance, "evidence") or "No evidence snippet was returned."
    finding = _review_finding(review_report, selected_field)
    if finding is None:
        reviewer_finding = "Independent evidence check was unavailable."
        reviewer_method = "Unavailable"
    else:
        reviewer_finding = f"{finding.status.value}: {finding.review_reason}"
        reviewer_method = str(_value(finding.review_method)).replace("_", " ").title()
    expected_currency, observed_currency = _item_currencies(
        item,
        record,
        document or st.session_state.get("document"),
    )
    latest = review_by_field.get(selected_field)

    status_col, severity_col, review_col = st.columns([1, 1, 2])
    status_col.metric("Status", _display_status(item))
    severity_col.metric("Severity", _item_severity(item))
    review_col.metric(
        "Review status",
        _review_status(item, review_by_field, review_report),
    )
    st.markdown(
        "<div class=\"comparison-grid\">"
        f'<div class="comparison-cell"><div class="comparison-label">Expected</div><div class="comparison-value">{_escape(_format_value(selected_field, getattr(item, "expected", None), expected_currency))}</div></div>'
        f'<div class="comparison-cell"><div class="comparison-label">Observed</div><div class="comparison-value">{_escape(_format_value(selected_field, getattr(item, "observed", None), observed_currency))}</div></div>'
        f'<div class="comparison-cell"><div class="comparison-label">Difference</div><div class="comparison-value">{_escape(_format_difference(item, expected_currency, observed_currency))}</div></div>'
        "</div>",
        unsafe_allow_html=True,
    )

    why_col, reviewer_col = st.columns(2)
    with why_col:
        st.markdown("##### Why flagged")
        st.markdown(
            f'<div class="annotation">{_escape(getattr(item, "explanation", "Review required."))}</div>',
            unsafe_allow_html=True,
        )
    with reviewer_col:
        st.markdown("##### Independent reviewer finding")
        st.markdown(
            f'<div class="annotation">{_escape(reviewer_finding)}</div>',
            unsafe_allow_html=True,
        )
        st.caption(f"{reviewer_method} · Checks the cited evidence only.")
    st.markdown("##### Evidence")
    st.markdown(f'<div class="evidence">{_escape(evidence)}</div>', unsafe_allow_html=True)
    st.text(
        f"Exact locator · {_display_source_name(getattr(provenance, 'source', None))} · "
        f"{_source_location(provenance)}"
    )
    if snapshot := _evidence_download(item):
        source_name, source_bytes = snapshot
        st.download_button(
            "Download exact source document",
            data=source_bytes,
            file_name=str(source_name),
            mime=("application/pdf" if str(source_name).casefold().endswith(".pdf") else "text/plain"),
            key=f"download_source_{_scope_token()}_{selected_field}",
        )
    st.caption(
        "Only a person can record a decision. It leaves every control result intact "
        "and never authorizes a payment."
    )

    if latest is not None:
        st.caption(
            f"Latest decision · {DECISION_LABELS.get(latest.decision.value, latest.decision.value)} "
            f"by {_literal_label(latest.actor)} on {latest.created_at.astimezone(timezone.utc).strftime('%d %b %Y %H:%M UTC')}. "
            f"Evidence review then · {_literal_label(latest.reviewer_status or 'unavailable')}"
        )

    st.markdown("##### Human action")
    st.caption("The log saves your decision, reason, source references and self-reported reviewer name.")
    form_key = (
        f"review-{getattr(report, 'case_id', 'case')}-"
        f"{_scope_token()}-{selected_field}"
    )
    with st.form(form_key, clear_on_submit=True):
        note_col, reviewer_col = st.columns([3, 1])
        reason = note_col.text_input(
            "Reason (required)",
            placeholder="At least 8 characters — cite the control or follow-up",
            max_chars=280,
        )
        actor = reviewer_col.text_input(
            "Reviewer", value="Local reviewer", max_chars=64,
            help="Self-reported name for the local audit log. No identity verification is performed.",
        )
        investigate_col, approve_col, keep_col = st.columns(3)
        investigate = investigate_col.form_submit_button(
            "Needs investigation",
            type="primary",
            use_container_width=True,
        )
        approve = approve_col.form_submit_button("Approved", use_container_width=True)
        keep = keep_col.form_submit_button("Rejected", use_container_width=True)
        action = (
            "Approved"
            if approve
            else "Rejected"
            if keep
            else "Needs investigation"
            if investigate
            else None
        )
        if action is not None:
            clean_reason = reason.strip()
            if not actor.strip() or not actor.isprintable():
                st.error("Enter a reviewer name to record the decision.")
            elif len(clean_reason) < 8:
                st.error("Enter a reason of at least 8 characters before recording this action.")
            else:
                request_id = new_request_id()
                try:
                    decision = ACTION_TO_DECISION[action]
                    with observe_workflow_stage(
                        request_id,
                        WorkflowStage.AUDIT_APPEND,
                    ):
                        try:
                            store.append(
                                _new_audit_event(
                                    item,
                                    decision,
                                    clean_reason,
                                    request_id=request_id,
                                    actor=actor,
                                )
                            )
                        except Exception as exc:
                            raise WorkflowError(
                                WorkflowErrorCode.AUDIT_WRITE_FAILED,
                                request_id=request_id,
                                stage=WorkflowStage.AUDIT_APPEND,
                            ) from exc
                    st.session_state.decision_flash = f"{action} recorded for {_field_label(selected_field)}"
                    st.rerun()
                except WorkflowError as exc:
                    st.error(
                        f"{exc.public_message} Reference: {exc.request_id}"
                    )


def _event_dict(event: Any) -> dict[str, Any]:
    if hasattr(event, "model_dump"):
        data = event.model_dump(mode="json")
    elif isinstance(event, dict):
        data = dict(event)
    else:
        data = vars(event)
    return {key: _value(value) for key, value in data.items()}


def _render_audit_log(
    store: AuditStore,
    report: Any,
    record: Any,
    document: Any = None,
) -> None:
    case_id = str(getattr(report, "case_id", ""))
    document_id = st.session_state.get("document_id", "unspecified")
    events = store.list_events(
        limit=200,
        case_id=case_id,
        document_id=document_id,
    )
    if not events:
        st.markdown(
            '<div class="empty-state"><strong>No review events yet</strong>Human actions will appear here with timestamp, reviewer, and reason.</div>',
            unsafe_allow_html=True,
        )
        return
    rows = []
    items_by_field = {
        str(getattr(item, "field", "")): item for item in _report_items(report)
    }
    for event in events:
        data = _event_dict(event)
        timestamp = data.get("timestamp") or data.get("created_at")
        decision = str(data.get("decision", ""))
        field = str(data.get("field", ""))
        item = items_by_field.get(field)
        current_expected_currency, current_observed_currency = _item_currencies(
            item,
            record,
            document or st.session_state.get("document"),
        )
        expected_currency = str(
            data.get("expected_currency") or current_expected_currency or ""
        )
        observed_currency = str(
            data.get("observed_currency") or current_observed_currency or ""
        )
        document_id = str(data.get("document_id") or "unspecified")
        digest = (
            f"sha256:{document_id.removeprefix('sha256:')[:12]}…"
            if document_id.startswith("sha256:")
            else document_id
        )
        difference = data.get("difference")
        if field in AMOUNT_FIELDS and difference not in (None, ""):
            if observed_currency.casefold() != expected_currency.casefold():
                difference = "Not comparable across currencies"
            else:
                try:
                    amount = Decimal(str(difference))
                    sign = "+" if amount > 0 else "−" if amount < 0 else ""
                    difference = f"{expected_currency} {sign}{format_amount(amount.copy_abs(), show_cents=True)}"
                except InvalidOperation:
                    pass
        rows.append(
            {
                "Event": data.get("id") or "—",
                "Timestamp (UTC)": str(timestamp).replace("T", " ")[:19],
                "Field": _field_label(field),
                "Human action": DECISION_LABELS.get(decision, decision.replace("_", " ").title()),
                "Reason": data.get("note") or "—",
                "Expected": _format_value(
                    field,
                    data.get("expected_value"),
                    expected_currency,
                ),
                "Observed": _format_value(
                    field,
                    data.get("observed_value"),
                    observed_currency,
                ),
                "Variance": difference or "—",
                "Evidence review": data.get("reviewer_status") or "—",
                "Reviewer": data.get("actor") or data.get("reviewer") or "demo-user",
                "Source": data.get("source_document") or "—",
                "Location": data.get("source_location") or "—",
                "Package digest": digest,
                "Register locator": data.get("register_location") or "—",
                "Evidence chunk": data.get("chunk_id") or "—",
                "Source SHA-256": data.get("source_sha256") or "—",
                "Register SHA-256": data.get("register_sha256") or "—",
                "Evidence SHA-256": data.get("evidence_sha256") or "—",
            }
        )
    latest = rows[0]
    st.markdown(
        '<div class="panel"><div class="panel-label">LATEST DECISION</div>'
        f'<div class="panel-title">{_escape(latest["Field"])} · {_escape(latest["Human action"])}</div>'
        f'<div class="panel-subtitle">{_escape(latest["Timestamp (UTC)"])} UTC · '
        f'{_escape(latest["Reviewer"])} · {_escape(latest["Location"])} · '
        f'{_escape(latest["Register locator"])}</div>'
        f'<div class="annotation">{_escape(latest["Reason"])}</div></div>',
        unsafe_allow_html=True,
    )
    st.dataframe(
        pd.DataFrame(rows),
        use_container_width=True,
        hide_index=True,
        column_config={
            "Event": st.column_config.NumberColumn(width="small"),
            "Timestamp (UTC)": st.column_config.TextColumn(width="medium"),
            "Field": st.column_config.TextColumn(width="medium"),
            "Human action": st.column_config.TextColumn(width="medium"),
            "Reason": st.column_config.TextColumn(width="large"),
            "Expected": st.column_config.TextColumn(width="medium"),
            "Observed": st.column_config.TextColumn(width="medium"),
            "Variance": st.column_config.TextColumn(width="medium"),
            "Evidence review": st.column_config.TextColumn(width="medium"),
            "Reviewer": st.column_config.TextColumn(width="medium"),
            "Source": st.column_config.TextColumn(width="medium"),
            "Location": st.column_config.TextColumn(width="medium"),
            "Package digest": st.column_config.TextColumn(width="medium"),
        },
    )


def _comparison_rows(payload: dict) -> list[dict]:
    """Display only reports made with this reader, labels and real local model."""
    from app.evals.rag import FROZEN, HELDOUT, HELDOUT_SHA256, TOP_K, comparison_fingerprint
    from app.retrieval import DEFAULT_FASTEMBED_MODEL

    expected = {p.relative_to(ROOT).as_posix(): digest for p, digest in FROZEN.items()}
    tasks = {"qa": "Questions", "extraction": "Notice fields"}
    if "heldout" in payload:
        tasks["heldout"] = "Frozen questions"
        expected[HELDOUT.relative_to(ROOT).as_posix()] = HELDOUT_SHA256
    if (
        payload["schema_version"] != "1.1.0" or payload["synthetic"] is not True
        or payload["manifest_sha256"] != expected or payload["k"] != TOP_K
        or payload["embedder"] != f"fastembed:{DEFAULT_FASTEMBED_MODEL}"
        or payload["application_sha256"] != comparison_fingerprint()
    ):
        raise ValueError("Incompatible comparison")
    rows = []
    for task, label in tasks.items():
        for mode in ("full", "bm25", "dense", "hybrid"):
            metrics = payload[task]["summary"][mode]["all"]
            rows.append({
                "Task": label, "Method": MODE_NAMES[mode],
                "Recall@5": "—" if mode == "full" else _rate_fraction(metrics["recall@5"]),
                "Exact": _rate_fraction(metrics["exact"]),
                "Numeric": _rate_fraction(metrics["numeric_exact"]),
                "Citations": _rate_fraction(metrics["citation_correct"]),
                "Refusals": _rate_fraction(metrics["abstention"]),
                "Decoys cited": _rate_fraction(metrics["decoy_answer"]),
                "Words": round(metrics["context_words"]["mean"]),
                "Check words": round(metrics["guard_words"]["mean"]),
                "Median ms": round(metrics["latency"]["median_ms"], 2),
            })
    return rows


def _render_retrieval_evaluation() -> None:
    path = ROOT / ".rag_index/comparison.json"
    with st.expander("Compare retrieval methods"):
        st.caption("The four methods use the same synthetic cases. A search never sends your active "
                   "notice or register to the evaluation runner.")
        if path.is_file():
            try:
                if path.stat().st_size > 8 * 1024 * 1024:
                    raise ValueError("Oversized report")
                report = json.loads(path.read_text(encoding="utf-8"))
                rows = _comparison_rows(report)
                stamp = datetime.fromisoformat(report["started_at"]).astimezone(timezone.utc)
            except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
                st.warning("The local report is unreadable or differs from this version. Run it again below.")
            else:
                st.text(f"Local FastEmbed run · {stamp:%d %b %Y %H:%M UTC}")
                st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
                st.caption("Recall uses answerable questions or fields. Citations count emitted answers. "
                           "Refusals count unavailable labels. Check words count the additional full-notice "
                           "conflict check. Timings exclude model startup and opening the pack.")
        else:
            st.info("Run the comparison locally to show measurements here. The first run downloads model weights.")
        st.code("python -m app.evals.rag compare --embedder fastembed --heldout "
                "--fail-on-regression --output .rag_index/comparison.json", language="bash", wrap_lines=True)


def _render_evaluation() -> None:
    _render_retrieval_evaluation()
    try:
        payload = _run_fixture_evaluation()
    except Exception as exc:
        st.error(
            "The benchmark could not be run. No result values were substituted. "
            f"Error type: {type(exc).__name__}."
        )
        return
    view = _evaluation_view(payload)
    if not view["available"]:
        st.markdown(
            '<div class="empty-state"><strong>Evaluation result unavailable</strong>The artifact did not match the expected schema. No values were substituted or estimated.</div>',
            unsafe_allow_html=True,
        )
        return

    dataset = view["dataset"]
    operating = view["operating"]
    model_calls = _lookup(_lookup(operating, "model_calls", {}), "count", 0)
    selected_documents = _lookup(
        _lookup(payload, "summary", {}).get("sample_size", {}),
        "selected_documents",
        0,
    )
    generated_at = str(view.get("generated_at") or "").replace("T", " ")[:19]
    st.markdown(
        '<div class="eval-disclaimer"><strong>Actual executable benchmark · synthetic regression only.</strong> '
        f'This run processed {int(selected_documents):,} fictional documents through the current '
        f'deterministic fixture path and made {int(model_calls):,} model calls. It is not a claim about '
        'LLM accuracy or production performance.</div>',
        unsafe_allow_html=True,
    )

    gate_payload = view.get("gates") or {}
    gate_rows = list(_lookup(gate_payload, "gates", []) or [])
    gates_passed = sum(bool(_lookup(gate, "passed", False)) for gate in gate_rows)
    metrics = view["metrics"]
    metric_specs = [
        ("Exact extraction", "field_accuracy", _rate_fraction(metrics["field_accuracy"])),
        ("Field exception recall", "exception_recall", _rate_fraction(metrics["exception_recall"])),
        ("Isolated rule correctness", "rule_correctness", _rate_fraction(metrics["rule_correctness"])),
        ("Correct abstention", "abstention", _rate_fraction(metrics["abstention"])),
        ("Regression gates", "gates", f"{gates_passed}/{len(gate_rows)} transparent count gates"),
    ]
    for column, (label, key, note) in zip(st.columns(5), metric_specs):
        with column:
            value = (
                f"{gates_passed}/{len(gate_rows)}"
                if key == "gates"
                else _format_eval_metric(key, metrics.get(key))
            )
            tone = "green" if key == "gates" and bool(_lookup(gate_payload, "passed")) else ""
            _render_metric(label, value, note, tone)
    st.caption(
        "Gate scope is explicit and count-based. It does not validate controls that need context "
        "beyond the current field comparison—such as ambiguity, cross-page, batch, cross-field, "
        "or multi-document checks; reviewer recall below exposes that gap."
    )

    detail_left, detail_right = st.columns([1.35, 1])
    with detail_left:
        st.markdown("##### What this run measured")
        detail_rows = [
            {
                "Measure": "Exception precision",
                "Result": _format_eval_metric("exception_precision", metrics["exception_precision"]),
                "Support": _rate_fraction(metrics["exception_precision"]),
            },
            {
                "Measure": "Independent-review escalation recall",
                "Result": _format_eval_metric("reviewer_recall", metrics["reviewer_recall"]),
                "Support": _rate_fraction(metrics["reviewer_recall"]),
            },
            {
                "Measure": "Independent-review escalation precision",
                "Result": _format_eval_metric("reviewer_precision", metrics["reviewer_precision"]),
                "Support": _rate_fraction(metrics["reviewer_precision"]),
            },
            {
                "Measure": "Median end-to-end latency",
                "Result": _format_eval_metric("latency_ms", metrics["latency_ms"]),
                "Support": f"n={int(selected_documents):,}",
            },
        ]
        st.dataframe(pd.DataFrame(detail_rows), use_container_width=True, hide_index=True)
    with detail_right:
        st.markdown("##### Reproducibility envelope")
        artifact_provenance = view.get("artifact_provenance") or {}
        git_commit = str(_lookup(artifact_provenance, "git_commit", "") or "")
        dirty = _lookup(artifact_provenance, "git_worktree_dirty")
        worktree_state = (
            "dirty — includes uncommitted changes"
            if dirty is True
            else "clean"
            if dirty is False
            else "unavailable"
        )
        st.markdown(
            _drawer_row("Benchmark", view.get("label") or "—")
            + _drawer_row("Dataset", _lookup(dataset, "id", "—"))
            + _drawer_row("Dataset version", _lookup(dataset, "schema_version", "—"))
            + _drawer_row("Dataset SHA-256", str(_lookup(dataset, "sha256", "—"))[:16] + "…")
            + _drawer_row("Code commit", git_commit[:12] if git_commit else "unavailable")
            + _drawer_row("Worktree", worktree_state)
            + _drawer_row("Generated (UTC)", generated_at or "—")
            + _drawer_row("Model calls", model_calls),
            unsafe_allow_html=True,
        )
        download_payload = json.dumps(payload, indent=2, sort_keys=True)
        st.download_button(
            "Download full evaluation artifact",
            data=download_payload,
            file_name="fundops-synthetic-evaluation.json",
            mime="application/json",
            key="download_evaluation_artifact",
        )

    with st.expander("Regression gates", expanded=False):
        for gate in gate_rows:
            icon = "✅" if _lookup(gate, "passed", False) else "❌"
            name = str(_lookup(gate, "name", "gate")).replace("_", " ")
            observed = _lookup(gate, "observed", _lookup(gate, "observed_wrong", "—"))
            if _lookup(gate, "required", None) is not None:
                requirement = f"required {_lookup(gate, 'required')}"
            elif _lookup(gate, "required_minimum", None) is not None:
                requirement = f"minimum {_lookup(gate, 'required_minimum')}"
            elif _lookup(gate, "required_maximum", None) is not None:
                requirement = f"maximum {_lookup(gate, 'required_maximum')}"
            else:
                requirement = "threshold not supplied"
            st.write(f"{icon} {name} · observed {observed} · {requirement}")
        st.caption(_lookup(gate_payload, "policy", ""))

    st.markdown(
        f'<div class="section-heading"><h2>Known failures</h2><span>{len(view["failure_cases"]):,} cases</span></div>',
        unsafe_allow_html=True,
    )
    failures = view["failure_cases"]
    if not failures:
        st.info("No failure cases were returned with this evaluation result.")
        return
    rows = []
    for failure in failures:
        rows.append(
            {
                "Case": _lookup(failure, "case_id", _lookup(failure, "case", "—")),
                "Field": _field_label(str(_lookup(failure, "field", ""))),
                "Expected": _clean(_lookup(failure, "expected", "—")),
                "Observed": _clean(_lookup(failure, "observed", "—")),
                "Failure": _lookup(
                    failure,
                    "failure_category",
                    _lookup(failure, "root_cause", "—"),
                ),
            }
        )
    st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
    st.caption(
        "Compare each failure with its gold evidence before changing a rule. "
        "Some scenarios require information outside the single notice."
    )


def _render_context(record: Any, document: Any) -> None:
    currency = _currency(record)
    register_row = st.session_state.get("register_row")
    register_name = register_row.source if register_row else "Canonical record"
    register_cells = st.session_state.get("register_cells", {})
    left, right = st.columns(2)
    with left:
        rows = [
            ("Fund", getattr(record, "fund_name", None)),
            ("Investor", getattr(record, "investor_name", None)),
            ("Commitment", _format_value("commitment_amount", getattr(record, "commitment_amount", None), currency)),
            ("Expected call", _format_value("capital_call_amount", getattr(record, "capital_call_amount", None), currency)),
            ("Expected due", _format_value("due_date", getattr(record, "due_date", None), currency)),
            ("Amount cell", register_cells.get("capital_call_amount", "—")),
            ("Due date cell", register_cells.get("due_date", "—")),
        ]
        body = "".join(
            f'<div class="kv"><span class="key">{_escape(key)}</span><span class="value">{_escape(value)}</span></div>'
            for key, value in rows
        )
        st.markdown(
            f'<div class="panel"><div class="panel-label">EXPECTED / FUND RECORD</div><div class="panel-title">{_escape(register_name)}</div><div class="panel-subtitle">Selected record used by the deterministic controls</div>{body}</div>',
            unsafe_allow_html=True,
        )
    with right:
        fields = getattr(document, "fields", {})
        confidence_values = [
            float(field.confidence)
            for field in fields.values()
            if getattr(field, "confidence", None) is not None
        ]
        cited_pages = [
            int(field.page)
            for field in fields.values()
            if getattr(field, "page", None) is not None
        ]
        page_count: Any = max(cited_pages) if cited_pages else "—"
        source_bytes = st.session_state.get("source_bytes")
        source_name = st.session_state.get("source_download_name")
        if (
            isinstance(source_bytes, bytes)
            and source_bytes
            and str(source_name).casefold().endswith(".pdf")
        ):
            try:
                from pypdf import PdfReader

                page_count = len(PdfReader(io.BytesIO(source_bytes), strict=False).pages)
            except Exception:
                # Evidence citations remain a useful lower bound if page-count
                # inspection is unavailable; extraction itself has already run.
                pass
        source = getattr(document, "source_document", getattr(document, "filename", "Uploaded document"))
        rows = [
            ("Document type", _format_value("document_type", _field_value(document, "document_type"))),
            ("Fields extracted", len(fields)),
            ("Pages", page_count),
            ("Mean confidence", f"{sum(confidence_values) / len(confidence_values):.0%}" if confidence_values else "—"),
            ("Parser", str(_value(getattr(document, "extraction_method", "Deterministic"))).replace("_", " ").title()),
        ]
        body = "".join(
            f'<div class="kv"><span class="key">{_escape(key)}</span><span class="value">{_escape(value)}</span></div>'
            for key, value in rows
        )
        st.markdown(
            f'<div class="panel"><div class="panel-label">INCOMING / SOURCE DOCUMENT</div><div class="panel-title">{_escape(_display_source_name(source))}</div><div class="panel-subtitle">Structured extraction with field-level provenance</div>{body}</div>',
            unsafe_allow_html=True,
        )
    if register_row:
        st.caption("The selected register row supplies the expected amounts and dates. "
                   "The table preserves the value read from each cell before formatting.")
        register_evidence = dict(register_row.evidence)
        if register_row.remaining_commitment:
            register_evidence["remaining_commitment_amount"] = register_row.remaining_commitment
        st.dataframe(pd.DataFrame([{
            "Field": _field_label(field), "Register evidence": item.evidence or "—",
            "Locator": register_cells.get(field, "No column"),
        } for field, item in register_evidence.items()]), hide_index=True, use_container_width=True)
    workbook_col, source_col = st.columns(2)
    with workbook_col:
        data = st.session_state.get("register_bytes")
        if register_row and data:
            st.download_button(
                "Download original register", data=data, file_name=register_name,
                mime=("text/csv" if register_name.lower().endswith(".csv")
                      else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
                key=f"download_register_{_scope_token()}", use_container_width=True,
            )
        else:
            st.caption("Using the bundled canonical record.")
    with source_col:
        source_bytes = st.session_state.get("source_bytes")
        source_name = st.session_state.get("source_download_name")
        if source_bytes and source_name:
            st.download_button(
                "Download incoming source document",
                data=source_bytes,
                file_name=str(source_name),
                mime=("application/pdf" if str(source_name).casefold().endswith(".pdf") else "text/plain"),
                key=f"download_context_source_{_scope_token()}",
                use_container_width=True,
            )


    if related := st.session_state.get("supporting"):
        st.markdown("#### Supporting evidence")
        st.caption("These local checks cannot overwrite a notice field. Only this pair of files was checked.")
        fields = list(related.fields.items())
        if related.primary_notice_id:
            fields.insert(0, ("Primary notice ID", related.primary_notice_id))
        if fields:
            st.dataframe(pd.DataFrame([{
                "Field": _field_label(key), "Source": field.source,
                "Location": _source_location(field), "Quoted line": field.evidence,
            } for key, field in fields]), hide_index=True, use_container_width=True)
        else:
            st.warning("No verified supporting fields were available. Inspect the original file.")
        st.download_button(
            "Download supporting file", data=st.session_state.supporting_bytes,
            file_name=related.source,
            mime="application/pdf" if related.source.casefold().endswith(".pdf") else "text/plain",
            key=f"download_supporting_{_scope_token()}", use_container_width=True,
        )


def _render_extraction_ledger(document: Any) -> None:
    fields = getattr(document, "fields", {})
    if not fields:
        st.info("No fields were extracted from this document.")
        return
    run_method = str(
        _value(getattr(document, "extraction_method", "DETERMINISTIC"))
    ).replace("_", " ").title()
    observed_currency = _document_currency(document, "")
    st.markdown(
        '<div class="eval-disclaimer"><strong>Extraction contract.</strong> '
        f'Current document mode: {_escape(run_method)}. The optional AI adapter may structure '
        'page text, but every accepted model field must retain a typed value, page, confidence, '
        'and evidence found in the source. Field-level methods below disclose any hybrid fill-ins.'
        '</div>',
        unsafe_allow_html=True,
    )
    for name, extracted in fields.items():
        with st.expander(
            _literal_label(f"{_field_label(name)} · {_format_value(name, extracted.value, observed_currency)}")
        ):
            meta = st.columns(4)
            meta[0].metric("Source", _display_source_name(getattr(extracted, "source", "Unavailable")))
            meta[1].metric("Location", _source_location(extracted))
            confidence = getattr(extracted, "confidence", None)
            meta[2].metric("Confidence", f"{float(confidence):.0%}" if confidence is not None else "Unavailable")
            method = getattr(extracted, "method", "deterministic")
            meta[3].metric("Extractor", str(_value(method)).replace("_", " ").title())
            st.markdown(
                f'<div class="evidence">{_escape(getattr(extracted, "evidence", None) or "No evidence snippet was returned.")}</div>',
                unsafe_allow_html=True,
            )

            if extracted.abstention_reason:
                st.warning(_literal_label(extracted.abstention_reason))
            trace = document.retrieval or {}
            if name in trace and st.session_state.get("notice_index") is not None:
                by_id = {c.chunk_id: c for c in st.session_state.notice_index.chunks}
                st.caption(f"{len(trace[name])} ranked passages · "
                           f"{MODE_NAMES[st.session_state.processed_mode]} · Source SHA-256 "
                           f"{st.session_state.notice_source.document_id}")
                for rank, chunk_id in enumerate(trace[name], start=1):
                    chunk = by_id[chunk_id]
                    label = "Cited" if chunk_id == extracted.chunk_id else "Retrieved"
                    if chunk.is_archived:
                        label = "Archived · excluded"
                    elif chunk.is_untrusted_instruction:
                        label = "Manual review only"
                    st.text(f"{rank}   {label} · {chunk.citation()} · {chunk_id}")
                    _render_passage(chunk.text)


def _init_state() -> None:
    if "record" not in st.session_state:
        st.session_state.record = load_fund_record()
    if "document" not in st.session_state:
        st.session_state.document = None
    if "report" not in st.session_state:
        st.session_state.report = None
    if "case_name" not in st.session_state:
        st.session_state.case_name = "No package loaded"
    if "selected_field" not in st.session_state:
        st.session_state.selected_field = None
    if "source_display_name" not in st.session_state:
        st.session_state.source_display_name = None
    if "document_id" not in st.session_state:
        st.session_state.document_id = "unspecified"
    if "review_report" not in st.session_state:
        st.session_state.review_report = None
    if "show_upload" not in st.session_state:
        st.session_state.show_upload = False
    if "source_bytes" not in st.session_state:
        st.session_state.source_bytes = None
    if "source_download_name" not in st.session_state:
        st.session_state.source_download_name = None
    if "register_path" not in st.session_state:
        st.session_state.register_path = None
    if "register_cells" not in st.session_state:
        st.session_state.register_cells = {}


def main() -> None:
    _css()
    _init_state()
    workspace = _render_header()
    if workspace == "Ask documents":
        _ask_workspace()
        return
    _render_actions()

    if st.session_state.pop("flash", None):
        st.toast("Reconciliation complete")
    decision_flash = st.session_state.pop("decision_flash", None)
    if decision_flash:
        st.toast(decision_flash)

    record = st.session_state.record
    document = st.session_state.document
    report = st.session_state.report

    if document is None or report is None:
        return

    store = _audit_store(str(DB_PATH))
    case_id = str(getattr(report, "case_id", ""))
    document_id = st.session_state.get("document_id", "unspecified")
    review_by_field = _review_map(
        store,
        case_id,
        document_id,
        [str(getattr(item, "field", "")) for item in _report_items(report)],
    )
    review_report = st.session_state.get("review_report")
    _render_case_status(report, document, review_report)
    if report.requires_source_review:
        st.warning("Possible instructions in the source. Model calls were blocked. "
                   "Check every field against the original files before deciding.")
    for item in report.results:
        if item.register_locations:
            st.warning(_literal_label(item.explanation))
        elif item.field in {"document_id", "payment_amount"}:
            prefix = _field_label(item.field) + " · "
            show = st.info if _item_status(item) == "PASS" else st.warning
            show(_literal_label(prefix + item.explanation))
    _render_flagship_break(report, record, document)
    _render_summary(report, review_by_field, review_report)

    if getattr(document, "warnings", None):
        with st.expander("Extraction notes", expanded=False):
            for warning in document.warnings:
                st.warning(_literal_label(warning))

    exception_count = len(_escalated_items(report, review_report))
    tabs = st.tabs(
        [
            "Reconciliation Results",
            f"Exception Queue ({exception_count})",
            "Audit Log",
            "Fund Record",
            "Extraction Ledger",
            "Evals",
        ]
    )
    with tabs[0]:
        _render_reconciliation_workspace(
            report,
            record,
            review_by_field,
            review_report,
            document,
        )
    with tabs[1]:
        _render_exception_detail(
            report,
            record,
            store,
            review_by_field,
            review_report,
            document,
        )
    with tabs[2]:
        st.caption(
            "Decisions for this notice, extraction and register row. Each new action adds a permanent entry."
        )
        _render_audit_log(store, report, record, document)
    with tabs[3]:
        _render_context(record, document)
    with tabs[4]:
        st.caption("Expand any field to check its citation, confidence and retrieval trace.")
        _render_extraction_ledger(document)
    with tabs[5]:
        _render_evaluation()


if __name__ == "__main__":
    main()
