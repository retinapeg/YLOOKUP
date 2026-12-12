# FundOps integration handoff

**12 December 2026 · `feature/fundops-integration` → `main`.** The [reviewed application and browser checks](https://github.com/retinapeg/YLOOKUP/commit/e1fb8688ad1128c575353f01bf499defa8876e4d) include the [measured Python application](https://github.com/retinapeg/YLOOKUP/commit/b0b38f52faad620a75023060e85d94eaa2cc92ff). The later changes through `e1fb868` concern UI source selection and Chromium verification. The screenshots in the [guide](../GUIDE.md) come from [the passing Chromium job](https://github.com/retinapeg/YLOOKUP/actions/runs/49009844534).

## Ancestry and decisions

The original heads were fetched and compared before implementation. The integration follows the retrieval handover directly. It can advance the original main by fast-forward. Older side branches were inspected by ancestry, tree and file differences. No history was rewritten.

| Source at inspection | Relationship and disposition |
| --- | --- |
| `main` · `0ce5422` | Merged `d462d09` and the chunking branch through PR #2. Same tree as `5dc9a5a`. |
| `feature/rag-chunking` · `5dc9a5a` | Already on main. Retained the structure-aware page and spreadsheet readers, coordinates and four mixed packs. |
| `feature/rag-retrieval` · `56544f4` | Descends from `0ce5422`. Starting point for this integration, including the ranking plumbing, original tests and long notices. [Leo’s original practice branch](https://github.com/retinapeg/YLOOKUP/tree/feature/rag-retrieval) still has all three stubs. |
| `feature/rag-ingestion` · `db7f0b0` | Diverged from main at `d462d09`. Reused the field-query approach, scoped evidence and decoy checks. Retained the newer structure-aware chunking and hybrid index. |
| `wip/backup-20261123-feature/rag-ingestion` · `68b001e` | Sibling of `db7f0b0` with parent `5b18a5d` and an identical tree. No distinct implementation to import. |
| `feature/small-laptop-product` · `7500220` | One checkpoint note on `9836dc6`, already a main ancestor. The note confirmed the earlier product state. No separate UI implementation was present. |

All four requested locations were inspected read-only before implementation.

* `~/Projects/_archive/YLOOKUP` was at `codex/overnight-1004`, `01ce30c`, sharing `d462d09` with main. Recovered the portable setup, launch flow and tests. Reused the approach of processing an exact source snapshot. Kept the current evaluation and structured logging interfaces.
* `~/Projects/_archive/ylookup-training-data` contained bank-statement enrichment splits of 9,000, 500 and 500 examples. Those labels describe a different task. No data was copied into this corpus or sent to a provider.
* `~/Projects/agent-workflow-orchestrator/tasks/round2/ylookup` and `~/Projects/agent-workflow-orchestrator/tasks/overnight/ylookup` contained six and seven planning documents respectively. The local demo and portability checks reflect useful requirements from those notes. Neither supplied another implementation or an evaluation corpus.

## Interfaces and authority

* `app/retrieval_maths.py` completes cosine similarity, BM25 and reciprocal rank fusion. `app/retrieval.py` verifies cached vectors and evidence, and bounds local model concurrency. The integrated tests retain every hand-worked assertion. Only the opening comment changed. The exercise branch is untouched.
* `ingest_bytes`, `parse_register` and `extract_document(..., content=...)` bind the source bytes. A chosen row has independent evidence. `extract_indexed_document` uses one ranked context per field with a whole-notice veto. `app.ask.ask` is a read-only typed answer or explicit refusal. Search-only additions cannot appear in a citation.
* `extract_supporting_document` binds one optional receipt or second notice. `reconcile_document(..., register_row=..., supporting=...)` keeps the ten notice controls, adds register holds where needed and can append a local supplementary check. No provider gets a supporting file. The application withholds model calls on flagged packages.
* `review_reconciliation` preserves the arithmetic. A person supplies the decision, name and reason. The audit store migrates earlier databases and fingerprints source, register, quotation and package. A changed attachment or newly detected register hold receives a distinct review scope. Retain originals independently.
* `app.evals.packages` checks the real register and related files. `app.evals.rag compare` checks local QA and extraction. The UI accepts matching local reports only. Consult the [callable contracts](../AGENT_CONTRACTS.md) before changing a boundary.

## Verification and limitations

The [evaluation report](../EVALUATION.md) includes the environment, commands, counts and failure analysis. The suite at the application checkpoint passed **841 tests**, all four offline fixture gates and the clean, exception, no-key fallback and audit smoke checks. GitHub Actions also exercised the full browser flow, including hostile uploads and a byte-for-byte receipt download. The [one-command demo](../../README.md#run-the-demo) uses local BM25 by default.

* Existing original fixtures and the first 69 questions were preserved. The [additional split](../../data/evals/heldout/README.md) was frozen before scoring. Replay of `9f1bad6` reproduced all 852 prediction rows. First held-out score was 23/24 per method. The post-inspection result was 24/24.
* Both register-aware modes escalated 17/17 required cases and two extra cases. The original single-notice runner still misses four context-dependent escalations. BM25 marks three missing values for review. Corrupt digits and abbreviated identities remain manual checks.
* The three-document live subscription run failed 2/6 coverage and fallback gates. Direct hosted OpenAI-compatible extraction and review remain untested. No paid infrastructure was added.
* The data are synthetic. This is a local review application. It does not authenticate operators, archive uploaded originals, identify all prompt injections or initiate payments.

Use the [status page](../../STATUS.md) and [failure guide](../FAILURE_MODES.md) for operational limits. Keep local databases, evaluation outputs, credentials and model caches outside commits.
