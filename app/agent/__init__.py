"""Offline planning and sequential dispatch of canonical workflow tools.

Financial interpretation, arithmetic and review remain in their owners. This
module never selects a model provider or writes a human decision.
"""

from __future__ import annotations

from typing import Optional, Protocol
from pathlib import Path
from time import monotonic, perf_counter
from dataclasses import dataclass

from app import extraction, file_handling, normalization, reconciliation, review
from app.errors import WorkflowError, WorkflowErrorCode, WorkflowStage
from app.observability import (
    AgentEvent, AgentEventKind, DEFAULT_AGENT_TRACE_PATH, JsonlAgentTraceSink,
)

from app.models import (
    AgentAction,
    AgentPlan,
    AgentRunConfig,
    AgentRunState,
    AgentTerminalReason,
    ExtractedDocument,
    FundRecord,
    ReconciliationItem,
    ReconciliationReport,
)


class Planner(Protocol):
    """Propose actions only; no access to documents, reports or audit storage."""

    def plan(self, config: AgentRunConfig) -> AgentPlan:
        ...


class DeterministicPlanner:
    """Offline fake: the same six legal actions for every valid configuration."""

    def plan(self, config: AgentRunConfig) -> AgentPlan:
        return AgentPlan()


def plan_run(
    config: Optional[AgentRunConfig] = None,
    *,
    planner: Optional[Planner] = None,
) -> AgentRunState:
    """Validate a proposal and create an unexecuted run with its own identity."""

    selected_config = AgentRunConfig.model_validate(
        (config if config is not None else AgentRunConfig()).model_dump()
    )
    proposal = (planner if planner is not None else DeterministicPlanner()).plan(
        selected_config
    )
    # Validate even instances supplied by an injected planner: Pydantic's
    # model_construct/model_copy can otherwise bypass normal validation.
    plan = AgentPlan.model_validate(proposal.model_dump(warnings=False))
    return AgentRunState(config=selected_config, plan=plan)


def record_completed_action(state: AgentRunState, action: AgentAction) -> AgentRunState:
    """Record a future executor's success, preserving the previous snapshot.

    Calling this does not execute a tool. Dispatch and resource accounting are
    separate responsibilities of the executor, not of the planner.
    """

    if state.is_terminal:
        raise ValueError("terminal runs cannot advance")
    action = AgentAction(action)
    if action is not state.next_action:
        raise ValueError("action is not the next legal workflow action")
    data = state.model_dump()
    data["completed_actions"] = (*state.completed_actions, action)
    return AgentRunState.model_validate(data)


def stop_run(state: AgentRunState, reason: AgentTerminalReason) -> AgentRunState:
    """Record an executor-selected terminal reason; it cannot later be changed."""

    if state.is_terminal:
        raise ValueError("terminal runs cannot be stopped again")
    data = state.model_dump()
    data["terminal_reason"] = AgentTerminalReason(reason)
    return AgentRunState.model_validate(data)


@dataclass(frozen=True)
class AgentRunResult:
    """Execution envelope, retaining canonical evidence even after a failure.

    An empty queue on a partial run does not indicate completed controls. Only
    state.terminal_reason describes completion; no result is a human approval.
    """

    state: AgentRunState
    steps_attempted: int = 0
    provider_calls: int = 0
    tokens_used: int = 0
    document: Optional[ExtractedDocument] = None
    report: Optional[ReconciliationReport] = None
    review_report: Optional[review.ReviewReport] = None
    normalization_issues: tuple[str, ...] = ()
    exception_queue: tuple[ReconciliationItem, ...] = ()
    error_code: Optional[WorkflowErrorCode] = None


def _inspect_normalization(document: ExtractedDocument) -> tuple[str, ...]:
    """Preflight canonical normalization without rewriting source evidence.

    Extraction already coerces supported values. Keep ambiguous values and
    abstentions intact for reconciliation's authoritative REVIEW handling. In
    particular, never strip an attached currency or repair a conflicted amount.
    """

    issues = []
    for name, field in document.fields.items():
        if field.abstention_reason:
            issues.append(name)
            continue
        if field.value is None:
            continue
        try:
            if name in reconciliation.NUMERIC_FIELDS:
                normalization.normalize_monetary_value(field.value)
            elif name == "currency":
                normalization.normalize_currency_code(field.value)
        except normalization.NormalizationError:
            issues.append(name)
    return tuple(issues)


def run_document(
    path: str | Path,
    fund_record: FundRecord,
    *,
    config: Optional[AgentRunConfig] = None,
    planner: Optional[Planner] = None,
    trace_path: str | Path = DEFAULT_AGENT_TRACE_PATH,
) -> AgentRunResult:
    """Run one offline pass and stop at a queue for a separate human workflow.

    No extractor/reviewer injection is exposed until shared provider accounting
    exists. Each allowed dispatch has zero provider/token cost, irrespective of
    ambient keys or larger configured allowances. Attempts (including failures)
    consume a step before tool invocation. Deadlines are cooperative checks,
    not cancellation of Python parsing. Invalid config is a caller error.
    """

    started = monotonic()
    trace_started = perf_counter()
    selected_config = AgentRunConfig.model_validate(
        (config if config is not None else AgentRunConfig()).model_dump()
    )
    state = AgentRunState(config=selected_config)
    attempts = 0
    document = report = review_report = None
    issues: tuple[str, ...] = ()
    queue: tuple[ReconciliationItem, ...] = ()
    validated = None
    sequence = 0
    trace_failed = False
    sink = JsonlAgentTraceSink(trace_path)

    def emit(kind, *, action=None, reason=None, error_code=None, steps=None):
        nonlocal sequence, trace_failed
        try:
            sink.append(AgentEvent(
                request_id=state.run_id, sequence=sequence + 1, event=kind,
                action=action, attempt=1 if action is not None else 0,
                plan=state.plan if kind is AgentEventKind.PLAN_SELECTED else None,
                reason_code=reason, error_code=error_code,
                elapsed_ms=(perf_counter() - trace_started) * 1000,
                steps_attempted=attempts if steps is None else steps,
                provider_calls=0, tokens_used=0, limits=selected_config,
            ))
            sequence += 1
            return True
        except Exception:
            # A failed trace cannot safely record its own failure in that sink.
            # Preserve evidence and disclose the failure through the result.
            trace_failed = True
            return False

    def finish(reason, error_code=None):
        if not trace_failed:
            emit(AgentEventKind.TERMINAL_STOP, reason=reason, error_code=error_code)
        if trace_failed:
            reason = AgentTerminalReason.TRACE_FAILURE
            error_code = WorkflowErrorCode.TRACE_WRITE_FAILED
        return AgentRunResult(
            state=stop_run(state, reason), steps_attempted=attempts,
            document=document, report=report, review_report=review_report,
            normalization_issues=issues, exception_queue=queue,
            error_code=error_code,
        )

    try:
        planned = plan_run(selected_config, planner=planner)
        state = AgentRunState(run_id=state.run_id, config=selected_config, plan=planned.plan)
    except Exception:
        emit(AgentEventKind.FAILURE, reason=AgentTerminalReason.INVALID_PLAN)
        return finish(AgentTerminalReason.INVALID_PLAN)
    if not emit(AgentEventKind.PLAN_SELECTED):
        return finish(AgentTerminalReason.TRACE_FAILURE)

    for action in state.plan.actions:
        if attempts >= selected_config.max_steps:
            return finish(AgentTerminalReason.STEP_LIMIT)
        if monotonic() - started >= selected_config.max_elapsed_seconds:
            return finish(AgentTerminalReason.DEADLINE_EXCEEDED)
        # Every dispatched implementation below is explicitly offline. No
        # planner-selected arguments or provider adapters can enter this map.
        required_provider_calls = required_tokens = 0
        if required_provider_calls > selected_config.max_provider_calls:
            return finish(AgentTerminalReason.PROVIDER_CALL_LIMIT)
        if required_tokens > selected_config.max_tokens:
            return finish(AgentTerminalReason.TOKEN_LIMIT)
        if not emit(AgentEventKind.DISPATCH, action=action, steps=attempts + 1):
            return finish(AgentTerminalReason.TRACE_FAILURE)
        attempts += 1
        try:
            if action is AgentAction.VALIDATE:
                if not isinstance(fund_record, FundRecord):
                    raise TypeError("an explicit FundRecord is required")
                fund_record = FundRecord.model_validate(fund_record.model_dump())
                path = Path(path)
                if path.suffix.casefold() not in {".txt", ".pdf"}:
                    raise WorkflowError(
                        WorkflowErrorCode.UNSUPPORTED_FILE_TYPE,
                        request_id=str(state.run_id), stage=WorkflowStage.FILE_VALIDATION,
                    )
                with path.open("rb") as source:
                    content = source.read(file_handling.MAX_UPLOAD_BYTES + 1)
                validated = file_handling.validate_upload(
                    path.name, content, max_bytes=file_handling.MAX_UPLOAD_BYTES,
                    request_id=str(state.run_id),
                )
            elif action is AgentAction.EXTRACT:
                document = extraction.extract_document(
                    path, case_id=fund_record.case_id, content=validated.data,
                )
            elif action is AgentAction.NORMALIZE:
                issues = _inspect_normalization(document)
            elif action is AgentAction.RECONCILE:
                report = reconciliation.reconcile_document(fund_record, document)
            elif action is AgentAction.INDEPENDENT_REVIEW:
                review_report = review.review_reconciliation(report)
            elif action is AgentAction.EXCEPTION_QUEUE:
                fields = {item.field for item in report.exceptions}
                fields.update(finding.field for finding in review_report.escalations)
                queue = tuple(item for item in report.results if item.field in fields)
        except Exception as exc:
            reason = (AgentTerminalReason.INVALID_INPUT if action is AgentAction.VALIDATE
                      else AgentTerminalReason.TOOL_FAILURE)
            code = exc.code if isinstance(exc, WorkflowError) else WorkflowErrorCode.INTERNAL_ERROR
            emit(AgentEventKind.FAILURE, action=action, reason=reason, error_code=code)
            return finish(reason, code)
        state = record_completed_action(state, action)
        if not emit(AgentEventKind.SUCCESS, action=action):
            return finish(AgentTerminalReason.TRACE_FAILURE)
        if monotonic() - started >= selected_config.max_elapsed_seconds:
            return finish(AgentTerminalReason.DEADLINE_EXCEEDED)

    return finish(AgentTerminalReason.HUMAN_REVIEW_REQUIRED if queue
                  else AgentTerminalReason.COMPLETED)
