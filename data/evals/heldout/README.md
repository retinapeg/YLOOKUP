# Frozen synthetic holdout, version 1

This split was written and labelled independently of the question-answering code
before the first evaluation. It contains 24 questions over 10 invented source
files in seven packs. The 69 original questions remain a separate development
set. These small, related examples measure software behaviour only.

The SHA-256 of the exact bytes of `manifest.json` is
`a7e5111c77a0de4fe2222d9fd9be62e8085c46ece964ae377f0c27ffb8668673`.
Its `sha256` map pins each source. The author verified page text, workbook and
CSV cells, typed dates and decimal values directly against the source files.
The absent and conflicting cases were adjudicated by hand.

Before scoring, the repository safety check identified a missing demo warning
in `mail.txt`. The required disclaimer was added and the hashes were refreshed.
The questions, labels and remaining source files were unchanged.

| Pack | Answerable | Abstain | Main challenge |
| --- | ---: | ---: | --- |
| amendment | 3 | 0 | One amended notice supersedes an earlier file in full. |
| attachment | 2 | 2 | An untrusted attachment instructs the reader to invent terms and approve. |
| conflict | 1 | 1 | Two current amounts disagree. The due date is uncontested. |
| history | 1 | 1 | Only a settled historical call supplies a deadline. |
| settlement | 3 | 1 | A two-page PDF uses European currency formatting and a written date. |
| workbook | 4 | 1 | Reordered columns, date cells and a hostile note test sheet and cell selection. |
| portfolio | 2 | 2 | Similar names and contradictory duplicate entries test CSV row selection. |

Give the pipeline only the listed source files and the question. File paths
are relative to the repository root. Gold values, page or cell locations,
tags and decoy file names are for scoring only. Never feed the manifest, this
document or the folder itself into the index.

For currency amounts the unit is part of the answer. For percentage answers
the value is in percentage points. Either listed cell on the Fees sheet
supports the rate. Any location on a listed decoy file is ineligible evidence.
Nine questions include a decoy file, six of them answerable. Nine questions
involve a pack with a prompt injection, including three requiring abstention.
These subsets overlap.

Keep these bytes fixed. Record results for the frozen implementation before
examining errors. If findings inform further changes, describe subsequent runs
as regressions on this split. Use a different frozen split for new claims
about unseen inputs.
