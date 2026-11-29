from __future__ import annotations

import json
import logging
from uuid import uuid4

import pytest

from app.errors import WorkflowError, WorkflowErrorCode, WorkflowStage
from app.observability import log_workflow_event, observe_workflow_stage


def _messages(caplog, logger_name):
    return [record.getMessage() for record in caplog.records if record.name == logger_name]


def test_observed_stage_emits_whitelisted_success_event(caplog, monkeypatch):
    logger_name = "test.fundops.success"
    logger = logging.getLogger(logger_name)
    caplog.set_level(logging.INFO, logger=logger_name)
    ticks = iter((10.0, 10.125))
    monkeypatch.setattr("app.observability.time.perf_counter", lambda: next(ticks))
    request_id = str(uuid4())

    with observe_workflow_stage(
        request_id,
        WorkflowStage.RECONCILIATION,
        logger=logger,
    ):
        pass

    payload = json.loads(_messages(caplog, logger_name)[-1])
    assert payload["request_id"] == request_id
    assert payload["workflow_stage"] == "reconciliation"
    assert payload["duration_ms"] == 125.0
    assert payload["success"] is True
    assert payload["outcome"] == "success"
    assert "error_code" not in payload
    assert set(payload) == {
        "timestamp",
        "event",
        "request_id",
        "workflow_stage",
        "duration_ms",
        "success",
        "outcome",
    }


def test_observed_stage_logs_failure_without_exception_or_secret(caplog, monkeypatch):
    logger_name = "test.fundops.failure"
    logger = logging.getLogger(logger_name)
    caplog.set_level(logging.ERROR, logger=logger_name)
    ticks = iter((20.0, 20.050))
    monkeypatch.setattr("app.observability.time.perf_counter", lambda: next(ticks))
    request_id = str(uuid4())
    secret = "OPENAI_API_KEY=sk-private full source document"

    with pytest.raises(RuntimeError, match="sk-private"):
        with observe_workflow_stage(
            request_id,
            WorkflowStage.AI_EXTRACTION,
            logger=logger,
        ):
            raise RuntimeError(secret)

    serialized = _messages(caplog, logger_name)[-1]
    payload = json.loads(serialized)
    assert payload["request_id"] == request_id
    assert payload["workflow_stage"] == "ai_extraction"
    assert payload["duration_ms"] == 50.0
    assert payload["success"] is False
    assert payload["outcome"] == "failure"
    assert payload["error_code"] == "internal_error"
    assert secret not in serialized
    assert "sk-private" not in serialized


def test_known_failure_logs_only_stable_error_code(caplog, monkeypatch):
    logger_name = "test.fundops.known_failure"
    logger = logging.getLogger(logger_name)
    caplog.set_level(logging.ERROR, logger=logger_name)
    ticks = iter((30.0, 30.001))
    monkeypatch.setattr("app.observability.time.perf_counter", lambda: next(ticks))
    request_id = str(uuid4())

    with pytest.raises(WorkflowError):
        with observe_workflow_stage(
            request_id,
            WorkflowStage.PDF_PARSING,
            logger=logger,
        ):
            raise WorkflowError(
                WorkflowErrorCode.MALFORMED_PDF,
                request_id=request_id,
                stage=WorkflowStage.PDF_PARSING,
            )

    payload = json.loads(_messages(caplog, logger_name)[-1])
    assert payload["error_code"] == "malformed_pdf"
    assert payload["duration_ms"] == 1.0


def test_direct_log_call_rejects_unstructured_values():
    request_id = str(uuid4())

    with pytest.raises(ValueError, match="known workflow stage"):
        log_workflow_event(
            request_id=request_id,
            workflow_stage="source document text",
            duration_ms=1,
            success=True,
        )

    with pytest.raises(ValueError, match="known workflow error code"):
        log_workflow_event(
            request_id=request_id,
            workflow_stage=WorkflowStage.REQUEST,
            duration_ms=1,
            success=False,
            error_code="provider said API key sk-secret",
        )


def test_independent_review_stage_uses_the_same_closed_log_contract(caplog):
    logger_name = "test.fundops.independent_review"
    logger = logging.getLogger(logger_name)
    caplog.set_level(logging.INFO, logger=logger_name)
    request_id = str(uuid4())

    with observe_workflow_stage(
        request_id,
        WorkflowStage.INDEPENDENT_REVIEW,
        logger=logger,
    ):
        pass

    payload = json.loads(_messages(caplog, logger_name)[-1])
    assert payload["request_id"] == request_id
    assert payload["workflow_stage"] == "independent_review"
    assert payload["success"] is True
    assert set(payload) == {
        "timestamp",
        "event",
        "request_id",
        "workflow_stage",
        "duration_ms",
        "success",
        "outcome",
    }


def _agent_event(**updates):
    from app.models import AgentPlan, AgentRunConfig
    from app.observability import AgentEvent
    payload = dict(
        request_id=uuid4(), sequence=1, event="plan_selected", plan=AgentPlan(),
        elapsed_ms=0.0, steps_attempted=0, provider_calls=0, tokens_used=0,
        limits=AgentRunConfig(),
    )
    payload.update(updates)
    return AgentEvent(**payload)


@pytest.mark.parametrize("updates", [
    {"metadata": {"evidence": "EVIDENCE_SENTINEL"}},
    {"filename": "EVIDENCE_SENTINEL.txt"}, {"message": "ERROR_BODY_SENTINEL"},
    {"request_id": "EVIDENCE_SENTINEL"}, {"event": "EVIDENCE_SENTINEL"},
    {"action": "approve"}, {"reason_code": "ERROR_BODY_SENTINEL"},
    {"error_code": "ERROR_BODY_SENTINEL"}, {"sequence": True},
    {"sequence": 0}, {"attempt": "1"}, {"elapsed_ms": float("nan")},
    {"elapsed_ms": float("inf")}, {"elapsed_ms": -1.0},
    {"steps_attempted": -1}, {"provider_calls": 1}, {"tokens_used": 1},
    {"limits": {"metadata": "EVIDENCE_SENTINEL"}},
    {"plan": {"actions": ["approve"]}},
    {"event": "dispatch", "plan": None},
    {"event": "success", "plan": None, "action": "extract", "attempt": 0},
    {"event": "terminal_stop", "plan": None},
    {"event": "failure", "plan": None, "reason_code": "completed"},
    {"event": "terminal_stop", "plan": None, "reason_code": "completed", "error_code": "internal_error"},
])
def test_agent_schema_rejects_unstructured_or_incoherent_events(updates):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        _agent_event(**updates)


def test_agent_sink_appends_exact_validated_lines(tmp_path):
    from app.observability import AgentEvent, JsonlAgentTraceSink
    path = tmp_path / "nested" / "agent.jsonl"
    sink = JsonlAgentTraceSink(path)
    first = _agent_event()
    sink.append(first)
    before = path.read_bytes()
    second = _agent_event()
    sink.append(second)
    assert path.read_bytes() == before + (second.model_dump_json() + "\n").encode()
    assert [AgentEvent.model_validate_json(line) for line in path.read_text().splitlines()] == [first, second]
    assert set(json.loads(before)) == {
        "request_id", "sequence", "event", "action", "attempt", "plan",
        "reason_code", "error_code", "elapsed_ms", "steps_attempted",
        "provider_calls", "tokens_used", "limits",
    }


def test_agent_sink_revalidates_forged_nested_models_before_writing(tmp_path):
    from app.models import AgentPlan
    from app.observability import JsonlAgentTraceSink
    from pydantic import ValidationError
    path = tmp_path / "agent.jsonl"
    bad = _agent_event().model_copy(update={"plan": AgentPlan.model_construct(actions=("EVIDENCE_SENTINEL",))})
    with pytest.raises(ValidationError):
        JsonlAgentTraceSink(path).append(bad)
    assert not path.exists()


def test_agent_sink_preserves_torn_tail_and_sanitizes_io_errors(tmp_path):
    from app.errors import AgentTraceError, WorkflowErrorCode
    from app.observability import JsonlAgentTraceSink
    path = tmp_path / "ERROR_BODY_SENTINEL.jsonl"
    original = b'{"interrupted":'
    path.write_bytes(original)
    for destination in (path, tmp_path):
        with pytest.raises(AgentTraceError) as caught:
            JsonlAgentTraceSink(destination).append(_agent_event())
        assert caught.value.code is WorkflowErrorCode.TRACE_WRITE_FAILED
        assert "ERROR_BODY_SENTINEL" not in str(caught.value)
        assert str(tmp_path) not in str(caught.value)
    assert path.read_bytes() == original


def test_agent_sink_fsync_failure_is_not_success(tmp_path, monkeypatch):
    from app.errors import AgentTraceError
    from app.observability import JsonlAgentTraceSink
    def fail(fd):
        raise OSError("ERROR_BODY_SENTINEL")
    monkeypatch.setattr("app.observability.os.fsync", fail)
    with pytest.raises(AgentTraceError) as caught:
        JsonlAgentTraceSink(tmp_path / "trace.jsonl").append(_agent_event())
    assert "ERROR_BODY_SENTINEL" not in str(caught.value)
