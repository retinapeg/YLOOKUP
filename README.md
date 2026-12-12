# FundOps Control Room · YLOOKUP

Check a capital call against an investor register, follow a difference to its source, and record a human decision. Ask a separate, read-only question across PDF, TXT, XLSX and CSV files. Every supported answer includes a quotation and a page or cell.

## Run the demo

From the project root with Python 3.11 or 3.12, run

```bash
python3 scripts/demo.py
```

On Windows use `py -3.12 scripts/demo.py`. The launcher prepares a local environment on first use. Open [localhost:8501](http://localhost:8501) and choose **Load Demo Case**. The synthetic demo uses local BM25 search and requires no API key. Installation needs package access. Dense search downloads a small model on first use.

![The Northstar case compares GBP 625,000 in the register with GBP 650,000 in the PDF and flags the due date](docs/images/demo-case.png)

1. **Reconcile** shows the GBP 25,000 overstatement and a deadline two days earlier than the register. Select a field for its source.
2. **Ask documents** answers “When is payment due?” from page 1. Switch to **Current register** and verify the amount in `LP Register!I2`.
3. **Exception Queue** records a reason and a decision. **Audit Log** retains the original arithmetic, reviewer attribution and evidence fingerprints. No action initiates a payment.

The upload workflow also checks ambiguous register rows, calls above the remaining commitment, duplicate notice IDs and receipt shortfalls. [Try the receipt example](docs/GUIDE.md#compare-a-receipt-or-a-second-notice).

## Evidence and results

The [evaluation report](docs/EVALUATION.md) compares the original handover parser, current full-document extraction, BM25, local dense search and hybrid retrieval. On 55 answerable development questions, BM25 and hybrid each retrieved supporting evidence within five results for all 55. Dense search did so for 36. The first independently frozen challenge run scored 23 of 24 for each method, including eight correct refusals.

With analyst-selected register rows and supporting files, both tested reconciliation paths flagged all 17 cases requiring a person and two additional cases. The original single-notice benchmark flagged 13 of 17.

The bounded live probe accepted 17 of 30 fields from the model and failed two coverage checks. All benchmarks use fictional documents. These results do not estimate performance on investor data.

[Workflow and screenshots](docs/GUIDE.md) · [Evaluation](docs/EVALUATION.md) · [Status and limits](STATUS.md) · [Architecture](docs/ARCHITECTURE.md) · [Integration handoff](docs/handoffs/fundops-integration.md)

**Practice branch.** Leo’s [retrieval exercise](https://github.com/retinapeg/YLOOKUP/tree/feature/rag-retrieval) retains the original maths stubs and hand-worked tests. The integrated application contains the completed implementation.
