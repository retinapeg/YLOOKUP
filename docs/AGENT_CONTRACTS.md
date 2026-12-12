# Agent contracts

These interfaces connect the two workspaces in [FundOps Control Room](ARCHITECTURE.md). Extend the canonical modules. Preserve each field's evidence and keep interpretation, arithmetic, evidence review and human action separate.

## Offline reference path

Run this example from the project root with the project environment active. It uses the prepared Northstar sources, makes no model calls and writes no decisions.

```python
from pathlib import Path

from app.ask import ask, local_index
from app.extraction import extract_indexed_document
from app.ingestion import ingest_bytes
from app.reconciliation import reconcile_document
from app.register import parse_register
from app.review import review_reconciliation

folder = Path("data/demo/northstar_growth_fund_ii")
register = folder / "investor_register.xlsx"
rows = parse_register(register.name, register.read_bytes())
row = next(r for r in rows if r.sheet == "LP Register" and r.row_number == 2)

notice = folder / "capital_call_notice.pdf"
source = ingest_bytes(notice.name, notice.read_bytes())
index = local_index([source], mode="bm25")
document = extract_indexed_document(index, case_id=row.record.case_id, mode="bm25")
report = reconcile_document(row.record, document, register_row=row)
review = review_reconciliation(report)

result = ask(index, "When is payment due?", mode="bm25")
assert result.answer.citation is not None
print(result.answer.value, result.answer.citation.location())
```

The prepared example identifies one physical row. The application requires an explicit selection for uploaded registers. Never use the first matching name, case ID, notice value or retrieval score to choose a row on a user's behalf.

## Domain and source evidence

`app/models.py` defines the shared Pydantic types. They reject unexpected fields and validate assignments. `SourceChunk`, `AnswerCitation` and `GroundedAnswer` are frozen. Preserve whitespace in source chunks and answer quotations.

### Investor record

`app.register.parse_register(filename, content, *, content_type=None, request_id=None)` returns a list of `RegisterRow` objects in source order. Each carries the file SHA-256 in `document_id`, a sheet, a one-based row number, a record identifier, a `FundRecord` and field evidence. Duplicate IDs remain separately selectable. The UI verifies the selected row's file hash against the supplied bytes.

Use a single visible sheet, or a workbook with an `LP Register` sheet and no hidden sheets. CSV uses the filename stem as its sheet name. The first nonempty row supplies headers. The parser normalizes spaces and case. A malformed register raises a public `WorkflowError`.

| Required columns | Contract |
| --- | --- |
| `case_id` or `record_id` | At least one text identifier per eligible row. A missing case ID falls back to the record ID. |
| `fund_name`, `investor_name` | Nonempty text |
| `commitment_amount`, `capital_call_amount` | Nonnegative money with identifiable scale, represented as `Decimal` |
| `call_date`, `due_date` | Typed workbook dates or YYYY-MM-DD text |
| `currency`, `document_type` | Normalized three-letter currency and a `DocumentType` value |

Optional fields include `bank_account_reference` and `management_fee`. An explicit `remaining_commitment_amount` adds a separate `RegisterRow.remaining_commitment` observation. `ambiguous_rows` lists up to five examples of other active rows sharing the explicit record ID or the case, fund, investor and payment reference. Neither changes the ten canonical fields. When `record_status` is present, only `ACTIVE` records are selectable. The parser rejects archived sources, formulas, error cells, detected instructions and conflicting currency markers in the register sheet. The common control order comes from `FundRecord.reconciliation_values()`.

### Intake and chunking

| Entry point | Use |
| --- | --- |
| `app.file_handling.validate_upload` | Validate a bounded snapshot and return a `ValidatedUpload` with a display-only basename |
| `app.ingestion.ingest_validated` | Reuse the exact validated bytes |
| `ingest_bytes(filename, content, *, content_type=None, request_id=None)` | Validate, hash and ingest bytes directly |
| `ingest_document(path, *, source_name=None)` | Read one local file, with an optional display basename |
| `ingest_pack(paths)` | Read files and the supported direct children of directories, sorted within each directory |

`IngestedDocument` contains the document SHA-256, source name, type, chunks and warnings. A chunk has a stable ID derived from the digest and ordinal. Always retain the full document digest as well. Use one locator family per chunk.

* **PDF and TXT** use a one-based page with half-open character offsets `[char_start, char_end)` into normalized page text. Normalize newlines, strip line ends and drop outer blank lines. TXT form feeds separate pages. The reader preserves headings, section names and table blocks. A PDF without usable text yields a warning and no chunks.
* **XLSX and CSV** use a sheet and A1 `cell_range`. Blank rows separate blocks. Groups of up to 15 data rows repeat the applicable header and retain its `header_range`. Use `cell_in_range` to test a specific cell. Row tags and separators belong to the rendered evidence. Formula and error markers cannot supply answers.

Intake flags archives and suspected instructions before cutting up page content. A warning on a title, header or key/value summary may cover more than one row. Keep the flags and the original coordinates when indexing. Parser errors surface as `IngestionError` and upload validation errors as `WorkflowError`. Sanitize unexpected failures before displaying them.

## Retrieval and questions

`app.ask.local_index(documents, mode)` builds an in-memory `HybridIndex`. Modes `bm25` and `full` require no embeddings. Modes `dense` and `hybrid` use local `BAAI/bge-small-en-v1.5` by default. Reject a shared filename for different contents or copies of the same bytes with conflicting evidence or eligibility. Consistent duplicate documents count once.

`HybridIndex.search(question, k=5, mode="hybrid", candidates=20)` returns ranked `RetrievedChunk` records with the original chunk, rank, score and component ranks. Full context bypasses search. Ranking can use filenames, headings and expanded field terms. Only original evidence is citable.

| Function in `app/retrieval_maths.py` | Contract |
| --- | --- |
| `cosine_similarity` | Finite one-dimensional vectors of equal length. A zero norm scores zero. Clamp rounding error to the interval from −1 to 1. |
| `bm25_score` | Count each distinct query term once. Use natural-log BM25 with positive IDF, default k1 of 1.5 and b of 0.75. Omit zero-score matches from the lexical ranking. |
| `reciprocal_rank_fusion` | Sum reciprocal one-based ranks with offset 60 across the participating lists. Missing IDs contribute zero. Reject duplicates within a list. Break exact ties by ascending ID. |

The [mathematics tests](../tests/test_retrieval_maths.py) exercise the scoring contracts. Embedders expose `name`, `embed_documents(texts)` and `embed_query(text)`. The optional `OpenAIEmbedder` sends text to a provider. Use `HashingEmbedder` only as a non-semantic test double.

For trusted local file paths, `app.retrieval.open_pack_index(paths, embedder, root)` checks cached evidence against fresh ingestion and rebuilds on a mismatch. The key includes source names, order, file hashes, embedder and code version. `HybridIndex.load` checks metadata and checksums only. The default `.rag_index/` directory can contain readable evidence in `chunks.jsonl` alongside `meta.json` and `embeddings.npy`. Keep uploaded indexes in the session.

`ask(index, question, *, mode="bm25", k=5)` accepts one nonempty question of at most 500 characters and 1–20 hits. Its `AnswerResult` carries selected context, hits, mode and a `GroundedAnswer`. The reader in `app/answers.py` ignores archived and suspect passages. A supported result includes a kind, typed value, optional money currency and a quotation with document ID, chunk ID, source and a page span or sheet cell. Unsupported requests, absent facts and conflicting evidence in scope produce an abstention reason alone. The reader cannot rule out conflicts outside its context.

## Notice extraction

`app.extraction.extract_document(path, *, extractor=None, case_id=None, content=None)` reads a full PDF or TXT notice. Supply validated `content` for uploads. This pins the bytes and disables the local PDF text-sidecar fallback. The path then supplies the source name and type only.

`extract_indexed_document(index, *, case_id, mode="hybrid", top_k=5, extractor=None)` expects chunks from a single readable notice. Each field has a separate query. The `retrieval` map records ranked chunk IDs including excluded hits. The whole-notice conflict check can veto a selected value. Only a field's selected eligible evidence can supply its value.

`ExtractedDocument` carries the case, source, document type, fields, extraction method, warnings and `requires_source_review`. Use `value_for(name)` for the scalar. Each `ExtractedField` carries a typed value or missing value, source, confidence, method and available evidence. Preserve page or cell, extractor ID, timezone-aware timestamp when present, and any abstention reason. Indexed citations add source and chunk IDs and page-local character spans.

The default parser is deterministic. The optional OpenAI-compatible extractor may propose fields. Validate the name, typed value, finite confidence, page and source quotation. A proposal for an existing labelled value must agree with the parser and retain the exact source line. A new narrative amount or date needs an independently parsed direct assertion with a matching literal. Reject conflicts. Preserve each field's method on partial output and disclose fallback. A flagged instruction blocks provider calls for both extraction and evidence review.

A snapshot extraction carries `source_sha256`. The ranked path checks the complete set of eligible chunks for optional fee or reference cues. If the document has no such cue and no labelled observation, the field is absent. A conflict or missed labelled value stays unresolved.

`app.extraction.extract_supporting_document(primary, related, *, role)` takes two ingested PDF or TXT snapshots. `role="notice"` checks IDs only, including on an older notice. `role="receipt"` requires a current payment receipt with an ID, investor, reference and a single explicit supported amount. The resulting `SupportingEvidence` binds both source hashes and all available page, chunk and span locators. The application checks both sources before permitting any provider call. Supplementary observations and their review stay local.

## Deterministic controls

`app.normalization.normalize_monetary_value` returns a finite `Decimal` and any explicit currency. It handles supported US and European separators, currency codes and symbols, signs and balanced accounting parentheses. `normalize_currency_code` produces uppercase comparison codes. Route ambiguity or unsupported syntax to review or abstention. Never remove punctuation blindly, treat percentages as money or use binary floating-point for control arithmetic.

`app.reconciliation.reconcile_document(fund_record, document, *, register_row=None, supporting=None, numeric_tolerance=Decimal("0"), confidence_threshold=0.80)` requires matching case IDs. It makes no external calls. Each `ReconciliationItem` preserves field, typed expected and observed values, status, severity, explanation, available provenance and signed difference. Differences are observed minus expected in exact numeric units or calendar days. Check the separate currency result before claiming monetary equivalence. The application performs no FX conversion.

The selected register row must match the expected record. Its balance and duplicate-row controls can add a high-severity hold to an existing item. Additional register references appear in `register_locations`. The original notice-to-register variance remains intact. An optional supporting input must match the extracted primary source and SHA-256. It adds a separate `document_id` or `payment_amount` result. Subtract only after checking receipt identity, reference and currency. A missing or contradictory receipt stays unresolved.

| Status | Meaning |
| --- | --- |
| `PASS` | Values satisfy the rule, or both optional values are absent without explicit abstention. |
| `MISMATCH` | Comparable values differ beyond the configured tolerance. |
| `MISSING` | An expected value is absent from the notice without an explicit abstention. |
| `REVIEW` | The extractor abstained, confidence was too low, interpretation was unsafe or the register lacked an observed value. |

`ReconciliationReport` includes ordered results, counts, source metadata, the review flag and UTC generation time. The overall status uses the precedence `MISMATCH`, `MISSING`, `REVIEW`, `PASS`. Its `exceptions` are all non-passing items. Only passing items receive severity `NONE`. Other items receive `LOW`, `MEDIUM` or `HIGH` under the fixed policy. `ReconciliationResult` and `reconcile_records` remain compatibility aliases for `ReconciliationItem` and `reconcile_document`.

## Evidence review and human action

`app.review.review_reconciliation(report, reviewer=None)` returns a separate `ReviewReport`. The default reviewer checks each citation independently. An optional model reviewer receives one minimized field request at a time. The statuses are `SUPPORTED`, `CHALLENGE`, `INSUFFICIENT_EVIDENCE` and `NOT_REVIEWED`. A non-passing control or a finding other than `SUPPORTED` requires human review. Thus the UI queue can contain more fields than `report.exceptions`. The local quarantine rule returns `NOT_REVIEWED` on every flagged-notice field, even when using `review_item` directly.

The UI takes an explicit `APPROVED`, `NEEDS_INVESTIGATION` or `REJECTED` action and a reason of at least eight characters. Only report success after `app.storage.AuditStore.append(event)` returns a saved `AuditEvent` with its ID. Never overwrite an existing decision. A new decision appends another event and leaves every comparison intact.

* The application derives the audit `document_id` from the notice bytes, expected record and extraction snapshot excluding field timestamps. An uploaded or demo register adds the register hash, sheet, row and any new register holds. A supporting document adds its role, hash, bound fields and primary source reference. This package digest is distinct from the raw file digest on a chunk.
* Each event stores case and package IDs, field, values, currencies, difference, reviewer outcome, source locator, action, actor, reason, UTC time and request ID. Available source, register and quotation SHA-256 values, register locator and chunk ID support later verification. Legacy rows can lack those fields.
* Read with `store.list_events(case_id=case_id, document_id=scope)` and `store.latest_decision(case_id, field, document_id=scope)`. Never reuse a decision across package digests. A repeated non-null request ID for the same case, package and field is rejected.

## Evaluation and observability

`app.evals.run_evaluation(EvaluationConfig(...))` runs production modules and verifies corpus hashes by default. Keep fixture, combined extraction and model-origin metrics distinct. Report model coverage and fallback with conditional accuracy. Isolate control correctness by replaying gold values. Retain failures and denominators, and write generated reports atomically outside version control.

`python -m app.evals.packages` separately replays analyst-selected workbook rows, notice and receipt roles using pinned inputs. The original fixture benchmark still measures the single primary source and canonical record alone.

The retrieval CLI scores recall at ranks 1, 3 and 5 over answerable cases. `app.evals.rag compare` adds exact values including units, verified citation correctness among emitted answers, correct and false abstentions, decoy exposure and resistance, context and latency. Full context has no rank. Report index opening, model warm-up and extra conflict-check context separately. Freeze new sources, expected answers and labels before scoring. Separate the first held-out run from later regression runs.

Use a UUID request ID across validation, extraction, reconciliation and review. A later human action gets a new ID stored with its audit event. Only publish new workflow state when processing succeeds. Public failures use safe catalogue messages and IDs. Keep filenames, evidence, prompts, provider responses, credentials and raw exceptions out of structured stage logs.

## Integration rules

1. Read this contract and [Architecture](ARCHITECTURE.md) before changing a boundary.
2. Extend the existing module and migrate callers, persistence, fixtures, evaluation labels, documentation and tests together when an interface changes.
3. Preserve typed values and evidence. Never invent missing values or treat model output as an approval.
4. Keep fixture evaluation offline. Use real local embeddings for retrieval comparisons and label synthetic results as such.
5. Run the [repository checks](../AGENTS.md#local-verification) before handoff. Browser verification uses `python -m scripts.browser_demo` with Playwright and Chromium installed separately for development.
