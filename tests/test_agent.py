"""Planning contract tests; none of these transitions dispatch tools."""

from decimal import Decimal
from pathlib import Path
import socket
from urllib import request
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.agent import (
    DeterministicPlanner,
    plan_run,
    record_completed_action,
    stop_run,
)
from app.models import (
    AGENT_ACTION_ORDER,
    AgentAction,
    AgentPlan,
    AgentRunConfig,
    AgentRunState,
    AgentTerminalReason,
    AuditEvent,
)


EXPECTED_ACTIONS = (
    "validate", "extract", "normalize", "reconcile", "independent_review",
    "exception_queue",
)


def completed_state():
    state = plan_run()
    for action in state.plan.actions:
        state = record_completed_action(state, action)
    return state


def test_fake_plan_is_repeatable_offline_and_does_not_claim_execution():
    planner = DeterministicPlanner()
    config = AgentRunConfig()
    first = plan_run(config, planner=planner)
    second = plan_run(config, planner=planner)
    assert first.plan == second.plan == planner.plan(config)
    assert tuple(a.value for a in first.plan.actions) == EXPECTED_ACTIONS
    assert set(AgentAction) == set(first.plan.actions)
    assert first.run_id != second.run_id
    assert isinstance(first.run_id, UUID)
    assert first.completed_actions == ()
    assert first.next_action is AgentAction.VALIDATE
    assert first.terminal_reason is None
    assert not first.is_terminal
    assert config.max_provider_calls == config.max_tokens == 0


@pytest.mark.parametrize("field", ["max_steps", "max_provider_calls", "max_tokens"])
@pytest.mark.parametrize("value", [-1, 1.5, "6", True, None, float("inf"), float("-inf"), float("nan")])
def test_invalid_integer_budgets_are_rejected(field, value):
    with pytest.raises(ValidationError):
        AgentRunConfig(**{field: value})


@pytest.mark.parametrize("value", [0, -1, "60", True, None, float("inf"), float("-inf"), float("nan")])
def test_invalid_or_nonfinite_elapsed_budget_is_rejected(value):
    with pytest.raises(ValidationError):
        AgentRunConfig(max_elapsed_seconds=value)


def test_zero_step_budget_is_invalid_but_short_budget_is_not_silently_raised():
    with pytest.raises(ValidationError):
        AgentRunConfig(max_steps=0)
    config = AgentRunConfig(max_steps=1, max_elapsed_seconds=0.001)
    state = plan_run(config)
    assert state.config == config
    assert len(state.plan.actions) == 6
    assert not state.is_terminal


@pytest.mark.parametrize("actions", [
    (), EXPECTED_ACTIONS[:-1], EXPECTED_ACTIONS[1:],
    tuple(reversed(EXPECTED_ACTIONS)),
    (*EXPECTED_ACTIONS[:2], "extract", *EXPECTED_ACTIONS[2:]),
    (*EXPECTED_ACTIONS[:3], "independent_review", "reconcile", "exception_queue"),
    (*EXPECTED_ACTIONS, "approve"),
    ("shell", *EXPECTED_ACTIONS[1:]),
    ("payment", *EXPECTED_ACTIONS[1:]),
    ("audit_append", *EXPECTED_ACTIONS[1:]),
])
def test_unknown_missing_duplicate_and_out_of_order_actions_are_rejected(actions):
    with pytest.raises(ValidationError):
        AgentPlan(actions=actions)


@pytest.mark.parametrize("model,extra", [
    (AgentPlan, {"decision": "APPROVED"}),
    (AgentPlan, {"arguments": {"capital_call_amount": "625000"}}),
    (AgentRunState, {"audit_event": {}}),
    (AgentRunState, {"financial_values": {}}),
    (AgentRunConfig, {"unbounded": True}),
])
def test_unknown_fields_cannot_extend_planner_authority(model, extra):
    with pytest.raises(ValidationError):
        model(**extra)


def test_injected_planner_output_is_revalidated_even_if_constructed_without_validation():
    class InvalidPlanner:
        def plan(self, config):
            return AgentPlan.model_construct(actions=(AgentAction.EXTRACT,))

    with pytest.raises(ValidationError):
        plan_run(planner=InvalidPlanner())
    invalid_config = AgentRunConfig.model_construct(max_elapsed_seconds=float("inf"))
    with pytest.raises(ValidationError):
        plan_run(invalid_config)


def test_state_round_trip_preserves_typed_config_plan_identity_and_progress():
    initial = plan_run(AgentRunConfig(max_provider_calls=3, max_tokens=1200))
    state = record_completed_action(initial, AgentAction.VALIDATE)
    restored = AgentRunState.model_validate_json(state.model_dump_json())
    assert restored == state
    assert isinstance(restored.config, AgentRunConfig)
    assert isinstance(restored.plan, AgentPlan)
    assert isinstance(restored.run_id, UUID)
    assert restored.completed_actions == (AgentAction.VALIDATE,)
    assert restored.next_action is AgentAction.EXTRACT
    assert initial.completed_actions == ()
    assert state.run_id == initial.run_id


def test_state_rejects_forged_progress_unknown_reason_and_invalid_identity():
    for payload in (
        {"completed_actions": ["extract"]},
        {"completed_actions": ["validate", "validate"]},
        {"completed_actions": [*EXPECTED_ACTIONS, "validate"]},
        {"terminal_reason": "APPROVED"},
        {"run_id": "not-a-uuid"},
    ):
        with pytest.raises(ValidationError):
            AgentRunState.model_validate(payload)


def test_transitions_reject_skips_repeats_unknown_actions_and_premature_success():
    initial = plan_run()
    for action in (AgentAction.EXTRACT, "approve"):
        with pytest.raises(ValueError):
            record_completed_action(initial, action)
    progressed = record_completed_action(initial, AgentAction.VALIDATE)
    with pytest.raises(ValueError):
        record_completed_action(progressed, AgentAction.VALIDATE)
    for reason in (AgentTerminalReason.COMPLETED, AgentTerminalReason.HUMAN_REVIEW_REQUIRED):
        with pytest.raises(ValidationError):
            stop_run(progressed, reason)
    assert initial.completed_actions == ()
    assert progressed.completed_actions == (AgentAction.VALIDATE,)


def test_full_progress_requires_explicit_executor_stop_and_never_means_approval():
    state = completed_state()
    assert state.next_action is None
    assert not state.is_terminal
    with pytest.raises(ValueError):
        record_completed_action(state, AgentAction.EXCEPTION_QUEUE)
    stopped = stop_run(state, AgentTerminalReason.COMPLETED)
    assert stopped.is_terminal
    assert stopped.terminal_reason is AgentTerminalReason.COMPLETED
    assert "decision" not in stopped.model_dump_json()


@pytest.mark.parametrize("reason", list(AgentTerminalReason))
def test_terminal_state_is_immutable_and_cannot_resume_or_change_reason(reason):
    active = completed_state() if reason in (
        AgentTerminalReason.COMPLETED, AgentTerminalReason.HUMAN_REVIEW_REQUIRED,
    ) else record_completed_action(plan_run(), AgentAction.VALIDATE)
    terminal = stop_run(active, reason)
    before = terminal.model_dump_json()
    assert AgentRunState.model_validate_json(before) == terminal
    assert terminal.next_action is None
    for target, field, value in (
        (terminal, "terminal_reason", None),
        (terminal, "completed_actions", ()),
        (terminal.config, "max_steps", 100),
        (terminal.plan, "actions", ()),
    ):
        with pytest.raises(ValidationError):
            setattr(target, field, value)
    with pytest.raises(ValueError, match="terminal"):
        record_completed_action(terminal, AgentAction.EXTRACT)
    with pytest.raises(ValueError, match="terminal"):
        stop_run(terminal, reason)
    assert terminal.model_dump_json() == before
    assert active.terminal_reason is None


def test_planning_neither_calls_tools_or_providers_nor_changes_financial_evidence(monkeypatch):
    from app import extraction, file_handling, normalization, reconciliation, review
    from app.sample_data import load_fund_record
    from app.storage import AuditStore

    root = Path(__file__).resolve().parents[1]
    record = load_fund_record(root / "data/fund_record.json")
    document = extraction.extract_document(
        root / "data/sample_documents/discrepancy_capital_call.txt", case_id=record.case_id
    )
    report = reconciliation.reconcile_document(record, document)
    findings = review.review_reconciliation(report)
    artifacts = (record, document, report, findings)
    before = tuple(value.model_dump_json() for value in artifacts)
    assert isinstance(record.capital_call_amount, Decimal)
    assert report.exceptions
    assert document.fields["capital_call_amount"].evidence

    def forbidden(*args, **kwargs):
        pytest.fail("planning must not dispatch tools, providers or human audit writes")

    monkeypatch.setattr(extraction, "extract_document", forbidden)
    monkeypatch.setattr(normalization, "normalize_monetary_value", forbidden)
    monkeypatch.setattr(normalization, "normalize_currency_code", forbidden)
    monkeypatch.setattr(reconciliation, "reconcile_document", forbidden)
    monkeypatch.setattr(review, "review_reconciliation", forbidden)
    monkeypatch.setattr(AuditStore, "append", forbidden)
    monkeypatch.setattr(AuditEvent, "__init__", forbidden)
    monkeypatch.setattr(request, "urlopen", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    # Ambient provider configuration must not change the offline planner.
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-unused-test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-unused-test-key")
    # The validation tool is not part of planning either.
    monkeypatch.setattr(file_handling, "validate_upload", forbidden)
    for _ in range(2):
        state = plan_run(AgentRunConfig(max_provider_calls=10, max_tokens=10000))
        assert state.plan.actions == AGENT_ACTION_ORDER
        assert state.completed_actions == ()
        assert state.terminal_reason is None
        assert not isinstance(state, AuditEvent)
    assert tuple(value.model_dump_json() for value in artifacts) == before


@pytest.fixture
def offline_execution(monkeypatch):
    from app.agent import run_document
    from app.storage import AuditStore

    def forbidden(*args, **kwargs):
        pytest.fail("agent execution must not call providers or write human decisions")

    monkeypatch.setattr(AuditStore, "append", forbidden)
    monkeypatch.setattr(AuditEvent, "__init__", forbidden)
    monkeypatch.setattr(request, "urlopen", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-unused-test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-unused-test-key")
    return run_document


def agent_case(name="matching_capital_call.txt"):
    from app.sample_data import load_fund_record
    root = Path(__file__).resolve().parents[1]
    return root / "data/sample_documents" / name, load_fund_record(root / "data/fund_record.json")


@pytest.mark.parametrize("suffix", ["txt", "pdf"])
@pytest.mark.parametrize("case", ["matching", "discrepancy"])
def test_execution_matches_canonical_clean_and_northstar_tools(offline_execution, case, suffix):
    from datetime import date
    from app import extraction, reconciliation, review
    from app.models import ReconciliationStatus

    path, record = agent_case(f"{case}_capital_call.{suffix}")
    before = record.model_dump_json()
    direct = extraction.extract_document(path, case_id=record.case_id)
    report = reconciliation.reconcile_document(record, direct)
    findings = review.review_reconciliation(report)
    result = offline_execution(path, record)
    assert result.document == direct
    assert result.report.model_dump(exclude={"generated_at"}) == report.model_dump(exclude={"generated_at"})
    assert result.review_report.model_dump(exclude={"generated_at": True, "findings": {"__all__": {"created_at"}}}) == findings.model_dump(exclude={"generated_at": True, "findings": {"__all__": {"created_at"}}})
    assert result.state.completed_actions == AGENT_ACTION_ORDER
    assert result.steps_attempted == 6
    assert result.provider_calls == result.tokens_used == 0
    assert record.model_dump_json() == before
    assert isinstance(result.document.value_for("capital_call_amount"), Decimal)
    assert isinstance(result.document.value_for("due_date"), date)
    assert all(item.source == path.name and item.page for item in result.document.fields.values())
    if case == "matching":
        assert result.state.terminal_reason is AgentTerminalReason.COMPLETED
        assert result.exception_queue == ()
        assert result.report.overall_status is ReconciliationStatus.PASS
    else:
        assert result.state.terminal_reason is AgentTerminalReason.HUMAN_REVIEW_REQUIRED
        assert {item.field for item in result.exception_queue} == {"capital_call_amount", "due_date"}
        amount = next(item for item in result.exception_queue if item.field == "capital_call_amount")
        assert amount.difference == Decimal("25000")
        assert result.review_report.finding_for("capital_call_amount").status is review.ReviewStatus.SUPPORTED
        assert amount.status is ReconciliationStatus.MISMATCH
    assert "decision" not in result.state.model_dump_json()


def test_execution_dispatches_tools_in_order_and_reuses_normalizers(offline_execution, monkeypatch):
    import app.agent as agent
    from app import extraction, file_handling, normalization, reconciliation, review
    calls = []
    for module, name, label in (
        (file_handling, "validate_upload", "validate"),
        (extraction, "extract_document", "extract"),
        (agent, "_inspect_normalization", "normalize"),
        (reconciliation, "reconcile_document", "reconcile"),
        (review, "review_reconciliation", "review"),
        (normalization, "normalize_monetary_value", "money"),
        (normalization, "normalize_currency_code", "currency"),
    ):
        original = getattr(module, name)
        def wrapped(*args, _original=original, _label=label, **kwargs):
            calls.append(_label)
            return _original(*args, **kwargs)
        monkeypatch.setattr(module, name, wrapped)
    path, record = agent_case()
    result = offline_execution(path, record, config=AgentRunConfig(max_provider_calls=3, max_tokens=500))
    assert calls == ["validate", "extract", "normalize", "money", "money", "currency",
                     "money", "reconcile", "money", "money", "money", "review"]
    assert result.state.terminal_reason is AgentTerminalReason.COMPLETED
    assert result.provider_calls == result.tokens_used == 0


@pytest.mark.parametrize("steps", range(1, 7))
def test_step_limit_is_checked_before_each_dispatch(offline_execution, monkeypatch, steps):
    import app.agent as agent
    path, record = agent_case()
    executed = []
    original = agent.record_completed_action
    def recorded(state, action):
        executed.append(action)
        return original(state, action)
    monkeypatch.setattr(agent, "record_completed_action", recorded)
    result = offline_execution(path, record, config=AgentRunConfig(max_steps=steps))
    assert result.steps_attempted == steps
    assert result.state.completed_actions == tuple(executed) == AGENT_ACTION_ORDER[:steps]
    assert result.state.terminal_reason is (AgentTerminalReason.COMPLETED if steps == 6 else AgentTerminalReason.STEP_LIMIT)
    assert (result.document is not None) == (steps >= 2)
    assert (result.report is not None) == (steps >= 4)
    assert (result.review_report is not None) == (steps >= 5)


@pytest.mark.parametrize("name,content", [
    ("empty.txt", b""), ("broken.txt", b"\xff"), ("broken.pdf", b"%PDF-1.7 broken"),
    ("notice.xlsx", b"not a notice"), ("notice.csv", b"not a notice"),
])
def test_malformed_input_stops_before_extraction(offline_execution, monkeypatch, tmp_path, name, content):
    from app import extraction
    path = tmp_path / name
    path.write_bytes(content)
    _, record = agent_case()
    def forbidden(*args, **kwargs):
        pytest.fail("invalid input reached extraction")
    monkeypatch.setattr(extraction, "extract_document", forbidden)
    result = offline_execution(path, record)
    assert result.state.terminal_reason is AgentTerminalReason.INVALID_INPUT
    assert result.state.completed_actions == ()
    assert result.steps_attempted == 1
    assert result.document is None and result.report is None
    assert result.error_code is not None


def test_missing_file_and_oversized_input_stop_safely(offline_execution, monkeypatch, tmp_path):
    from app import file_handling
    from app.errors import WorkflowErrorCode
    _, record = agent_case()
    missing = offline_execution(tmp_path / "missing.txt", record)
    assert missing.state.terminal_reason is AgentTerminalReason.INVALID_INPUT
    monkeypatch.setattr(file_handling, "MAX_UPLOAD_BYTES", 20)
    path = tmp_path / "large.txt"
    path.write_bytes(b"x" * 100)
    # The reader and validator use the same bound, including for custom limits.
    result = offline_execution(path, record)
    assert result.state.terminal_reason is AgentTerminalReason.INVALID_INPUT
    assert result.error_code is WorkflowErrorCode.FILE_TOO_LARGE


@pytest.mark.parametrize("record", [None, {}, "infer from the notice"])
def test_execution_requires_explicit_typed_record(offline_execution, record):
    path, _ = agent_case()
    result = offline_execution(path, record)
    assert result.state.terminal_reason is AgentTerminalReason.INVALID_INPUT
    assert result.document is None


def test_conflicting_amounts_preserve_abstention_and_evidence(offline_execution, tmp_path):
    from app import extraction, reconciliation
    from app.models import ReconciliationStatus
    path, record = agent_case()
    conflict = tmp_path / "conflicting amounts.txt"
    conflict.write_text(path.read_text() + "\nCapital Call Amount: GBP 650,000\n")
    direct = extraction.extract_document(conflict, case_id=record.case_id)
    result = offline_execution(conflict, record)
    assert result.document == direct
    field = result.document.fields["capital_call_amount"]
    assert field.value is None and field.abstention_reason
    assert field.source == conflict.name and field.evidence and field.page == 1
    assert "capital_call_amount" in result.normalization_issues
    assert result.report.model_dump(exclude={"generated_at"}) == reconciliation.reconcile_document(record, direct).model_dump(exclude={"generated_at"})
    assert result.state.terminal_reason is AgentTerminalReason.HUMAN_REVIEW_REQUIRED
    item = next(i for i in result.exception_queue if i.field == "capital_call_amount")
    assert item.status is ReconciliationStatus.REVIEW and item.difference is None


def test_reviewer_only_escalation_is_queued_without_changing_controls(offline_execution, monkeypatch):
    from app import extraction, review
    from app.models import ReconciliationStatus
    path, record = agent_case()
    document = extraction.extract_document(path, case_id=record.case_id)
    document.fields["capital_call_amount"].evidence = "Unclear scanned amount"
    before = document.model_dump_json()
    monkeypatch.setattr(extraction, "extract_document", lambda *args, **kwargs: document)
    result = offline_execution(path, record)
    assert result.report.overall_status is ReconciliationStatus.PASS
    assert result.report.exceptions == []
    assert result.state.terminal_reason is AgentTerminalReason.HUMAN_REVIEW_REQUIRED
    assert [i.field for i in result.exception_queue] == ["capital_call_amount"]
    finding = result.review_report.finding_for("capital_call_amount")
    assert finding.status is review.ReviewStatus.INSUFFICIENT_EVIDENCE
    assert finding.requires_human_review
    assert document.model_dump_json() == before
    assert result.exception_queue[0].status is ReconciliationStatus.PASS


def test_unsupported_normalization_preserves_source_for_canonical_review(offline_execution, monkeypatch):
    from app import extraction
    from app.models import ReconciliationStatus
    path, record = agent_case()
    document = extraction.extract_document(path, case_id=record.case_id)
    document.fields["capital_call_amount"].value = "10%"
    monkeypatch.setattr(extraction, "extract_document", lambda *args, **kwargs: document)
    result = offline_execution(path, record)
    assert result.document.value_for("capital_call_amount") == "10%"
    assert result.normalization_issues == ("capital_call_amount",)
    assert next(i for i in result.exception_queue if i.field == "capital_call_amount").status is ReconciliationStatus.REVIEW


@pytest.mark.parametrize("action", ["approve", "audit_append", "shell"])
def test_invalid_planner_cannot_dispatch_or_append_human_decisions(offline_execution, monkeypatch, action):
    from app import file_handling
    class UnsafePlanner:
        def plan(self, config):
            return AgentPlan.model_construct(actions=(*AGENT_ACTION_ORDER, action))
    def forbidden(*args, **kwargs):
        pytest.fail("invalid plan must stop before any tool")
    monkeypatch.setattr(file_handling, "validate_upload", forbidden)
    path, record = agent_case()
    result = offline_execution(path, record, planner=UnsafePlanner())
    assert result.state.terminal_reason is AgentTerminalReason.INVALID_PLAN
    assert result.steps_attempted == 0 and result.state.completed_actions == ()
    assert result.document is None


def test_failed_dispatch_consumes_step_and_preserves_completed_evidence(offline_execution, monkeypatch):
    from app import reconciliation
    path, record = agent_case()
    def fail(*args, **kwargs):
        raise RuntimeError("private error body sentinel")
    monkeypatch.setattr(reconciliation, "reconcile_document", fail)
    result = offline_execution(path, record)
    assert result.state.terminal_reason is AgentTerminalReason.TOOL_FAILURE
    assert result.steps_attempted == 4
    assert result.state.completed_actions == AGENT_ACTION_ORDER[:3]
    assert result.document.value_for("capital_call_amount") == Decimal("625000")
    assert result.report is None and result.exception_queue == ()
    assert "private error body sentinel" not in repr(result)


def test_extraction_uses_validated_snapshot_even_if_source_changes(offline_execution, monkeypatch, tmp_path):
    from app import file_handling
    source, record = agent_case()
    path = tmp_path / "notice.txt"
    path.write_bytes(source.read_bytes())
    original = file_handling.validate_upload
    def validate_then_change(*args, **kwargs):
        validated = original(*args, **kwargs)
        path.write_bytes(b"changed after validation")
        return validated
    monkeypatch.setattr(file_handling, "validate_upload", validate_then_change)
    result = offline_execution(path, record)
    assert result.state.terminal_reason is AgentTerminalReason.COMPLETED
    assert result.document.value_for("capital_call_amount") == Decimal("625000")
    assert all(f.source == path.name for f in result.document.fields.values())


def test_snapshot_extraction_does_not_read_unvalidated_pdf_sidecar(offline_execution, monkeypatch, tmp_path):
    from app import extraction
    from pypdf import PdfWriter
    source, record = agent_case()
    path = tmp_path / "blank.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    with path.open("wb") as output:
        writer.write(output)
    path.with_suffix(".txt").write_bytes(source.read_bytes())
    result = offline_execution(path, record)
    assert result.state.terminal_reason is AgentTerminalReason.HUMAN_REVIEW_REQUIRED
    assert result.document.fields == {}
    assert result.document.source_document == path.name
    with pytest.raises(ValueError, match="deterministic"):
        extraction.extract_document(path, content=path.read_bytes(), extractor=extraction.DeterministicExtractor())


def test_cooperative_deadline_stops_before_next_dispatch(offline_execution, monkeypatch):
    import app.agent as agent
    times = iter([0.0, 0.0, 2.0])
    monkeypatch.setattr(agent, "monotonic", lambda: next(times))
    path, record = agent_case()
    result = offline_execution(path, record, config=AgentRunConfig(max_elapsed_seconds=1))
    assert result.state.terminal_reason is AgentTerminalReason.DEADLINE_EXCEEDED
    assert result.steps_attempted == 1
    assert result.state.completed_actions == (AgentAction.VALIDATE,)
    assert result.document is None


def read_agent_trace(path):
    import json
    from app.observability import AgentEvent
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for row in rows:
        AgentEvent.model_validate(row)
    return rows


def assert_trace_identity(rows, result):
    assert {row["request_id"] for row in rows} == {str(result.state.run_id)}
    assert [row["sequence"] for row in rows] == list(range(1, len(rows) + 1))
    assert [row["elapsed_ms"] for row in rows] == sorted(row["elapsed_ms"] for row in rows)
    assert all(row["provider_calls"] == row["tokens_used"] == 0 for row in rows)
    assert all(row["limits"] == result.state.config.model_dump() for row in rows)


@pytest.mark.parametrize("case,reason", [("matching", "completed"), ("discrepancy", "human_review_required")])
def test_complete_ordered_agent_trace_and_append_preservation(offline_execution, tmp_path, case, reason):
    path, record = agent_case(f"{case}_capital_call.txt")
    trace = tmp_path / "trace.jsonl"
    first = offline_execution(path, record, trace_path=trace)
    original = trace.read_bytes()
    second = offline_execution(path, record, trace_path=trace)
    assert trace.read_bytes().startswith(original)
    rows = read_agent_trace(trace)
    assert len(rows) == 28
    for result, run_rows in ((first, rows[:14]), (second, rows[14:])):
        assert_trace_identity(run_rows, result)
        assert run_rows[0]["event"] == "plan_selected"
        assert run_rows[0]["plan"]["actions"] == [action.value for action in AGENT_ACTION_ORDER]
        for step, action in enumerate(AGENT_ACTION_ORDER, 1):
            dispatch, success = run_rows[step * 2 - 1:step * 2 + 1]
            assert [dispatch["event"], success["event"]] == ["dispatch", "success"]
            for row in (dispatch, success):
                assert row["action"] == action.value
                assert row["attempt"] == 1 and row["steps_attempted"] == step
        assert run_rows[-1]["event"] == "terminal_stop"
        assert run_rows[-1]["reason_code"] == reason
        assert run_rows[-1]["steps_attempted"] == 6
    assert first.state.run_id != second.state.run_id
    assert path.name.encode() not in original
    assert record.investor_name.encode() not in original
    assert b"625000" not in original


def test_failed_tool_trace_retains_evidence_without_error_bodies(offline_execution, tmp_path, monkeypatch):
    from app import reconciliation
    source, record = agent_case()
    path = tmp_path / "EVIDENCE_FILENAME_SENTINEL.txt"
    path.write_bytes(source.read_bytes() + b"\nEVIDENCE_BODY_SENTINEL\n")
    def fail(*args, **kwargs):
        raise RuntimeError("ERROR_BODY_SENTINEL")
    monkeypatch.setattr(reconciliation, "reconcile_document", fail)
    trace = tmp_path / "trace.jsonl"
    result = offline_execution(path, record, trace_path=trace)
    rows = read_agent_trace(trace)
    assert_trace_identity(rows, result)
    assert [row["event"] for row in rows] == ["plan_selected"] + ["dispatch", "success"] * 3 + ["dispatch", "failure", "terminal_stop"]
    assert rows[-2]["action"] == "reconcile" and rows[-2]["attempt"] == 1
    assert rows[-2]["reason_code"] == rows[-1]["reason_code"] == "tool_failure"
    assert rows[-2]["error_code"] == rows[-1]["error_code"] == "internal_error"
    assert result.document.value_for("capital_call_amount") == Decimal("625000")
    assert all(marker not in trace.read_text() for marker in ("EVIDENCE_FILENAME_SENTINEL", "EVIDENCE_BODY_SENTINEL", "ERROR_BODY_SENTINEL"))


def test_rejected_action_trace_does_not_echo_proposal(offline_execution, tmp_path):
    class UnsafePlanner:
        def plan(self, config):
            return AgentPlan.model_construct(actions=("PROPOSAL_SECRET_SENTINEL",))
    path, record = agent_case()
    trace = tmp_path / "trace.jsonl"
    result = offline_execution(path, record, planner=UnsafePlanner(), trace_path=trace)
    rows = read_agent_trace(trace)
    assert_trace_identity(rows, result)
    assert [row["event"] for row in rows] == ["failure", "terminal_stop"]
    assert all(row["reason_code"] == "invalid_plan" and row["action"] is None and row["steps_attempted"] == 0 for row in rows)
    assert "PROPOSAL_SECRET_SENTINEL" not in trace.read_text()


@pytest.mark.parametrize("fail_at", [1, 2, 3, 6, 9, 14])
def test_trace_write_failure_stops_without_claiming_success(offline_execution, tmp_path, monkeypatch, fail_at):
    from app.observability import JsonlAgentTraceSink
    from app.errors import WorkflowErrorCode
    original = JsonlAgentTraceSink.append
    calls = []
    def append(self, event):
        calls.append(event)
        if len(calls) == fail_at:
            raise OSError("TRACE_ERROR_BODY_SENTINEL")
        original(self, event)
    monkeypatch.setattr(JsonlAgentTraceSink, "append", append)
    path, record = agent_case()
    trace = tmp_path / "trace.jsonl"
    result = offline_execution(path, record, trace_path=trace)
    assert result.state.terminal_reason is AgentTerminalReason.TRACE_FAILURE
    assert result.error_code is WorkflowErrorCode.TRACE_WRITE_FAILED
    assert len(calls) == fail_at  # no follow-up tool/terminal trace after failure
    assert result.steps_attempted == len(result.state.completed_actions)
    completed = 6 if fail_at == 14 else (fail_at - 1) // 2
    assert len(result.state.completed_actions) == completed
    assert (result.document is not None) == (completed >= 2)
    assert (result.report is not None) == (completed >= 4)
    if trace.exists():
        rows = read_agent_trace(trace)
        assert len(rows) == fail_at - 1
        assert all(row["event"] != "terminal_stop" for row in rows)
        assert "TRACE_ERROR_BODY_SENTINEL" not in trace.read_text()
    assert "TRACE_ERROR_BODY_SENTINEL" not in repr(result)


def test_step_limit_trace_records_terminal_stop_without_extra_dispatch(offline_execution, tmp_path):
    path, record = agent_case()
    trace = tmp_path / "trace.jsonl"
    result = offline_execution(path, record, config=AgentRunConfig(max_steps=2), trace_path=trace)
    rows = read_agent_trace(trace)
    assert_trace_identity(rows, result)
    assert [row["event"] for row in rows] == ["plan_selected", "dispatch", "success", "dispatch", "success", "terminal_stop"]
    assert rows[-1]["reason_code"] == "step_limit"
    assert rows[-1]["steps_attempted"] == 2


def test_unwritable_trace_destination_prevents_tools(offline_execution, tmp_path, monkeypatch):
    from app import file_handling
    from app.errors import WorkflowErrorCode
    def forbidden(*args, **kwargs):
        pytest.fail("no tool can start without a durable plan trace")
    monkeypatch.setattr(file_handling, "validate_upload", forbidden)
    path, record = agent_case()
    result = offline_execution(path, record, trace_path=tmp_path)
    assert result.state.terminal_reason is AgentTerminalReason.TRACE_FAILURE
    assert result.error_code is WorkflowErrorCode.TRACE_WRITE_FAILED
    assert result.steps_attempted == 0 and result.document is None


def test_invalid_input_has_complete_safe_failure_trace(offline_execution, tmp_path):
    _, record = agent_case()
    path = tmp_path / "PRIVATE_FILENAME_SENTINEL.txt"
    path.write_bytes(b"\xff")
    trace = tmp_path / "trace.jsonl"
    result = offline_execution(path, record, trace_path=trace)
    rows = read_agent_trace(trace)
    assert_trace_identity(rows, result)
    assert [row["event"] for row in rows] == ["plan_selected", "dispatch", "failure", "terminal_stop"]
    assert rows[-2]["action"] == "validate"
    assert rows[-1]["reason_code"] == "invalid_input"
    assert rows[-1]["error_code"] == "malformed_text"
    assert "PRIVATE_FILENAME_SENTINEL" not in trace.read_text()
