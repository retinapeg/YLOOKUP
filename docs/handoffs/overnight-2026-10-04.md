# Overnight handoff — 2026-10-04

Recorded 2026-10-04 11:23 UTC. Branch: `codex/overnight-1004`.
Base commit: `d462d09` — README: 10-second summary (question, result, status,
three bullets); previous README moved verbatim to docs/GUIDE.md.
**All overnight changes are uncommitted.** No branch/history changes or remote
operations were performed. `STATE.md` was already untracked and is harness-owned;
this wrap-up preserved it. Review the working tree, including untracked files.

## Delivered scope

Backlog items 1–5 deliver portable setup/launch scripts and relocation checks,
strict typed planning, a bounded single-pass offline Python runner using the
canonical tools, and append-only evidence-free JSONL traces. No retry loop,
shared provider transport, CLI or Streamlit agent action exists yet. The broader
requested goal is partially implemented. This wrap-up changed documentation only.

The runner validates TXT/PDF bytes once, extracts that snapshot, preserves
provenance and abstention, checks normalization, reconciles deterministically,
reviews independently, then queues both control and reviewer exceptions. It
requires a canonical FundRecord, charges failed attempts, retains evidence on
failure, and never constructs or appends a human decision. Limits default to
12 steps, 60 seconds, zero provider calls and zero tokens. Deadline checks are
cooperative; running parsers are not forcibly cancelled. Provider/token limits
are configuration only for now: exposed tools always cost zero and keys do not
enable providers.

Changed interfaces: `extract_document(..., content=bytes)` accepts a validated
snapshot for offline extraction with original locators and no sidecar access;
`app.models` adds frozen agent configuration/plan/state/action/terminal types;
`app.agent` adds planning/transitions, `run_document` and its canonical-evidence
result envelope; observability/errors add strict trace events, a JSONL sink and
safe trace failure codes. Existing path-based extraction remains supported.
See [agent contracts](../AGENT_CONTRACTS.md) and [architecture](../ARCHITECTURE.md).

## File list across the overnight sessions

| Files | Change |
| --- | --- |
| `Makefile`, `scripts/setup.py`, `scripts/run.py` (new) | Native venv bootstrap and Streamlit launch, optional Make wrappers. |
| `app/agent/__init__.py` (new) | Planning, state transitions, sequential execution and tracing. |
| `app/models.py` | Canonical immutable agent control types and limits. |
| `app/extraction.py` | Validated-snapshot extraction preserving source locators. |
| `app/errors.py`, `app/observability.py` | Safe trace failure catalogue, strict event schema and append-only sink. |
| `.gitignore` | Ignore default generated agent trace. |
| `tests/test_setup.py`, `tests/test_run.py`, `tests/test_portability.py`, `tests/test_agent.py` (new) | Bootstrap, launch, clean-copy, planning/execution and trace verification. |
| `tests/test_observability.py` | Additional trace schema/persistence tests. |
| `README.md` | Fresh-machine quick start, platform verification limits, Python-only runner status. |
| `docs/ARCHITECTURE.md`, `docs/AGENT_CONTRACTS.md` | New orchestration/snapshot/trace contracts and limitations. |
| `docs/BUILD_LOG.md`, `docs/DECISIONS.md`, `docs/ERROR_LOG.md` (new) | Append-only timeline, decisions, errors and verification records. |
| `docs/OVERNIGHT_BACKLOG.md` (new) | Ordered backlog, items 1–5 ticked with evidence, final results and next work. |
| `docs/handoffs/overnight-2026-10-04.md` (new) | This reviewer handoff. |
| `STATE.md` (pre-existing untracked harness file) | Session records; untouched by wrap-up. |

`streamlit_app.py`, normalization, reconciliation, review, storage, dependencies
and CI were not changed by these implementation sessions. Existing tests and
assertions were retained. Wrap-up edits are limited to README, backlog, the three
logs and this handoff; generated verification artifacts stay under ignored `.venv`.

## Commands and measured results

Executed on macOS-26.5-arm64-arm-64bit, Python 3.11.5, using
the existing repository `.venv`. Provider credentials were absent from the child
environment; child temporary/home/cache paths were inside the repository.
The exact argument lists and wall times are retained in
`.venv/overnight-wrapup-20261004T112207Z/verification.json`.

```sh
.venv/bin/python -m pytest -q --basetemp=.venv/overnight-wrapup-20261004T112207Z/pytest-tmp -o cache_dir=.venv/overnight-wrapup-20261004T112207Z/pytest-cache
.venv/bin/python -m app.evals --mode fixture --fail-on-regression --output .venv/overnight-wrapup-20261004T112207Z/fixture-results.json
.venv/bin/python -m scripts.smoke_demo
```

| Check | Result | Retained output under `.venv/overnight-wrapup-20261004T112207Z/` |
| --- | --- | --- |
| Full pytest | Exit 0; **330 passed in 9.89s**, no warnings/skips/xfails | `pytest.txt` |
| Fixture regression | Exit 0; **4/4 gates**, zero model calls | `fixture-evals.txt`, `fixture-results.json` |
| Smoke demo | Exit 0; clean PASS; Northstar GBP 25,000 variance, two exceptions, 10 reviewer findings; audit append PASS; no-key extraction FALLBACK | `smoke-demo.txt` |

Fixture metrics: 27 synthetic cases / 30 corpus documents / 27 executed primary
documents; exact fields 267/270; field exception precision 12/14 and recall 12/12;
isolated deterministic controls 210/210; human escalation recall 13/17. These are
synthetic pipeline regression results, not model or production accuracy. The
agent itself is covered by pytest, including clean/Northstar TXT/PDF parity,
step/deadline stops, rejected plans, reviewer-only escalation, preserved evidence,
no decision writes and trace failures. The smoke deliberately tests human audit
persistence separately. The clean-copy test covers the existing UI and evals,
not agent CLI/UI features. Ignored raw outputs stay on this machine; this handoff
and logs retain the results for another reviewer.

## Known issues and remaining work

- Items 6–10 remain unchecked: evidence-informed retry/resource reservations,
  shared optional providers, CLI, UI integration, and full portability coverage.
  There is no active environment blocker to this handoff; these features were
  outside wrap-up scope. Optional Docker remains deferred.
- Four missed human escalations persist: CC-007 (register ambiguity), CC-020
  (duplicate), CC-025 (remaining commitment), CC-027 (payment shortfall). Three
  extraction errors and two field exception false positives remain too.
- Native Windows/Linux setup and Python 3.12 were not exercised locally. Existing
  CI is Ubuntu/Python 3.12 only; no CI run occurred here. Clean-copy proof uses
  installed dependencies. Setup preserves dependency ranges, not a lockfile.
- The audit's first Streamlit test timed out; subsequent unchanged runs, including
  this one, passed. Root cause remains unproven; no timeout/assertion was weakened.
- JSONL tracing is sequential/local, with no multi-process or tamper-proof
  guarantee. Failed fsync can leave an unconfirmed line; trust the returned
  `trace_failure` and retained evidence, not apparent completion on disk.
- OCR, entity resolution and cross-document controls remain absent. XLSX is a
  displayed fixture; checked-in JSON supplies the authoritative demo record.
  Live providers and real-document quality are untested.
- Wrap-up inventory encountered absent `docs/handoffs` (rg exit 2); creating the
  directory for this handoff resolved it. No verification command failed.

## Reviewer priorities and next work

1. Review `app/agent/__init__.py` against the contracts and `tests/test_agent.py`:
   only legal canonical tools dispatch, input bytes stay fixed, budgets stop the
   run, reviewer escalations survive, and no model/runner clears a break or writes
   a human decision. Inspect terminal status before interpreting an empty queue.
2. Review `app/observability.py` and trace failure tests: no source/evidence/error
   bodies in traces; prior bytes preserved; dispatch and completion fail closed
   on persistence errors. Keep run results when the trace sink itself fails.
3. Review setup/launcher and clean-copy tests, then try a fresh supported-machine
   setup and demo. Check platform claims against the actual coverage and keep
   the four missed escalations visible when interpreting passing gates.

Recommended next implementation items are **6 → 7 → 8**: bounded retry and resource
accounting, fake-tested shared provider transport, then CLI. Continue to 9 (UI)
and 10 (native OS matrix/agent relocation). Do not infer approval or production
readiness from this successful local handoff.

Final documentation verification (2026-10-04 11:24 UTC): `git diff --check` passed; local link targets, balanced code fences, five completed/five remaining backlog items and handoff identity/results checks passed.
