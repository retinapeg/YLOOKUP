"""Typed contracts for extraction, reconciliation, and human review."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Dict, List, Optional, Tuple, Union
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class DocumentType(str, Enum):
    CAPITAL_CALL = "CAPITAL_CALL"
    DISTRIBUTION_NOTICE = "DISTRIBUTION_NOTICE"
    UNKNOWN = "UNKNOWN"


class ExtractionMethod(str, Enum):
    DETERMINISTIC = "DETERMINISTIC"
    OPENAI_COMPATIBLE = "OPENAI_COMPATIBLE"
    FALLBACK = "FALLBACK"


class ReconciliationStatus(str, Enum):
    PASS = "PASS"
    MISMATCH = "MISMATCH"
    MISSING = "MISSING"
    REVIEW = "REVIEW"


class Severity(str, Enum):
    NONE = "NONE"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class ReviewDecision(str, Enum):
    APPROVED = "APPROVED"
    NEEDS_INVESTIGATION = "NEEDS_INVESTIGATION"
    REJECTED = "REJECTED"


# Runtime aliases use typing.Union so the app remains compatible with Python 3.9.
FieldValue = Union[Decimal, date, str, None]
DifferenceValue = Union[Decimal, int, None]


class DomainModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        validate_assignment=True,
    )


class AgentAction(str, Enum):
    """Orchestration permissions; deliberately no human-decision action."""

    VALIDATE = "validate"
    EXTRACT = "extract"
    NORMALIZE = "normalize"
    RECONCILE = "reconcile"
    INDEPENDENT_REVIEW = "independent_review"
    EXCEPTION_QUEUE = "exception_queue"


AGENT_ACTION_ORDER: Tuple[AgentAction, ...] = (
    AgentAction.VALIDATE,
    AgentAction.EXTRACT,
    AgentAction.NORMALIZE,
    AgentAction.RECONCILE,
    AgentAction.INDEPENDENT_REVIEW,
    AgentAction.EXCEPTION_QUEUE,
)


class AgentTerminalReason(str, Enum):
    """A workflow stop describes execution, never approval of a payment."""

    COMPLETED = "completed"
    HUMAN_REVIEW_REQUIRED = "human_review_required"
    INVALID_INPUT = "invalid_input"
    INVALID_PLAN = "invalid_plan"
    TOOL_FAILURE = "tool_failure"
    TRACE_FAILURE = "trace_failure"
    STEP_LIMIT = "step_limit"
    PROVIDER_CALL_LIMIT = "provider_call_limit"
    TOKEN_LIMIT = "token_limit"
    DEADLINE_EXCEEDED = "deadline_exceeded"


class AgentRunConfig(DomainModel):
    """Finite allowances; zero provider/token allowances mean offline only.

    A short step budget is valid: the executor must stop before exceeding
    it, not silently increase it to fit the plan. These are declarations, not
    an execution or hard-cancellation implementation.
    """

    model_config = ConfigDict(frozen=True)

    max_steps: int = Field(default=12, strict=True, ge=1)
    max_provider_calls: int = Field(default=0, strict=True, ge=0)
    max_tokens: int = Field(default=0, strict=True, ge=0)
    max_elapsed_seconds: float = Field(
        default=60.0, strict=True, gt=0, allow_inf_nan=False
    )


class AgentPlan(DomainModel):
    """A complete legal workflow, with no tool arguments or financial values."""

    model_config = ConfigDict(frozen=True)

    actions: Tuple[AgentAction, ...] = AGENT_ACTION_ORDER

    @field_validator("actions")
    @classmethod
    def require_workflow_order(
        cls, actions: Tuple[AgentAction, ...]
    ) -> Tuple[AgentAction, ...]:
        if actions != AGENT_ACTION_ORDER:
            raise ValueError("plan must contain every workflow action in canonical order")
        return actions


class AgentRunState(DomainModel):
    """Immutable control state, separate from canonical evidence and reports.

    Completed actions are executor-reported successes, not proof of tool
    execution. The planner cannot mark them complete or choose a terminal
    outcome. Runtime evidence will retain its existing canonical types.
    """

    model_config = ConfigDict(frozen=True)

    run_id: UUID = Field(default_factory=uuid4)
    config: AgentRunConfig = Field(default_factory=AgentRunConfig)
    plan: AgentPlan = Field(default_factory=AgentPlan)
    completed_actions: Tuple[AgentAction, ...] = ()
    terminal_reason: Optional[AgentTerminalReason] = None

    @model_validator(mode="after")
    def require_coherent_progress(self) -> "AgentRunState":
        count = len(self.completed_actions)
        if self.completed_actions != self.plan.actions[:count]:
            raise ValueError("completed actions must be a prefix of the legal plan")
        if self.terminal_reason in (
            AgentTerminalReason.COMPLETED,
            AgentTerminalReason.HUMAN_REVIEW_REQUIRED,
        ) and self.completed_actions != self.plan.actions:
            raise ValueError("successful queue stops require every action to complete")
        return self

    @property
    def is_terminal(self) -> bool:
        return self.terminal_reason is not None

    @property
    def next_action(self) -> Optional[AgentAction]:
        if self.is_terminal or len(self.completed_actions) == len(self.plan.actions):
            return None
        return self.plan.actions[len(self.completed_actions)]


class FundRecord(DomainModel):
    """Canonical values already held in the fund operations system."""

    case_id: str = Field(min_length=1)
    fund_name: str = Field(min_length=1)
    investor_name: str = Field(min_length=1)
    commitment_amount: Decimal = Field(ge=0)
    capital_call_amount: Decimal = Field(ge=0)
    call_date: date
    due_date: date
    currency: str = Field(min_length=3, max_length=3)
    bank_account_reference: Optional[str] = None
    management_fee: Optional[Decimal] = Field(default=None, ge=0)
    document_type: DocumentType = DocumentType.CAPITAL_CALL

    @field_validator("currency")
    @classmethod
    def normalize_currency(cls, value: str) -> str:
        normalized = value.upper()
        if not normalized.isascii() or not normalized.isalpha():
            raise ValueError("currency must be a three-letter code")
        return normalized

    def reconciliation_values(self) -> Dict[str, FieldValue]:
        """Return canonical fields in a stable, table-friendly order."""

        return {
            "fund_name": self.fund_name,
            "investor_name": self.investor_name,
            "commitment_amount": self.commitment_amount,
            "capital_call_amount": self.capital_call_amount,
            "call_date": self.call_date,
            "due_date": self.due_date,
            "currency": self.currency,
            "bank_account_reference": self.bank_account_reference,
            "management_fee": self.management_fee,
            "document_type": self.document_type.value,
        }


class ExtractedField(DomainModel):
    """One extracted value and the evidence needed to audit it."""

    value: FieldValue = None
    source: str = Field(min_length=1)
    source_type: Optional[str] = Field(default=None, min_length=1)
    page: Optional[int] = Field(default=None, ge=1)
    sheet: Optional[str] = Field(default=None, min_length=1)
    cell: Optional[str] = Field(default=None, min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: Optional[str] = None
    method: ExtractionMethod = ExtractionMethod.DETERMINISTIC
    extractor: Optional[str] = Field(default=None, min_length=1)
    timestamp: Optional[datetime] = None
    abstention_reason: Optional[str] = Field(default=None, min_length=1)

    @field_validator("timestamp")
    @classmethod
    def require_timestamp_timezone(
        cls, value: Optional[datetime]
    ) -> Optional[datetime]:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("timestamp must be timezone-aware")
        return value

    @model_validator(mode="after")
    def require_coherent_locator(self) -> "ExtractedField":
        if self.cell is not None and self.sheet is None:
            raise ValueError("cell requires a workbook sheet")
        if self.page is not None and (self.sheet is not None or self.cell is not None):
            raise ValueError("page cannot be combined with a workbook sheet or cell")
        return self


class ExtractedDocument(DomainModel):
    """Normalized extraction result from one uploaded document."""

    case_id: str = Field(min_length=1)
    source_document: str = Field(min_length=1)
    document_type: DocumentType = DocumentType.UNKNOWN
    fields: Dict[str, ExtractedField] = Field(default_factory=dict)
    extraction_method: ExtractionMethod = ExtractionMethod.DETERMINISTIC
    warnings: List[str] = Field(default_factory=list)

    def value_for(self, field_name: str) -> FieldValue:
        extracted = self.fields.get(field_name)
        if extracted is not None:
            return extracted.value
        if field_name == "document_type":
            return self.document_type.value
        return None


class ReconciliationItem(DomainModel):
    """One deterministic expected-versus-observed comparison."""

    field: str
    expected: FieldValue = None
    observed: FieldValue = None
    status: ReconciliationStatus
    severity: Severity
    difference: DifferenceValue = None
    explanation: str
    provenance: Optional[ExtractedField] = None
    expected_currency: Optional[str] = Field(default=None, min_length=3, max_length=3)
    observed_currency: Optional[str] = Field(default=None, min_length=3, max_length=3)
    currency_status: Optional[ReconciliationStatus] = None

    @field_validator("expected_currency", "observed_currency")
    @classmethod
    def normalize_context_currency(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        normalized = value.upper()
        if not normalized.isascii() or not normalized.isalpha():
            raise ValueError("currency context must be a three-letter code")
        return normalized


ReconciliationResult = ReconciliationItem


class ReconciliationReport(DomainModel):
    case_id: str
    source_document: str
    document_type: DocumentType
    overall_status: ReconciliationStatus
    results: List[ReconciliationItem]
    counts: Dict[str, int]
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def exceptions(self) -> List[ReconciliationItem]:
        return [
            result
            for result in self.results
            if result.status is not ReconciliationStatus.PASS
        ]


class AuditEvent(DomainModel):
    """One immutable human decision about a reconciliation exception."""

    id: Optional[int] = None
    case_id: str = Field(min_length=1)
    document_id: str = Field(default="unspecified", min_length=1)
    source_document: Optional[str] = None
    source_location: Optional[str] = None
    field: str = Field(min_length=1)
    expected_value: Optional[str] = None
    observed_value: Optional[str] = None
    expected_currency: Optional[str] = Field(default=None, min_length=3, max_length=3)
    observed_currency: Optional[str] = Field(default=None, min_length=3, max_length=3)
    difference: Optional[str] = None
    reviewer_status: Optional[str] = None
    request_id: Optional[str] = None
    decision: ReviewDecision
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    note: Optional[str] = None
    actor: str = Field(default="Reviewer", min_length=1)

    @field_validator("expected_currency", "observed_currency")
    @classmethod
    def normalize_audit_currency(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        normalized = value.upper()
        if (
            len(normalized) != 3
            or not normalized.isascii()
            or not normalized.isalpha()
        ):
            raise ValueError("currency context must be a three-letter code")
        return normalized

    @field_validator("request_id")
    @classmethod
    def normalize_request_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        try:
            return str(UUID(value))
        except (TypeError, ValueError, AttributeError) as exc:
            raise ValueError("request_id must be a valid UUID") from exc

    @field_validator("created_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        return value
