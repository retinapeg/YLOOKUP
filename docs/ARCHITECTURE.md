# Architecture

FundOps Control Room runs in a local Streamlit process. The analyst can reconcile one notice against a selected investor record or ask for one fact across a document pack. Both workspaces use the same source readers and ranking code. The analyst can also attach a second notice for an ID check or a payment receipt for comparison with the selected register. Only the reconciliation workspace can record a human decision.

## Implemented flow

```mermaid
flowchart TD
    pack["PDF · TXT · XLSX · CSV"] --> source["Validate and hash bytes"]
    source --> chunks["Page spans and sheet ranges"]
    chunks --> scope["BM25 · dense · hybrid · full"]
    scope -->|Question| answer["Cited fact or abstention"]
    scope -->|One notice| fields["Grounded notice fields"]
    source -->|Register| row["Select expected row"]
    fields -->|Observed| controls["Deterministic checks"]
    row -->|Expected| controls
    chunks -->|Optional second file| related["Notice ID or receipt"]
    related -->|Local check| controls
    controls --> review["Independent evidence review"]
    review -->|Control or evidence exception| human["Human decision and reason"]
    human --> audit[("Append-only SQLite history")]

    classDef evidence fill:#edf4fb,stroke:#2f5d8a,color:#172c37
    classDef decision fill:#e7f5ee,stroke:#17634f,color:#103f36
    classDef check fill:#fff3e0,stroke:#936419,color:#4a3413
    class source,chunks,scope,answer,fields evidence
    class row,human,audit decision
    class controls,review check
```

The [diagram source](architecture.mmd) shows the two routes. In the Northstar demo, the app reads the amount from `LP Register!I2` and the due date from `LP Register!M2`. It checks the selected row against the bundled JSON fixture. A mismatch between these fixtures stops the demo. A new register upload requires the analyst to select a physical row. Uploading only a notice keeps the expected record shown on screen.

## Canonical module ownership

| Concern | Implementation | Responsibility |
| --- | --- | --- |
| Domain types | `app/models.py` | Fund records, evidence, answers, controls and audit events |
| Intake | `app/file_handling.py`, `app/ingestion.py` | Validate bytes, read pages and sheets, identify archived or suspect material and retain source coordinates |
| Expected record | `app/register.py` | Parse eligible XLSX or CSV rows with cell evidence independently of the notice |
| Retrieval | `app/retrieval.py`, `app/retrieval_maths.py` | Build an index per pack and rank evidence using BM25, cosine similarity and reciprocal rank fusion |
| Answers | `app/ask.py`, `app/answers.py` | Select context for the CLI and UI, verify a single literal fact or abstain |
| Notice extraction | `app/extraction.py` | Read a PDF or TXT notice, ground field values and retain retrieval traces and warnings |
| Financial checks | `app/normalization.py`, `app/reconciliation.py` | Normalize financial values and compare them with deterministic rules |
| Independent review | `app/review.py` | Assess each field's evidence and identify the cases a person must review |
| Decision history | `app/storage.py` | Append and query document-scoped events in SQLite |
| Failure handling | `app/errors.py`, `app/observability.py` | Provide safe messages, request IDs and structured stage logs |
| Evaluation | `app/evals/` | Validate synthetic sources, replay application code and measure outcomes |
| Workflow | `streamlit_app.py` | Manage session state, display both sources, collect human decisions and show evaluation results |

See [Agent contracts](AGENT_CONTRACTS.md) for callable interfaces, status meanings and migration rules.

## Trust boundaries

### Source evidence

The app validates the filename, supplied MIME type, byte size and structure. It hashes and parses the same byte snapshot. The host never uses an uploaded filename as a filesystem path. Each file is limited to 10 MiB. The question workspace accepts up to eight uploaded files totalling 25 MiB. Readers also bound page counts, workbook dimensions and extracted text.

A page quotation points into normalized page text. A workbook quotation points to a specific cell within a rendered row. Raw bytes remain available in the session for comparison with the rendered evidence. A scanned PDF without a text layer cannot support a quotation. The app has no OCR step. It never evaluates spreadsheet formulas.

Treat all document text, titles, filenames and cells as untrusted. The readers mark detected instructions and archived material before ranking. Detection is heuristic. An archived passage can rank highly and still be ineligible. Question answering skips suspect passages. For notices with a detected instruction the app suppresses both model stages, preserves deterministic findings and routes every field to a person.

### Selection and grounding

BM25 is the default in Streamlit. It and the full-document path work offline after setup. Dense and hybrid search use local FastEmbed weights, downloaded on first use unless cached. Indexing adds terms for search only. A citation must come from the evidence itself.

* **Ask documents** selects passages or reads all chunks. The local reader returns a typed fact with its quotation or a reason for abstaining. It checks for conflicts within the supplied context. A top-five search can omit conflicting evidence elsewhere. Asking about the current register searches the workbook, so name the investor and verify the cell. A question cannot select a control record or write an event.
* **Reconcile** retrieves separately for each of ten notice fields. A deterministic pass over the notice can reject a selected value if other evidence conflicts. It cannot supply a missing value outside that field's retrieved context. Full-document extraction reads the validated notice snapshot directly.
* **Optional providers** can receive source text for extraction or a field and its reconciliation context for review when enabled in Settings. The two switches are independent. Extraction verifies the typed value against the cited source and preserves the actual source line. Method labels and warnings distinguish model output, deterministic fields and fallback.

### Controls and authority

Financial comparisons use `Decimal`, calendar dates and a separate currency control. For example, GBP 650,000 against GBP 625,000 produces a signed variance of GBP +25,000. A reviewer can confirm that the notice really says GBP 650,000. The mismatch remains. An evidence challenge can also escalate a comparison that passed.

When present, a register's remaining commitment caps the call. Ambiguous rows and excess calls trigger human review while preserving the original comparison. A related file supplies only a local duplicate-ID or receipt check. The role is chosen explicitly, and the primary notice keeps its own fields. A flagged instruction in either file blocks both model stages for the package.

A person records a decision and a reason. Even approval leaves the original result and source evidence unchanged. The application has no payment execution path. The UI records a self-reported reviewer name and defaults to “Local reviewer”. It provides no enterprise authentication.

### State and retention

| Location | Contents and lifetime |
| --- | --- |
| Streamlit session | Source snapshots, selected row, indexes, answers and active report. The app publishes a new reconciliation only after all four processing stages succeed. |
| Model cache | Local embedding weights. The shared model is separate from per-session document indexes. |
| Optional `.rag_index/` | File-based indexes used by the evaluation CLI, including passage text and vectors. Keep this directory private and out of version control. |
| SQLite | Human decisions, values, reasons, locators and fingerprints. The default path is `data/fundops.db`. Set `FUNDOPS_DB_PATH` to choose another path. |

The SQLite triggers reject updates, deletes, replacements and correlated duplicate submissions. A database administrator can still change the schema. To verify the digests later, retain the originals separately. Deployment with real data would also need authenticated roles, access controls, protected evidence retention, file scanning and provider governance.

## Evaluation path

`python -m app.evals --mode fixture --fail-on-regression` verifies synthetic source hashes and replays extraction, controls and review without model calls. A separate replay with labelled values isolates control correctness from upstream extraction errors. `python -m app.evals.packages` replays the register-aware workflow using the supplied source, attachment role and row selections, including the two additional labelled controls. Model runs report coverage and fallback separately.

`python -m app.evals.rag compare --embedder fastembed --heldout` compares BM25, dense, hybrid and full context using the local application readers. It separates QA and notice extraction, keeps the frozen challenge split separate, and reports retrieval, citation, numerical, abstention and decoy outcomes. Context measurements include repeated retrievals and show the additional notice conflict check separately. These tests describe the synthetic cases only.
