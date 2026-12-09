# Synthetic retrieval packs

FICTIONAL - SYNTHETIC DATA. Every fund, manager, investor, company and figure here is invented for software testing.

Each `pack-NN/` holds a six-page `quarterly_report.pdf` (numbered sections, tables, a prior-quarter decoy figure) and a `capital_account.xlsx` (key/value summary, two tables on one sheet, a multi-chunk holdings table, a fee table). `manifest.json` lists each fact, its value and every gold location (file and page, or file, sheet and cell), plus the SHA-256 of each file.

Regenerate byte-identically with `python -m scripts.generate_rag_packs`.
