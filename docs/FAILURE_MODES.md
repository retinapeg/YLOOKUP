# Failure handling

A rejected input leaves the previous completed case on screen. Always check the active investor and source before recording a decision. An unanswered question leaves the reconciliation and audit history unchanged.

## Recover a workflow

| Symptom | What happened | Safe next step |
| --- | --- | --- |
| File rejected | Empty, too large, wrong format, invalid encoding or invalid package structure | Check the [file limits and templates](GUIDE.md#process-a-notice-and-register). Export text and CSV as UTF-8. Renaming a file does not convert it. |
| No readable passages | The PDF may contain only images, or the document may be blank or encrypted | Obtain an approved, text-bearing original. Preserve the old version separately if you use an OCR copy. |
| Register rejected | Required headers, literal amounts or dates are missing or ambiguous. Hidden data, formulas, errors or instruction-like content may also block intake. | Check the exact source with the administrator. Use a verified values-only export and select an active row explicitly. |
| Wrong investor or repeated record ID | A name or identifier can occur on multiple physical rows | Check the sheet, row and investor independently. If the authoritative row is unclear, stop and investigate. |
| Dense search unavailable | Weights have not been downloaded, the model cache is unavailable or the local runtime failed | Use BM25 or full context. For embeddings, retry with a writable local cache and access to the model on first use. |
| Refusal or missing field | No eligible passage, conflicting values, an unsupported question or an ambiguous amount | Read the cited context and originals, specify one fact and an identifier, or try full context. Never substitute a missing amount with zero. |
| Source instruction warning | Potential document-borne instructions triggered quarantine | Inspect the original. The app blocks provider calls for that notice and routes its fields for human review. In QA the reader excludes flagged chunks. A detector cannot prove a document safe. |
| Provider timeout, invalid JSON or unsupported quote | A suggestion failed availability, schema or grounding checks | Check extraction methods and warnings. Local fallback may supply a supported field. Missing evidence stays unresolved. Failed evidence review requires a person. |
| Flagged balance with zero variance | The notice matches the register, but the call exceeds the stated balance or the balance exceeds the legal commitment | Check the cited register cells independently. The notice variance and capacity check are separate. |
| Receipt or second notice unresolved | Identity, currency, reference, amount or ID could not be established | Check that the selected files and row belong together. In **Fund Record**, inspect the supporting evidence and original attachment. |
| Arithmetic break despite evidence confirmation | The reviewer confirmed what the document says. It still differs from the register. | Investigate, then record the human decision and reason. The deterministic variance stays visible. |
| Decision could not be saved | The write failed or SQLite is unavailable | Verify the selected package and its history before retrying. Check disk space and permissions on `FUNDOPS_DB_PATH`. A failed append does not count as a decision. |
| Missing history after reprocessing | The source, selected row, values or extraction trace may differ | Compare original files and package digests. Events remain attached to the package that was actually reviewed. |
| Comparison report unavailable | A local report is missing, unreadable or comes from a different application or dataset version | Regenerate the [local comparison](EVALUATION.md#reproduce-the-comparison) in this checkout. |

## Diagnostic boundaries

`app.errors.WorkflowError` exposes a catalogued code, status, message, request ID, stage and retry flag. For example, the structured error for an invalid workbook is

```json
{
  "error": {
    "code": "malformed_xlsx",
    "status": 422,
    "message": "The spreadsheet could not be read. Check the file and try another copy.",
    "request_id": "c51e6ece-7936-491d-825d-079a75961701",
    "stage": "file_validation",
    "retryable": false
  }
}
```

Streamlit shows a safe message and reference ID for workflow errors. Its `/_stcore/health` endpoint reports process liveness only. Provider connectivity and document validity are checked on demand.

The structured logger accepts an allowlist of stage metadata. Keep document text, filenames, secrets and provider responses out of diagnostic reports. SQLite separately stores sensitive decision values, attribution, reasons, evidence references and fingerprints. Protect it and the original files. SQLite triggers guard normal append-only use. An administrator with database access can still alter the schema.
