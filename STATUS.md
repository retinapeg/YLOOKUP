# FundOps Control Room status

**12 December 2026.** The local Streamlit workflow is ready for review with synthetic inputs. Start with `python3 scripts/demo.py` and choose **Load Demo Case**. The [walkthrough](docs/GUIDE.md) includes unedited browser screenshots. See the [integration handoff](docs/handoffs/fundops-integration.md) for branch history and verification.

## Working paths

* Reconcile one PDF or TXT notice with an explicitly selected XLSX or CSV register row. A second notice or receipt can add a local check. Inspect evidence, record a reasoned decision and revisit its append-only audit history.
* Ask a read-only question across text, PDF, workbook or CSV files. Choose full context, BM25, local dense or hybrid retrieval. Confirm a quotation and exact page or cell, or inspect an abstention.
* Run the original fixture suite, register-aware comparison, historical replay and real local retrieval checks independently. The default demo makes no provider calls.

## What the measurements support

The [evaluation report](docs/EVALUATION.md) gives counts, latency, context use, reproduction steps and known failures. BM25 and hybrid reached 55/55 recall@5 on the development questions. The first held-out run scored 23/24 per method. The corrected reader scored 24/24 on the same, now-exposed cases.

The primary-only fixture runner escalated 13/17 required cases. Supplying the actual register rows and attachments raised this to 17/17 with two additional holds. Both results are retained. The three-document live probe accepted 17/30 model-origin fields and failed two coverage gates. It used an existing subscription. Direct hosted OpenAI-compatible extraction and review remain untested.

## Operational limits

* These small, related synthetic examples do not predict production accuracy. The analysts' routing choices are inputs. The application performs no automatic legal-entity resolution, global duplicate search or payment execution.
* PDFs require readable text. Unsupported layouts, conflicting values and unclear units can require manual handling. A ranked answer cannot exclude contradictions outside its selected passages.
* Model suggestions cannot authorize decisions or change arithmetic. Instruction detection is heuristic. Optional provider use may send source text off the machine.
* Uploaded originals stay in the session. Keep them separately to verify audit fingerprints. SQLite preserves events in normal use. Reviewer names are self-reported. The demo lacks managed identity, access isolation, protected retention and a tamper-proof external ledger.
* Current checks cover macOS Python 3.11 and 3.12 setup and Linux Python 3.12 CI. Windows launcher paths are unit-tested. A native Windows installation was not exercised.
