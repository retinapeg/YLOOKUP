"""Strict workflow telemetry and append-only local agent traces.

Only a fixed schema is accepted.  In particular there is no free-form metadata
or exception-message field, which prevents uploaded document text, prompts,
credentials, and provider response bodies from being logged accidentally.
"""

from __future__ import annotations

import json
import logging
import math
import os
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Dict, Iterator, Optional, Union
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .models import AgentAction, AgentPlan, AgentRunConfig, AgentTerminalReason

from .errors import (
    AgentTraceError,
    WorkflowError,
    WorkflowErrorCode,
    WorkflowStage,
    validate_request_id,
    validate_stage,
)


class AgentEventKind(str, Enum):
    PLAN_SELECTED = "plan_selected"
    DISPATCH = "dispatch"
    SUCCESS = "success"
    FAILURE = "failure"
    TERMINAL_STOP = "terminal_stop"


class AgentEvent(BaseModel):
    """Closed control telemetry; evidence and exception bodies have no field."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    request_id: UUID
    sequence: int = Field(strict=True, ge=1)
    event: AgentEventKind
    action: Optional[AgentAction] = None
    attempt: int = Field(default=0, strict=True, ge=0)
    plan: Optional[AgentPlan] = None
    reason_code: Optional[AgentTerminalReason] = None
    error_code: Optional[WorkflowErrorCode] = None
    elapsed_ms: float = Field(strict=True, ge=0, allow_inf_nan=False)
    steps_attempted: int = Field(strict=True, ge=0)
    provider_calls: int = Field(strict=True, ge=0)
    tokens_used: int = Field(strict=True, ge=0)
    limits: AgentRunConfig

    @model_validator(mode="after")
    def coherent_event(self) -> "AgentEvent":
        if (self.action is None) != (self.attempt == 0):
            raise ValueError("only action events have positive attempt counters")
        if self.attempt > self.steps_attempted:
            raise ValueError("attempt cannot exceed total attempted steps")
        if (self.event is AgentEventKind.PLAN_SELECTED) != (self.plan is not None):
            raise ValueError("only plan selection carries a validated plan")
        if self.event in (AgentEventKind.DISPATCH, AgentEventKind.SUCCESS):
            if self.action is None or self.reason_code is not None or self.error_code is not None:
                raise ValueError("dispatch and success require only an action")
        elif self.event is AgentEventKind.FAILURE:
            if self.reason_code not in (
                AgentTerminalReason.INVALID_PLAN, AgentTerminalReason.INVALID_INPUT,
                AgentTerminalReason.TOOL_FAILURE,
            ):
                raise ValueError("failure requires a safe failure reason")
            if self.reason_code is AgentTerminalReason.INVALID_PLAN:
                if self.action is not None:
                    raise ValueError("rejected proposals cannot supply an action")
            elif self.action is None or self.error_code is None:
                raise ValueError("tool failures require an action and safe error code")
        else:
            if self.action is not None:
                raise ValueError("plan and terminal events do not dispatch actions")
            if self.event is AgentEventKind.TERMINAL_STOP:
                if self.reason_code is None:
                    raise ValueError("terminal events require a stop reason")
            elif self.reason_code is not None or self.error_code is not None:
                raise ValueError("plan selection cannot carry a failure")
        if self.reason_code in (
            AgentTerminalReason.COMPLETED, AgentTerminalReason.HUMAN_REVIEW_REQUIRED,
        ) and self.error_code is not None:
            raise ValueError("completed controls cannot carry an error")
        if (self.steps_attempted > self.limits.max_steps
                or self.provider_calls > self.limits.max_provider_calls
                or self.tokens_used > self.limits.max_tokens):
            raise ValueError("resource counters cannot exceed declared limits")
        return self


DEFAULT_AGENT_TRACE_PATH = Path(__file__).resolve().parents[1] / "data" / "agent_traces.jsonl"


class JsonlAgentTraceSink:
    """Local append-only trace, separate from human audit storage.

    Each validated line is flushed and fsynced before returning. This is a
    single-process local sink, not a transactional or tamper-proof ledger. A
    torn final line is left intact and blocks further appends for inspection.
    """

    def __init__(self, path: str | Path = DEFAULT_AGENT_TRACE_PATH) -> None:
        self.path = Path(path)

    def append(self, event: AgentEvent) -> None:
        # Revalidate serialized data, including nested bypass-constructed models.
        safe = AgentEvent.model_validate(event.model_dump(warnings=False))
        line = (safe.model_dump_json() + "\n").encode("utf-8")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a+b") as output:
                if output.seek(0, os.SEEK_END):
                    output.seek(-1, os.SEEK_END)
                    if output.read(1) != b"\n":
                        raise AgentTraceError()
                if output.write(line) != len(line):
                    raise AgentTraceError()
                output.flush()
                os.fsync(output.fileno())
        except Exception:
            raise AgentTraceError() from None


LOGGER_NAME = "fundops.workflow"
LOGGER = logging.getLogger(LOGGER_NAME)


def _configure_default_logger() -> None:
    """Install one message-only stdout handler without touching root logging."""

    if any(getattr(handler, "_fundops_json_handler", False) for handler in LOGGER.handlers):
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler._fundops_json_handler = True  # type: ignore[attr-defined]
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False


_configure_default_logger()


def new_request_id() -> str:
    """Create an opaque correlation ID for one user-triggered workflow."""

    return str(uuid4())


def _duration(value: float) -> float:
    if isinstance(value, bool):
        raise ValueError("duration_ms must be a non-negative finite number")
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("duration_ms must be a non-negative finite number") from exc
    if numeric < 0 or not math.isfinite(numeric):
        raise ValueError("duration_ms must be a non-negative finite number")
    return round(numeric, 3)


def _error_code(
    value: Optional[Union[WorkflowErrorCode, str]],
) -> Optional[WorkflowErrorCode]:
    if value is None:
        return None
    try:
        return value if isinstance(value, WorkflowErrorCode) else WorkflowErrorCode(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("error_code must be a known workflow error code") from exc


def log_workflow_event(
    *,
    request_id: str,
    workflow_stage: Union[WorkflowStage, str],
    duration_ms: float,
    success: bool,
    error_code: Optional[Union[WorkflowErrorCode, str]] = None,
    logger: Optional[logging.Logger] = None,
) -> Dict[str, object]:
    """Emit one JSON event and return the exact whitelisted payload.

    The intentionally narrow signature is the redaction boundary: document
    content, filenames, prompts, exceptions, environment variables, and secrets
    cannot be supplied as log metadata.
    """

    if not isinstance(success, bool):
        raise ValueError("success must be a boolean")
    safe_request_id = validate_request_id(request_id)
    safe_stage = validate_stage(workflow_stage)
    safe_error_code = _error_code(error_code)
    if success and safe_error_code is not None:
        raise ValueError("successful events cannot include an error_code")
    if not success and safe_error_code is None:
        safe_error_code = WorkflowErrorCode.INTERNAL_ERROR

    payload: Dict[str, object] = {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "event": "workflow_stage_completed",
        "request_id": safe_request_id,
        "workflow_stage": safe_stage.value,
        "duration_ms": _duration(duration_ms),
        "success": success,
        "outcome": "success" if success else "failure",
    }
    if safe_error_code is not None:
        payload["error_code"] = safe_error_code.value

    target = logger or LOGGER
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    if success:
        target.info(serialized)
    else:
        target.error(serialized)
    return payload


@contextmanager
def observe_workflow_stage(
    request_id: str,
    workflow_stage: Union[WorkflowStage, str],
    *,
    logger: Optional[logging.Logger] = None,
) -> Iterator[None]:
    """Measure a stage and emit a success or sanitized failure event."""

    safe_request_id = validate_request_id(request_id)
    safe_stage = validate_stage(workflow_stage)
    started = time.perf_counter()
    try:
        yield
    except Exception as exc:
        code = (
            exc.code
            if isinstance(exc, WorkflowError)
            else WorkflowErrorCode.INTERNAL_ERROR
        )
        log_workflow_event(
            request_id=safe_request_id,
            workflow_stage=safe_stage,
            duration_ms=(time.perf_counter() - started) * 1000,
            success=False,
            error_code=code,
            logger=logger,
        )
        raise
    else:
        log_workflow_event(
            request_id=safe_request_id,
            workflow_stage=safe_stage,
            duration_ms=(time.perf_counter() - started) * 1000,
            success=True,
            logger=logger,
        )
