# Integration contracts

[Agent contracts](AGENT_CONTRACTS.md) defines the callable interfaces, evidence requirements, status meanings and migration rules. [Architecture](ARCHITECTURE.md#implemented-flow) shows the two workflows.

| Task | Entry point | Result |
| --- | --- | --- |
| Read a document | `ingest_bytes` or `ingest_document` | `IngestedDocument` with source hash and located chunks |
| Select a register row | `parse_register` followed by explicit selection | `RegisterRow` with a `FundRecord` and cell evidence |
| Index a pack | `local_index` | `HybridIndex` |
| Ask a question | `ask` | `AnswerResult` with cited fact or abstention, context and ranks |
| Extract a notice | `extract_indexed_document` or `extract_document` | `ExtractedDocument` |
| Bind an optional second notice or receipt | `extract_supporting_document` | `SupportingEvidence` with both file hashes and exact local quotations |
| Compare values | `reconcile_document` | `ReconciliationReport` |
| Review support | `review_reconciliation` | `ReviewReport` |
| Record a human action | `AuditStore.append` | Persisted `AuditEvent` |

Preserve the original evidence throughout. Models may interpret text. Deterministic controls own arithmetic and exception status. Only a human can record a decision, and that decision leaves the original comparison intact.
