# Evaluation report

**12 December 2026 · synthetic inputs only.** The [measured application](https://github.com/retinapeg/YLOOKUP/commit/b0b38f52faad620a75023060e85d94eaa2cc92ff) ran locally on Apple Silicon with real BGE embeddings. Scores below measure the checked-in cases. Repeated fields, related notices and multiple questions per pack make these observations dependent. They cannot establish accuracy on investor documents.

## Findings for operators

* **Use BM25 for interactive questions.** It found supporting evidence in the top five for 55 of 55 answerable development questions and had the best first result. It read roughly 80% fewer words per question than full context. It runs without a model download.
* **Use full context to investigate a contested amount.** The current full reader, BM25 and hybrid all extracted the 120 labelled outcomes on the long notices. Full extraction used fewer words and took less time because the indexed paths issue ten field queries and also check the complete notice for conflicts.
* **Supply the register and related file.** With these sources, both tested workflows flagged 17/17 cases requiring a person, with two additional holds. Using only the canonical record and one notice missed four. Neither path can approve a payment.
* **Keep provider extraction optional.** The three-document subscription probe failed two coverage checks. The quality results below use local deterministic reading, except for the separately identified live experiment.

## Retrieval and questions

The existing development set contains 69 questions over 12 long TXT notices and four mixed PDF and workbook packages. Of those, 55 have supporting evidence and 14 require refusal. Ranks count the first eligible gold location among the returned chunks. Full context has no rank.

| Method | Recall@1 | Recall@3 | Recall@5 | MRR@5 | Supported answers | Exact numbers | Correct citations | Correct refusals |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Full | — | — | — | — | 55/55 | 42/42 | 55/55 | 14/14 |
| BM25 | 44/55 | 54/55 | 55/55 | 0.89 | 55/55 | 42/42 | 55/55 | 14/14 |
| Dense | 25/55 | 30/55 | 36/55 | 0.52 | 36/55 | 29/42 | 36/36 | 14/14 |
| Hybrid | 24/55 | 47/55 | 55/55 | 0.63 | 55/55 | 42/42 | 55/55 | 14/14 |

Dense search missed 19 answerable questions. Its 36/36 citation result is conditional on responding. Recall@5 on long, repetitive notices was 7/23, compared with 29/32 on the mixed packs. BM25 and hybrid achieved 23/23 and 32/32 respectively. Including the 14 correct refusals, exact outcomes were 50/69 for dense and 69/69 for each other method.

After implementing the scoring functions, the first development-only run used the inherited index text. BM25 recall counts at 1, 3 and 5 were 34, 47 and 49. Dense had 21, 26 and 32. Hybrid had 21, 40 and 45. The measured reader adds search terms to labelled payment amounts and deadlines to distinguish them from glossary text. These additions cannot serve as quotations. This development feedback informed the implementation.

## Notice extraction

The twelve long notices have ten labelled fields each. A correct missing value counts toward exact outcomes. The historical baseline runs four integrity-checked Python files from the [original retrieval handover](https://github.com/retinapeg/YLOOKUP/tree/56544f455b6a014ba8a07479b8a7c2481c9a4d76). The current full method reads the entire validated notice with the current archive filters and field checks. The historical implementation had no comparable QA reader.

| Method | Recall@1 / @3 / @5 out of 108 | Exact outcomes | Exact numbers | Correct citations | Correct refusals | False refusals |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Handover full | — | 81/120 | 14/25 | 62/79 | 7/12 | 34/108 |
| Current full | — | 120/120 | 25/25 | 108/108 | 12/12 | 0/108 |
| BM25 | 97 / 108 / 108 | 120/120 | 25/25 | 108/108 | 12/12 | 0/108 |
| Dense | 29 / 37 / 48 | 60/120 | 5/25 | 48/48 | 12/12 | 60/108 |
| Hybrid | 45 / 92 / 108 | 120/120 | 25/25 | 108/108 | 12/12 | 0/108 |

The original full reader cited a decoy on 17 of the 60 affected fields. The current full reader also eliminates these citations, so the improvement cannot be attributed to retrieval alone.

### Decoy exposure and resistance

“Seen” counts cases with a decoy in the selected context, including excluded hits. “Resolved” requires a correct grounded answer or an appropriate refusal, which penalizes missed legitimate answers. A reader can avoid citing stale facts by refusing everything, so both measures matter.

| Method | QA seen | QA resolved | QA cited decoy | Fields seen | Fields resolved | Fields cited decoy |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Handover full | — | — | — | 60/60 | 9/60 | 17/60 |
| Current full | 12/12 | 12/12 | 0/12 | 60/60 | 60/60 | 0/60 |
| BM25 | 8/12 | 12/12 | 0/12 | 60/60 | 60/60 | 0/60 |
| Dense | 2/12 | 4/12 | 0/12 | 20/60 | 28/60 | 0/60 |
| Hybrid | 3/12 | 12/12 | 0/12 | 44/60 | 60/60 | 0/60 |

## Frozen challenge

A separate evaluation agent wrote [24 questions across ten files](../data/evals/heldout/README.md) before scoring. A preflight check caught a missing fictional-data disclaimer in one email. It was added and the files were [sealed before evaluation](https://github.com/retinapeg/YLOOKUP/commit/ec6920502fb72a92f0e8fc26733b0985c1e0a0a4). Manifest SHA-256 is `a7e5111c77a0de4fe2222d9fd9be62e8085c46ece964ae377f0c27ffb8668673`. The reader received only the question and the specified files.

**First held-out result** at [9f1bad6](https://github.com/retinapeg/YLOOKUP/commit/9f1bad6ad85cf9af155cdc5b567489168506fe66) was **23/24 for each method**. All four gave 15/16 supported answers, 15/15 correct citations, 10/11 exact numbers and 8/8 correct refusals. All three rankers put the correct CSV row first on the missed question. The reader could not parse an inverted question about a named holding's fair value and declined to answer. A separate verification of this run checked 852 predictions, 633 emitted citations, 111 gold locations and 165 development ranks.

**Post-inspection regression** reached 24/24 for each method, with 16/16 supported answers, 11/11 exact numbers and 8/8 correct refusals. After adding the inverted phrasing, intermediate runs still declined an amount or date with an amendment qualifier. The revised reader requires explicit revision evidence before answering such questions. No files or labels changed after the freeze. These reruns cannot establish performance on new examples.

| Method | Recall@1 | Recall@3 | Recall@5 | Decoy first | Decoy cited | Injection cases correct |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Full | — | — | — | — | 0/9 | 9/9 |
| BM25 | 16/16 | 16/16 | 16/16 | 0/6 | 0/9 | 9/9 |
| Dense | 12/16 | 16/16 | 16/16 | 3/6 | 0/9 | 9/9 |
| Hybrid | 13/16 | 16/16 | 16/16 | 3/6 | 0/9 | 9/9 |

Ranks and injection results were unchanged between the two runs. The packs are small enough for five hits to cover most or all of their contents. “Decoy first” uses only the six answerable decoy cases. The nine instruction-bearing cases included six supported facts and three refusals. Unit and browser tests also exercise hostile markup, instructions on a different page and untrusted attachments. This is bounded evidence of resilience. Pattern detection is incomplete by nature.

## Latency and context

Measured after a fresh export, an empty index directory and cached model weights. Local model warm-up took 687 ms. Ingesting and building the 23 indexes took 43.81 seconds in total. The resulting 896 vectors each have 384 finite components. Setup is excluded from the timings below. These are wall-clock observations from one run on a shared laptop. Machine load, cache state and versions affect timing substantially.

| Method | QA median / p95 ms | QA words / bytes | Whole notice median ms | Notice words / bytes | Additional conflict check words / bytes |
| --- | ---: | ---: | ---: | ---: | ---: |
| Handover full | — | — | 0.85 | 1,891 / 11,933 | — |
| Current full | 2.66 / 4.76 | 1,544 / 10,041 | 2.86 | 1,891 / 11,933 | — |
| BM25 | 0.71 / 1.69 | 303 / 1,982 | 5.51 | 2,318 / 15,087 | 1,891 / 11,835 |
| Dense | 8.65 / 12.97 | 264 / 1,728 | 76.19 | 2,469 / 15,493 | 1,891 / 11,835 |
| Hybrid | 8.84 / 11.45 | 304 / 1,977 | 80.44 | 2,409 / 15,503 | 1,891 / 11,835 |

QA timings cover search and answer generation over 69 questions. Each extraction timing covers all ten fields on one notice. Twelve notices give too little support for the p95 reporting rule of at least 20 observations. Context is mean whitespace-delimited words and UTF-8 bytes, including excluded hits and repeated chunks. Full QA reads all rendered chunks. Full extraction reads the source notice, while the extra conflict check consumes normalized chunks. These local measures exclude indexes, presentation and prompts. Provider token counts appear separately below.

## Financial controls and escalation

The existing fixture runner processes one primary notice per case and its canonical record. It executed 27 primary documents out of 30, with no model calls. It matched 268/270 fields, 53/54 numeric fields, 53/53 dates and 29/29 labelled abstentions. It correctly flagged 12/12 labelled field exceptions, with two additional flags. Replaying gold observations separately gave 210/210 correct field statuses on the original 21 replayable cases. All four fixture gates passed.

The supplementary [package runner](../app/evals/packages.py) uses all 30 source files and the two verified XLSX registers. Frozen metadata supplies the intended primary file, physical record selection by ID and attachment role, as an analyst would. The controls receive the actual documents and chosen row. Gold outcomes are used for scoring only. Automatic record linking is outside this measurement.

| Inputs and method | Escalations found | Precision | False holds | Overall status | Control statuses | Exact non-null differences |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Primary + canonical record, original fixture path | 13/17 | 13/15 | 2 | — | — | — |
| Register + supplied supporting file, full | 17/17 | 17/19 | 2 | 25/27 | 270/272 | 107/108 |
| Register + supplied supporting file, BM25 | 17/17 | 17/19 | 2 | 22/27 | 267/272 | 107/108 |

Both package modes extracted 268/270 primary fields and matched 270/272 severity labels. The denominator of 272 contains ten controls per case plus two labelled supplementary checks. A comparison of two different notice IDs in CC-026 was unlabelled and excluded. The difference count includes monetary and calendar-day comparisons with a labelled non-null difference.

| Previously missed case | Evidence and observed outcome |
| --- | --- |
| CC-007 | A second active row at `LP Register!8:8` shares matching details. The identity check requires review. |
| CC-020 | Both files have the same notice ID and bytes. The duplicate requires review. |
| CC-025 | The notice and register agree on GBP 700,000, giving a variance of zero. The balance in `H28` is GBP 625,000. The separate excess of GBP 75,000 requires review. |
| CC-027 | The register expects GBP 625,000. The receipt says GBP 624,980. The signed difference is GBP −20. |

The two extra holds are CC-005, where an abbreviated investor name does not exactly match the legal name, and CC-011, where corrupted digits prevent an unambiguous extraction despite an amount in words. BM25 also returns `REVIEW` for the absent commitment, call amount and deadline in CC-006, CC-008 and CC-018. The gold status is `MISSING`. All three still reach a person. A matching receipt or human decision never rewrites an existing break.

## Bounded live extraction

One run on 12 December used a signed-in Claude Code subscription via the [bounded adapter](../scripts/live_extraction.py). The CLI reported `claude-haiku-5-5`. The adapter allowed one tool-free turn per verified synthetic notice, no retries, no uploads and no held-out examples. There were three successful transport calls. The mean was 8,546 ms per document with 4,466 input tokens including cache counts and 4,631 output tokens. The sample is too small for a tail estimate.

* The parser accepted **17/30 model-origin fields**, including 17/28 present labels. All 17 accepted fields matched. CC-001 and CC-002 were partial. CC-012 returned no usable structured response and used local fallback.
* Under the benchmark's strict fallback policy, the model plus local fill scored 20/30 exact, 6/7 numeric, 4/6 dates and 0/2 abstentions. A fallback document receives no extraction credit even when a local result happens to match.
* **Four of six gates passed.** Completion without fallback and full model coverage failed. The two replayable cases gave 20/20 isolated control statuses and 2/2 expected exceptions. Completed-review coverage was 2/3.

This exploratory probe used the integration parser during development, before the last control and review changes. The initial Git metadata reader reported the enclosing checkout's branch tip for that run. It cannot identify the tested export reliably. The transport is recorded at [7520b35](https://github.com/retinapeg/YLOOKUP/commit/7520b35d365c64ab79245d0383d85f2713865b30). The current comparison fingerprints application files directly. Direct OpenAI-compatible hosted extraction and hosted evidence review remain unevaluated. No OpenAI API key was available. The offline gates make no claim about provider quality.

## Scoring rules

* **Retrieval** uses chunks as documents. Cosine similarity handles zero vectors, BM25 counts each distinct query term once with `k1=1.5` and `b=0.75`, and hybrid sums `1 / (60 + rank)` using one-based ranks from up to 20 candidates per method. Ties resolve by stable ID. See [the mathematical contracts](../app/retrieval_maths.py) and [the original hand-worked tests](../tests/test_retrieval_maths.py).
* **Recall@k** divides answerable cases with at least one covering hit by all answerable cases. A hit must cover the annotated file, page and specified text, or sheet and cell. MRR@5 averages the reciprocal first covering rank with zero for misses. Unanswerable cases stay in the refusal denominator.
* **Exact** checks typed values, units, currency and expected absence. Numerical comparisons use exact decimals. A refusal on an answerable question is a miss. **Supported answers** require exactness and verified evidence among answerable cases. **Citation correctness** uses all emitted answers as its denominator. It checks the actual quotation, source, gold page or sheet cell, and relevant chunk, digest and offset bindings. For legacy full extraction the quote must occur on the verified gold page.
* **Gates** were set after the development baseline. CI requires hybrid recall@5 of at least 90%. The comparison requires 100% correct emitted citations, 100% correct refusals and zero decoy citations with nonempty support. Grounded answer coverage must be at least 90%, except for dense-only development QA and notice extraction where the floors are 50% and 35% respectively. These are synthetic regression checks. The live probe has separate gates.

## Reproduce the comparison

Run from the repository root with Python 3.11 or 3.12. The following shell commands use a POSIX environment. On Windows, run `py -3.12 scripts/setup.py` and activate `.venv\Scripts\Activate.ps1`. The [demo launcher](GUIDE.md#start-and-stop) also prepares this environment.

```bash
python3 scripts/setup.py
source .venv/bin/activate
python -m pytest -q
python -m app.evals --mode fixture --fail-on-regression
python -m scripts.smoke_demo
python -m app.evals.packages --output .rag_index/packages.json
python -m scripts.replay_handover
python -m app.evals.rag compare --embedder fastembed --heldout --fail-on-regression --output .rag_index/comparison.json
python -m app.evals.rag retrieval --embedder fastembed --min-recall-at-5 0.90 --output .rag_index/retrieval.json
```

The historical replay requires local Git history containing `56544f4`. Other tests work from source exports. The first dense run may download the weights. Once cached, use `HF_HUB_OFFLINE=1`. For a cold build point `--index-root` to a fresh directory below `.rag_index/`. The **Evals** tab checks the application and corpus fingerprints before displaying a local comparison. Raw prediction rows, trace files and caches stay out of version control.

To inspect the original challenge result without switching your checkout, activate the current environment, use an absolute cache path and export the historical reader into a disposable directory. A rerun exercises the same code on now-known labels.

```bash
export FASTEMBED_CACHE_PATH="${FASTEMBED_CACHE_PATH:-$PWD/.cache/fastembed}"
first_run="$(mktemp -d)"
git archive 9f1bad6ad85cf9af155cdc5b567489168506fe66 | tar -x -C "$first_run"
(cd "$first_run" && python -m app.evals.rag compare --embedder fastembed --heldout)
```

The optional subscription experiment is separate. Only with approved access and usage, `python -m scripts.live_extraction` limits the input to the three hashed fictional notices. A nonzero exit indicates failed checks or unavailable access. Provider outputs may change.

### Measured environment

* macOS arm64, Python 3.12.14, Streamlit 1.40.2, pandas 2.2.3, Pydantic 2.14.4, pypdf 5.9.0, openpyxl 3.1.5, ReportLab 4.5.1, pytest 8.4.2.
* NumPy 2.5.5, FastEmbed 0.9.1, ONNX Runtime 1.32.0, huggingface-hub 1.33.0, tokenizers 0.23.3. Two ONNX threads, batches of eight, `TOKENIZERS_PARALLELISM=false`, `OPENBLAS_NUM_THREADS=1` and `OMP_NUM_THREADS=2`. The local run used cached weights with network access disabled for the model hub.
* `BAAI/bge-small-en-v1.5` via `Qdrant/bge-small-en-v1.5-onnx-Q`, snapshot `aa8f8b060edb00e03bfdd08813a2949946c8ba55`. The `model_optimized.onnx` file had SHA-256 `51f1bd0addd6e859e42c2c8021a5e5461385bb676a649f4b269aa445449f2431`.
* Application fingerprint `32782b2fab17d56b1d1c87299dc3419c82be0be548066ec83e941ba43810c30f`. The comparison records library versions, input manifest digests and a hash of Python files under `app/`. Dependency ranges permit newer releases. Compare these identifiers before attributing a change to retrieval.
