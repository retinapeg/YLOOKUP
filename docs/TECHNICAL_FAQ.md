# Technical FAQ

## Why does search start with BM25?

In the [local development comparison](EVALUATION.md#retrieval-and-questions), BM25 returned a supporting passage first for 44 of 55 answerable questions. Hybrid found 24 first. Both reached 55 within five. BM25 works on a laptop without downloading weights. **Settings** controls the next reconciliation, and **Ask documents** has a separate method picker for the current question.

## When does retrieval help?

For these questions, BM25 and hybrid inspected about a fifth of the full text. Processing ten notice fields independently repeated chunks and required a second pass to detect disagreements. Full-document extraction was faster and inspected fewer words on the twelve long notices. The extraction ledger makes each field's retrieval trace inspectable.

## What counts as evidence?

For text and PDF, inspect the quotation, one-based page and exact span in normalized page text. For a spreadsheet, inspect the rendered row and its source sheet and cell. File hashes identify the original bytes. Index-time terms help search but cannot be quoted. If a question could refer to two different calls, investors or dates, include the selector explicitly.

**Verify citation** lets you inspect the supporting occurrence. A top-five answer can miss a conflicting statement elsewhere. Use full context to check a disputed answer, then inspect the originals. Questions cannot update the control record or audit history.

## What happens to Excel amounts?

The register importer reads literal XLSX or CSV rows. Check the selected source and row, such as Northstar `LP Register!I2` for the expected call and `LP Register!M2` for the deadline. The adapter reads stored numeric literals for money because formatting can hide a fractional-cent difference. It warns on certain Excel serialization tails and rejects ambiguous or lossy inputs. It uses openpyxl's internal worksheet source reader and fails closed if that interface changes. The spreadsheet precision tests cover this dependency.

## Can an AI confirm a payment?

No. The local reader or an optional extractor supplies grounded observations. Python compares typed amounts with `Decimal`, checks currencies separately and compares actual calendar dates. Evidence review can request scrutiny of a passing field. It cannot erase a discrepancy. Only a person records a decision with a reason. Even an approval leaves the calculation unchanged. There is no payment or spreadsheet writeback operation.

## How does the app handle hostile documents?

It validates the input, preserves the original locations, detects suspect instructions before selecting evidence and blocks provider calls for flagged notices. Local controls remain visible and require a person. Uploaded text is treated as data. Model suggestions must pass schema, literal evidence and conflict checks. Retrieval scores grant no authority. The [evaluation](EVALUATION.md#frozen-challenge) includes malicious attachments, workbook notes and decoys. Pattern matching cannot exhaust all attacks.

## Where does my data go?

Default processing is local. The one-time installer needs package access and dense search may download weights. Explicit provider settings can send text to a configured external service. Session state holds uploads. The audit database retains sensitive values, reasons, reviewer names and fingerprints. Optional CLI indexes contain passages and vectors. Keep those files private and retain originals separately to verify past decisions.

The app is intended for local demonstration on synthetic inputs. It has no identity service, tenant separation, protected document archive, managed retention, malware scanning or independent external audit ledger. Reviewer names are self-reported. The analyst selects a row and any related file. Receipt and duplicate-ID checks cover one pair at a time. The application does not discover related files automatically. See [failure handling](FAILURE_MODES.md) and the [handoff](handoffs/fundops-integration.md).
