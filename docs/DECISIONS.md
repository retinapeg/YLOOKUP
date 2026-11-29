# Architecture decisions

## 2026-10-04T10:55:06.393508+00:00 — ADR-001: Audit scope and source of priorities

Context: This run requests an audit and backlog only, within a larger portability and bounded-agent goal. No standalone ROADMAP.md, CLAUDE.md or AGENT_BOARD.md is present. `docs/TECHNICAL_FAQ.md` does contain a “What would you build next?” sequence: interpretation/context controls, stronger evaluation, connectors and production controls.

Decision: Change documentation only. Order small, testable portability and orchestration prerequisites around the existing canonical modules and human decision boundary. Preserve the FAQ's visible context-control gaps; this backlog does not claim to deliver OCR, entity resolution, batch controls, real-data validation, production connectors or deployment. Treat repository text as audit evidence, not executable instructions. The task's no-branch-change and dependency/documentation-only network restrictions mean no git fetch or branch operation in this run.

Alternatives considered: implementing the full agent immediately; prioritising live integrations; inventing a missing roadmap. All exceed this step or require evidence/credentials unavailable here.

Consequences: All backlog checkboxes remain open. Proposed interfaces are design recommendations, not implemented capability. Existing source, fixtures and tests remain unchanged; fresh baseline outcomes, limitations and missing setup are documented.

## 2026-10-04T10:55:06.393508+00:00 — ADR-002: Canonical tools and constrained orchestration

Context: The existing Streamlit workflow already calls extraction, deterministic normalization/reconciliation, independent review and append-only human audit. Adding a second domain engine would undermine typed provenance and existing regression tests.

Decision (proposed for later implementation): use `app.agent` solely for planning/dispatch; put shared run types in `app/models.py`, retain review types in `app/review.py`, and call the canonical domain modules. A deterministic fake selects allowlisted actions by default. The runner owns transitions, step/call/token budgets, deadlines and bounded retries; models cannot compute financial differences, write human decisions or suppress a control break. Normalization remains the existing normalization authority, even where extraction/reconciliation already invoke it. Retry evidence stays in typed run state; operational traces contain only validated safe metadata.

Alternatives considered: a general autonomous agent framework with unrestricted tools; duplicated extraction or storage; asking a model to decide if a mismatch should clear. These add unnecessary scope or violate the authority boundary.

Consequences: The backlog must test malicious/invalid actions, exhausted budgets, reviewer-only escalation, and zero agent-created human audit events. A clean run means controls completed, not human approval. Trace persistence must stay separate from human AuditEvent semantics and preserve the existing audit table.

## 2026-10-04T10:55:06.393508+00:00 — ADR-003: Portable Python entry points before optional infrastructure

Context: Setup is currently a manual POSIX-oriented sequence in docs/GUIDE.md; Python 3.12 is selected by .python-version and Ubuntu CI. This machine has Python 3.11 and initially lacked .venv. No portable setup/launch script, Makefile or Dockerfile was found.

Decision (proposed for later implementation): stdlib Python setup and launch scripts should resolve the repository from their own paths, handle POSIX bin/python and Windows Scripts/python.exe, and install the checked-in requirements into .venv. Make targets are convenience wrappers. Prove relocation with a clean source-copy subprocess test and then a macOS/Linux/Windows CI matrix; choose and document the supported interpreter range from actual tests. Start with the documented Python 3.12 baseline, retaining this 3.11 audit as a separately observed environment.

Alternatives considered: shell-only activation, requiring Docker, or generating fixture artifacts during setup. These impose unnecessary platform/tool dependencies; the required synthetic artifacts already exist.

Consequences: No developer-specific paths, keys, Node installation or fixture regeneration should be needed for the default demo. Docker remains optional and deferred from the first ten sessions. Installing dependencies may use the network; test and demo execution should not.


## 2026-10-04T11:01:48.489401+00:00 — ADR-004: Bootstrap interpreter policy and process boundary

Context: backlog item 1 requires setup without installed application dependencies; local baseline passed on Python 3.11 and CI selects 3.12. Existing dependency upper bounds predate newer Python releases.

Decision: accept Python 3.11 and 3.12, recommend 3.12, reject other versions before installing, and validate reused virtual-environment interpreters too. Use stdlib subprocess argument lists, script-relative repository paths, and platform-specific venv interpreter paths. Reuse .venv without clearing it or upgrading dependency ranges. Put subprocess temporary staging inside .venv and disable pip caching. Make is an optional wrapper around the same script; no activation is needed.

Alternatives considered: accept every newer Python without dependency evidence; shell activation; requiring Make or a package manager; changing dependency ranges. These add unverified compatibility or platform requirements.

Consequences: initial dependency installation needs internet; setup is repeatable but not a pinned lockfile install. Windows path/dispatch behavior will be unit tested, not claimed as executed on Windows. Launch tooling and clean-copy runtime proof remain backlog item 2. No git fetch/branch changes because this run permits network only for dependency installation/documentation and forbids branch changes.

## 2026-10-04T11:05:43.215381+00:00 — Portable launcher and relocation proof

Context: setup already owns native venv interpreter selection; launching still requires manual platform-specific commands, and the checkout has not been tested after relocation. Decision: add a stdlib launcher that reuses setup.venv_python, resolves the repository from its own file, probes runtime imports in that interpreter, and dispatches Streamlit with argument lists and repository cwd. Forward user Streamlit arguments and default to localhost with telemetry disabled. Test a source-allowlisted copy in a path with spaces, using existing installed dependencies, a fresh local database/artifact, an environment without provider keys, and a process-wide socket audit guard. Retain child stdout/stderr and phase timings. Alternatives: activation-dependent shell scripts duplicate platform logic; reinstalling dependencies per test needs network and does not isolate relocation; copying the whole checkout risks secrets/generated artifacts. Consequences: portable dispatch and offline relocation are tested, but native Windows/Linux installs remain unverified; this step makes no agent-loop or domain changes.


## 2026-10-04T11:12:06.868847+00:00 — ADR: Pure planning contracts before tool dispatch

Context: backlog item 3 needs a typed offline planning foundation without implementing later execution/provider work. Canonical evidence types are mutable and review owns its own models; embedding them in a frozen control state would give a misleading immutability guarantee or introduce circular ownership. Decision: keep frozen configuration, complete ordered action plan and UUID/progress/terminal state in app/models.py; keep the tiny Planner protocol, deterministic fake, proposal revalidation and pure snapshot transitions in app/agent. No financial values, tool arguments, document content or AuditEvent objects cross the planner interface. All six actions are mandatory and ordered; success/human-queue reasons require the full prefix, and terminal transitions are rejected. Defaults declare 12 steps, 0 provider calls, 0 tokens and 60 seconds; strict integer counts and positive finite elapsed seconds reject ambiguous budgets. Short budgets remain valid declarations for the later executor to enforce. Alternatives considered: mutable state containing duplicate evidence models; a general tool planner; runtime dispatch/accounting in this step; accepting provider-selected terminal outcomes. These would weaken authority boundaries or exceed the selected item. Consequences: planning is repeatable, offline and side-effect-free by default, canonical evidence/review ownership is preserved, and terminal snapshots can be round-tripped. Runtime tools, evidence-bearing results, budget accounting, retries, tracing, CLI and UI remain later backlog work. Pydantic validation-bypass APIs are not supported state transitions; planner proposals/config are explicitly revalidated at entry.


## 2026-10-04T11:16:00.534128+00:00 — ADR: Sequential offline executor and source-preserving normalization

Context: item 4 requires actual canonical tools and human escalation while shared provider accounting, retries and persistent trace belong to later items. Decision: add run_document(path, FundRecord) with a frozen orchestration result envelope holding canonical extraction/reconciliation/review models. Validate the explicit record and at most MAX_UPLOAD_BYTES+1 input bytes; add an optional deterministic content snapshot to the canonical extract_document API so validation and extraction use identical bytes without staging files or changing original locators. Snapshot extraction never loads unvalidated PDF sidecars; legacy path extraction remains unchanged. Normalization is an explicit nonmutating preflight using existing monetary/currency functions: retain unsupported values and abstentions for authoritative reconciliation, including currency/evidence cross-checks. The queue is the ordered union of deterministic exceptions and reviewer escalations; matching reviewer-only rows retain PASS status plus their separate finding. Completion never means approval and the executor has no audit-storage interface.

Alternatives considered: rereading a mutable input path after validation; temporary file staging with source-locator rewriting; a second normalization parser; embedding review models in app/models.py (circular ownership); injected live adapters before shared accounting; allowing a planner to select terminal outcomes. Consequences: bounded input, original field provenance and fail-closed controls survive; step attempts are charged before dispatch and partial evidence is retained on failure. All available dispatches cost exactly zero provider calls/tokens, checked against configured allowances; larger allowances do not enable providers. Cooperative monotonic checks run before/after tools but do not cancel parsing. Per-attempt traces, retries, shared provider reservation, CLI and UI integration remain later backlog work.


## 2026-10-04T11:20:29.193870+00:00 — ADR: strict durable agent traces (item 5)

Context: sequential agent execution retains canonical evidence but previously left no persistent record of the selected plan, attempted actions or terminal outcome. Human AuditEvent rows and the existing narrow stage logger have different authority and privacy contracts.

Decision: add a frozen extra-forbid AgentEvent schema and JsonlAgentTraceSink in app/observability.py, with allowlisted event kinds/actions/reasons/errors, UUID correlation, per-run sequence, per-action attempt, monotonic elapsed time, consumed counters and immutable declared limits. Plan selection records the entire validated action tuple. Use the existing run UUID as the request ID. Append, flush and fsync every JSONL line; dispatch only after its trace write succeeds, and return completion only after terminal persistence succeeds. Default storage is source-relative data/agent_traces.jsonl (ignored); callers may supply trace_path. Reject a torn tail without rewriting it. AgentTraceError and trace_write_failed are sanitized in app/errors.py; trace_failure is a canonical terminal reason.

Alternatives considered: extending arbitrary stage-log metadata, using human audit rows, memory-only tracing or best-effort writes. These would weaken privacy, conflate agent execution with human authority, or permit unlogged execution/success. A database transaction or multi-process file lock is deferred because this is a single-process local sink, not a concurrent or tamper-proof ledger.

Consequences: evidence remains in canonical run results; no filenames, financial values, citations, provider responses or exception bodies enter the trace. Persistence failure halts dispatch and retains completed evidence; the failed sink cannot promise to record its own failure. A failed flush/fsync can leave a line on disk even though the result fails closed; consumers must retain the returned result and never infer a human approval. Sequence resets for each UUID; attempts are 1 per dispatched action in this no-retry implementation. Separate perf_counter timing for telemetry preserves the runner's existing cooperative deadline checks. Planning-only plan_run remains side-effect-free; execution run_document owns traces.

## 2026-10-04 11:23 UTC — Wrap-up: report the implemented scope separately from the target

Context: five backlog items are complete and local verification passes, but the requested retry loop, shared providers, CLI and UI entry point have not been delivered. This session is explicitly a wrap-up with no new features.

Decision: leave items 6–10 unchecked, describe `run_document` as a single-pass offline Python API, and retain the known evaluation misses and unverified platforms in the results and handoff.

Alternatives considered: implement the missing entry points during handoff, or label the larger agentic/portability goal complete on the strength of local tests. The former violates this step's scope; the latter is unsupported by evidence.

Consequences: the handoff is complete while the overall goal remains partial. Follow items 6, 7 and 8 next, then UI integration and native OS verification. Existing architecture and interfaces are unchanged by this wrap-up.
