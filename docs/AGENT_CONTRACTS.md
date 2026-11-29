# Agent contracts

This file defines the integration contracts for FundOps Control Room. New work must extend these interfaces or migrate them deliberately; it must not introduce a second record model, reconciliation engine, reviewer outcome, or audit event type.

## Canonical imports

```python
from app.models import (
    AuditEvent,
    DocumentType,
    ExtractedDocument,
    ExtractedField,
    ExtractionMethod,
    FundRecord,
    ReconciliationItem,
    ReconciliationReport,
    ReconciliationStatus,
    ReviewDecision,
    Severity,
)
from app.normalization import normalize_currency_code, normalize_monetary_value
from app.extraction import extract_document
from app.reconciliation import reconcile_document
from app.review import review_reconciliation
from app.storage import AuditStore
```

`ReconciliationResult` is an alias of `ReconciliationItem`, and `reconcile_records` is an alias of `reconcile_document`. They exist only for caller compatibility and must not diverge.

## Domain model contract

All canonical domain models live in `app/models.py`. They reject unknown fields, trim string inputs, and validate assignments.

### `FundRecord`

The authoritative record contains:

- identity: `case_id`, `fund_name`, `investor_name`;
- money: `commitment_amount`, `capital_call_amount`, optional `management_fee` as `Decimal`;
- dates: `call_date`, `due_date`;
- control context: three-letter uppercase `currency`, optional `bank_account_reference`, and `document_type`.

`FundRecord.reconciliation_values()` is the stable field order. Add a new reconciled field there only with its normalization rule, severity, UI display, gold-label migration, and tests.

### `ExtractedField`

An extracted value is never just a scalar. It carries:

- `value` as `Decimal`, `date`, `str`, or `None`;
- `source` and optional `source_type`;
- either PDF/TXT `page` provenance or workbook `sheet` plus `cell` provenance;
- exact `evidence` and bounded `confidence`;
- `method` and optional exact `extractor` identifier;
- optional timezone-aware `timestamp`;
- optional `abstention_reason` when no trustworthy value is selected.

Callers must preserve field-level method provenance in hybrid extraction. A deterministic fill-in must not be relabelled as model output. A workbook cell requires its sheet, and page provenance must not be combined with a workbook locator.

### `ExtractedDocument`

`ExtractedDocument` binds `case_id`, original `source_document`, `document_type`, the canonical field map, top-level `extraction_method`, and user-visible `warnings`. `value_for(name)` is the supported scalar accessor.

Warnings disclose fallback or partial processing. They are not a substitute for per-field provenance.

### Reconciliation

`ReconciliationItem` contains `field`, typed `expected` and `observed`, `status`, `severity`, optional signed `difference`, plain-language `explanation`, and copied field `provenance`. Numeric items may also carry expected/observed currency context so displays do not mislabel cross-currency values.

`ReconciliationStatus` semantics are:

| Status | Meaning |
| --- | --- |
| `PASS` | The supported deterministic comparison passed. |
| `MISMATCH` | Trustworthy typed values differ under the configured rule. |
| `MISSING` | A value expected by the canonical record was not extracted. |
| `REVIEW` | The comparison must abstain because the value, confidence, syntax, or context is ambiguous/unsupported. |

`Severity.NONE` is reserved for `PASS`; control exceptions use `LOW`, `MEDIUM`, or `HIGH` according to the fixed policy in `app/reconciliation.py`.

`ReconciliationReport` contains the stable `results` list, counts for every status, overall status, source metadata, and UTC generation time. `exceptions` means every non-`PASS` item. Overall precedence is `MISMATCH`, then `MISSING`, then `REVIEW`, then `PASS`.

## Deterministic normalization contract

`app/normalization.py` is the canonical financial normalization boundary. `normalize_monetary_value(value)` returns a finite `Decimal` plus any explicit currency. It supports declared US/EU separators, common currency codes/symbols, signs, and balanced accounting parentheses. It raises a typed normalization error when syntax has multiple defensible interpretations or is unsupported.

Consumers must turn normalization errors into `REVIEW` or an explicit extraction abstention. They must never delete punctuation blindly, coerce percentages to money, use binary floating-point for control arithmetic, or guess through malformed grouping.

`normalize_currency_code(value)` produces the three-letter uppercase comparison form. Entity-name and evidence parsing performed by the independent reviewer remain intentionally separate checks; reviewer agreement cannot define the production value.

## Workflow interfaces

### Agent planning and sequential execution

```python
from app.agent import DeterministicPlanner, Planner, plan_run, record_completed_action, stop_run
from app.models import AgentAction, AgentPlan, AgentRunConfig, AgentRunState, AgentTerminalReason

state = plan_run()  # Offline proposal only; no document is executed.
```

`Planner.plan(config) -> AgentPlan` can propose only the complete ordered tuple:
`validate`, `extract`, `normalize`, `reconcile`, `independent_review`,
`exception_queue`. Unknown, missing, duplicate or reordered actions and extra
fields are rejected. `plan_run` revalidates the supplied config and planner's
typed proposal before creating a fresh UUID run. Ambient provider keys do not
affect the default deterministic planner. It receives no documents or reports.

`AgentRunConfig` is immutable. Defaults are 12 steps, zero provider calls, zero
tokens and 60 seconds. Step counts must be positive integers, provider/token
allowances nonnegative integers, and elapsed allowance positive and finite;
boolean/string coercions are rejected. A budget shorter than the plan remains
valid and is never silently raised. The executor enforces attempted-step bounds
and cooperative deadline checks; it cannot forcibly cancel a running parser.

`AgentRunState` holds a UUID, config, plan, a tuple of completed actions and an
optional terminal reason. All nested planning contracts are frozen. Progress
must be a prefix of the plan. `record_completed_action` and `stop_run` return
validated new snapshots, leaving the input intact; neither dispatches a tool.
They are executor bookkeeping, not planner permissions or execution
evidence. Terminal states reject further transitions. `completed` and
`human_review_required` require all six actions to be recorded; neither is a
human approval. Failure and resource-limit reasons may stop a partial run.
Only the executor, after consulting canonical outcomes, can select the
appropriate stop. Pydantic's explicit validation-bypass APIs are not supported
transition mechanisms.

The state is deliberately control metadata only. Extraction and reconciliation
types stay in `app/models.py`; review types stay in `app/review.py`. The execution
result reuses them, including provenance and abstention, instead of copying
financial values into a planner schema.

```python
from app.agent import AgentRunResult, run_document
result = run_document(path, fund_record, config=AgentRunConfig(max_steps=6))
```

`run_document` requires an explicit typed `FundRecord` and runs one sequential
offline pass. Invalid configuration raises a validation error; rejected plans,
input failures, failed dispatches and budget stops return a terminal result.
`AgentRunResult` is a frozen orchestration envelope holding `state`,
`steps_attempted`, `provider_calls`, `tokens_used`, optional canonical `document`,
`report` and `review_report`, `normalization_issues` (field names),
`exception_queue` (canonical reconciliation rows) and a safe optional `error_code`.
Its nested canonical evidence objects retain their existing mutability contract.
Every attempted action consumes a step, including a failing action; only successful
actions enter completed_actions. Completed evidence survives failure. An empty
queue on a partial run is not a clean result: always inspect the terminal reason.

Validation bounds the byte read and checks TXT/PDF structure with
`validate_upload`; extraction consumes that same snapshot with original source
locators. The normalization action invokes existing monetary/currency functions
without changing source values. Unsupported values and abstentions continue to
canonical reconciliation, which alone selects deterministic control outcomes.
The queue is the ordered union of `report.exceptions` and fields in
`review_report.escalations`. A reviewer-only queued row retains its original
PASS status and separate finding. Either source of escalation requires the
`human_review_required` stop. `completed` is never a human decision, and no
AuditEvent is constructed or appended.

Only offline extraction/review tools are exposed, so provider/token costs are
zero even with ambient keys or nonzero allowances. No adapter injection can
bypass accounting. Retries, shared provider budget reservations, CLI and Streamlit integration
remain later work. Persistent traces follow the contract below.

### Extraction

```python
extract_document(path, *, extractor=None, case_id=None, content=None) -> ExtractedDocument
```

Optional `content` bytes pin an input snapshot for deterministic extraction, retaining
the original path basename as the source locator and disabling sidecar reads. This
option rejects an injected extractor; existing path-based calls remain unchanged.

The default extractor is deterministic and offline. The optional OpenAI-compatible extractor uses the same result contract. Model fields are accepted only when their page, evidence occurrence, confidence, field name, and typed value validate. Provider absence or invalid output returns a disclosed deterministic fallback when one is available.

### Reconciliation

```python
reconcile_document(
    fund_record,
    document,
    *,
    numeric_tolerance=Decimal("0"),
    confidence_threshold=0.80,
) -> ReconciliationReport
```

This function is pure with respect to persistence and external services. It validates matching `case_id` values and does not call a model. Given the same inputs and configuration, it must return the same field outcomes and differences apart from `generated_at`.

### Independent evidence review

```python
review_reconciliation(report, reviewer=None) -> ReviewReport
```

Review types live in `app/review.py`: `SUPPORTED`, `CHALLENGE`, `INSUFFICIENT_EVIDENCE`, and `NOT_REVIEWED`. The default reviewer is an offline independent parser. Model review is optional and receives one minimized field request at a time.

The reviewer must not mutate extraction or reconciliation. `requires_human_review` is true whenever reconciliation is non-`PASS` or review is non-`SUPPORTED`. Therefore `SUPPORTED` can never clear a deterministic mismatch.

### Human audit

```python
store = AuditStore(path)
saved = store.append(event)
history = store.list_events(case_id=..., document_id=...)
latest = store.latest_decision(case_id, field, document_id=...)
```

`ReviewDecision` is strictly `APPROVED`, `NEEDS_INVESTIGATION`, or `REJECTED`. `AuditEvent` snapshots the case/document scope, field, expected and observed values plus their currency context, difference, reviewer status, source locator, audit request ID, actor, reason (`note`), decision, and timezone-aware creation time.

An audit event is append-only. Do not add update/delete/upsert behavior or reuse a decision from a different document digest. A UI success state may be shown only after `append` returns.

### Evaluation

```python
run_evaluation(EvaluationConfig(...)) -> dict
```

The versioned gold schema and generated report schema live under `app/evals/`. The runner must execute current production modules, verify document hashes by default, retain explicit supports, and write complete artifacts atomically. Fixture, hybrid-pipeline, and grounded model-origin metrics remain separately labelled. Missing reviewer context remains a visible failed case, not an inferred success.

## Failure and observability contract

Public failures use only `WorkflowErrorCode`, `WorkflowStage`, safe catalogue messages, and UUID request IDs from `app/errors.py`. Unexpected exceptions are sanitized before display. Structured stage logs accept only request ID, allowlisted stage, duration, outcome, and safe error code—never document text, evidence, filenames, prompts, provider responses, or credentials.

A user-triggered document workflow has one request ID across validation, extraction, normalization/reconciliation, and independent review. A later human decision has its own request ID for the audit append, and that ID is stored with the event. Work-in-progress results are committed to Streamlit session state only after all required stages complete, preserving the last good case on failure.

## Integration rules

1. Read this file and `docs/ARCHITECTURE.md` before changing a boundary.
2. Extend the canonical module; do not add names such as `models_v2.py`, `reconciliation2.py`, or a second audit table.
3. Keep AI interpretation, deterministic controls, evidence review, and human decisions as separate authorities.
4. Preserve provenance through every adapter. Never replace a source-backed missing value with an invented scalar.
5. Treat schema/status changes as migrations: update consumers, fixtures, evaluation labels, documentation, and tests together.
6. Keep fixture mode offline and deterministic. A missing key is a supported operating mode, not an exceptional crash path.
7. Report limitations and denominators. Do not turn synthetic regression results into production or model-accuracy claims.


### Agent trace persistence

`run_document(..., trace_path=...)` writes separate strict `AgentEvent` records
through `JsonlAgentTraceSink` in `app/observability.py`. The default is
`data/agent_traces.jsonl` resolved from the source tree, independent of cwd and
ignored by git. Planning-only `plan_run` remains side-effect-free.

The closed schema carries the run UUID as `request_id`, per-run `sequence`
starting at 1, an allowlisted event (`plan_selected`, `dispatch`, `success`,
`failure`, `terminal_stop`), optional canonical action, per-action `attempt`
(1 for this no-retry runner; 0 for non-action events), safe optional
`reason_code`/`error_code`, finite nonnegative `elapsed_ms`, `steps_attempted`,
`provider_calls`, `tokens_used` and typed `limits`. Only plan selection carries
the validated canonical `plan`. No arbitrary strings, metadata, evidence, paths,
financial values, prompts or provider/error bodies are accepted. Rejected plans
produce failure and terminal events without echoing the rejected proposal.

A normal run writes plan selection, dispatch/outcome pairs, then one terminal
stop. All planned actions appear in the plan even when a budget stops execution
early. Counters on dispatch reserve the step about to start; result counters
count only tools actually attempted. Provider/token counters remain zero in
this offline implementation. Each JSONL line is revalidated, appended, flushed
and fsynced. Prior bytes are never replaced; a torn trailing line blocks
appending without attempting repair. This sink supports sequential local runs;
it does not claim multi-process atomicity or tamper resistance.

A persistence error prevents subsequent dispatch and returns terminal
`trace_failure` with `trace_write_failed`, preserving completed evidence and
completed-action state. This also applies when the terminal write fails after
all controls ran: the result cannot claim completion. No attempt is made to log
the trace failure to the same failed sink. A failed flush/fsync may leave bytes
on disk; the returned failure remains authoritative. Neither trace success nor
control completion is a human approval. Existing stage-log fields and human
AuditEvent rows are unchanged.
