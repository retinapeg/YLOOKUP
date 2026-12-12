# FundOps Control Room guide

Use fictional inputs for the walkthrough. The local audit database stores decision values, reviewer names and notes. It does not archive the uploaded binaries. Keep the exact original files if you will need to verify a decision later.

## Start and stop

Use Python 3.12 if available. Python 3.11 is also supported. From the repository root, run one command.

```bash
python3 scripts/demo.py
```

On Windows use `py -3.12 scripts/demo.py`. On a system with Make, `make demo` calls the same launcher. It creates or reuses `.venv`, installs the checked-in dependencies if needed and starts Streamlit on localhost. Installation requires access to the package index. Once installed, the default workflow works offline without model credentials.

Open the printed URL, usually [localhost:8501](http://localhost:8501). Stop the server with Ctrl+C. To use a different port, append `--server.port=8502`. The separate commands `python3 scripts/setup.py` and `python3 scripts/run.py` let you prepare a machine ahead of time and launch without installation.

![Welcome screen with a fictional PDF and workbook package](images/welcome.png)

## Follow a discrepancy

1. Choose **Load Demo Case**. The notice and register are the [Northstar package](../data/demo/northstar_growth_fund_ii/). **Load Clean Match** opens a separate case with no exceptions.
2. Under **Reconciliation Results**, select the capital call. The register expects GBP 625,000 in `LP Register!I2`. The incoming PDF says GBP 650,000 on page 1. The signed variance is GBP +25,000. The notice also moves the deadline from 30 September 2026 in `M2` to 28 September 2026.
3. Open **Fund Record** to inspect register cells or download either original. **Extraction Ledger** shows typed values, source lines, field methods and ranked passages for indexed extraction. An uncalibrated extraction score is only a review aid.
4. Select **Exception Queue**. A supported finding means the source really states the observed value. The discrepancy still requires a person. Enter a reason of at least eight characters and a reviewer name. Choose **Needs investigation**, **Approved** or **Rejected**. The name is self-reported.
5. In **Audit Log**, inspect the action, original variance, reason and source references. The saved decision changes the review status. The original mismatch stays visible. No model or UI action sends payments.

![A human reviews the source, control variance and evidence finding before recording a decision](images/review.png)

![The audit log shows a saved investigation while the controls still show the original difference](images/audit.png)

Reloading the same evidence and extraction restores its decisions. Changing source bytes, expected values, register row, supporting file, extraction or ranked trace can change the package digest. The UI shows up to 200 most recent events for the selected case and digest. Older events remain in SQLite. The default database is `data/fundops.db`. Set `FUNDOPS_DB_PATH` before launch for a separate database. Keep the database and any local reports private.

## Process a notice and register

Choose **Upload Document**. Add one text-bearing PDF or UTF-8 TXT notice, then an optional XLSX or UTF-8 CSV register. A notice alone uses the expected record displayed in the form. On a fresh session this is the bundled Albion record. Supply the intended register to avoid comparing unrelated records.

* Use **Download register template** or the [CSV example](../data/demo/northstar_growth_fund_ii/investor_register.csv). The register must have one visible worksheet or a visible sheet named `LP Register` in a visible multi-sheet workbook. The first non-empty row is the header.
* Include `record_id` or `case_id`, plus `fund_name`, `investor_name`, `commitment_amount`, `capital_call_amount`, `call_date`, `due_date`, `currency` and `document_type`. Use `bank_account_reference` and `management_fee` when applicable. Supply `remaining_commitment_amount` to check the call against the undrawn balance. The app can flag an excess even if the register and notice agree. If `record_status` is present, only `ACTIVE` rows are eligible.
* Use literal amounts, unambiguous grouping, three-letter currencies and ISO dates or native date cells. The register rejects formulas, error cells, conflicting units and ambiguous short amounts like `625.005`. A typed numeric workbook cell can express fractional cents exactly.
* **Select the authoritative row** by physical row, record ID and investor. A document or model cannot select it for you. Rows with matching identifiers can still require investigation after selection. Choose **Extract & reconcile**. If validation fails, the previous completed package remains active.
* Use **Settings** to select the context for the next load. BM25 is the default. Full document reads the entire notice, and dense and hybrid use local embeddings. Reprocess after changing settings.

The file limit is 10 MiB per input and 500 pages per notice. Scans need an existing text layer. XLSX intake limits the workbook to 32 sheets, 50,000 rows per sheet, 256 columns and 250,000 grid cells overall. Hidden content, unsupported coordinates and lossy dates are rejected. Read [failure handling](FAILURE_MODES.md) for recovery steps.

## Compare a receipt or a second notice

Under **Upload Document**, use **Supporting check (optional)** to add one related PDF or TXT file. These checks run locally. They preserve the original notice comparison. Select only files that belong together.

* **Compare a payment receipt** checks the investor, reference, currency and amount against the selected register. Use a current document titled `Payment Receipt` with a receipt ID, investor name, payment reference and an explicit receipt amount in GBP, USD or EUR. Missing or conflicting evidence, including an unverified currency, requires human review.
* **Check another notice ID** compares two labelled notice IDs and the source hashes. A repeat or unverifiable ID requires review. A different ID establishes only that these two IDs differ. No other documents are searched. A superseded notice can supply an ID for this check but cannot supply the current call amount.
* **Fund Record** lists verified lines and offers the original supporting file. **Download exact source document** on an exception returns the file that supplied that observation. An attachment changes the package digest. Review does not carry across packages.

To reproduce the settlement check, select the [notice](../data/evals/notices/cc-027_payment_receipt_shortfall.txt), the [register](../data/evals/investor_register.xlsx) and row 30, `REC-CC-027-A`. Choose **Compare a payment receipt** and add the [receipt](../data/evals/notices/cc-027_payment_receipt_shortfall_receipt.txt). The notice agrees with the register. The receipt is GBP 20 short.

![Receipt check showing a GBP 20 shortfall and a link to the exact supporting source](images/receipt.png)

## Ask for one fact

Choose **Ask documents**. Pick the current notice, the whole current register, a synthetic package, or up to eight uploaded files totalling at most 25 MiB. Give different files distinct basenames. Where several investors or reporting periods appear, identify one explicitly.

| Evidence | Example question | Expected evidence |
| --- | --- | --- |
| Northstar notice | What is the capital call amount? | GBP 650,000.00 on page 1 |
| Current Northstar register | What is the capital call amount for Alderstone Civic Pension Partnership? | GBP 625,000.00 in `LP Register!I2` |
| Quarterly report + workbook, pack-01 | What is the fair value of Sedge Networks Ltd? | GBP 3,195,819.20 in `Holdings!D3` |
| Northstar notice | Who is the auditor? | Explicit refusal, no citation |

**Verify citation** highlights the quoted text in its source passage. **Inspect ranked evidence** lists hits and ranks, including material excluded from answers. A page offset indexes normalized text, starting at zero and excluding the end position. A spreadsheet quote is a rendered row with an exact cell locator. Check the original workbook for formatting and stored values.

![A PDF answer with its original passage and precise highlight](images/ask-documents.png)

![A named portfolio holding with its workbook and cell citation](images/workbook.png)

Changing the search method keeps the submitted question and clears the previous result. Submit again to compare evidence. BM25, dense and hybrid retrieve up to five passages. Full document checks all available chunks. The reader handles stated facts only and can miss a contradiction outside a retrieved set. Use full context and inspect the original before relying on an amount. Search cannot update the register, reconciliation or audit log.

## Command line and model settings

To use the following commands, activate the prepared environment with `source .venv/bin/activate` on macOS/Linux or `.venv\Scripts\Activate.ps1` in PowerShell. Alternatively invoke `.venv/bin/python` or `.venv\Scripts\python.exe` directly.

```bash
python -m app.ask "When is payment due?" data/demo/northstar_growth_fund_ii/capital_call_notice.pdf
python -m app.ask "What is the fair value of Sedge Networks Ltd?" data/rag_packs/pack-01 --mode hybrid --json
python -m app.ask "Who is the auditor?" data/demo/northstar_growth_fund_ii/capital_call_notice.txt
```

An answer exits with 0, a refusal with 1, and an input or processing error with 2. Use `--mode bm25`, `dense`, `hybrid` or `full` and optionally `-k 1` through `-k 20` for ranked methods.

* The first dense or hybrid request downloads BGE weights to `.cache/fastembed` or `FASTEMBED_CACHE_PATH`. Once cached, `HF_HUB_OFFLINE=1` allows disconnected runs. The search reader never sends a question to a hosted model.
* Optional extraction and evidence review each require explicit selection under **Settings** and an `OPENAI_API_KEY` in the server environment. `OPENAI_MODEL` and `OPENAI_BASE_URL` can select a compatible endpoint. See [the environment template](../.env.example). Export settings before launch. The launcher does not load `.env`.
* Enabling provider access sends text to that provider and can consume paid usage. Use only approved material. Indexed extraction can request individual fields. Review can make a call for each applicable field. A flagged instruction blocks these calls for the notice. Pattern detection cannot identify every hostile document.
* **Evals** runs the synthetic fixture check locally. Its retrieval section displays a compatible local `.rag_index/comparison.json` when present. Follow the [evaluation report](EVALUATION.md) to generate it and interpret the results.

## Verify the build

```bash
python -m pytest -q
python -m app.evals --mode fixture --fail-on-regression
python -m scripts.smoke_demo
python -m app.evals.packages
```

The optional browser test runs a temporary local server with a disposable audit database and synthetic inputs. Install Playwright only in a development environment. The same script produces the unedited screenshots in this guide.

```bash
python -m pip install playwright==1.66.0
python -m playwright install chromium --only-shell
python -m scripts.browser_demo --output .cache/screens
```

[Small laptop](images/laptop.png) · [Mobile landing screen](images/mobile.png) · [Architecture](ARCHITECTURE.md#implemented-flow) · [Interface contracts](AGENT_CONTRACTS.md) · [Technical FAQ](TECHNICAL_FAQ.md)
