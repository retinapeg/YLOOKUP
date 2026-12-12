# Historical handoff for the hybrid retrieval exercise

> Leo’s [exercise at 56544f4](https://github.com/retinapeg/YLOOKUP/tree/56544f455b6a014ba8a07479b8a7c2481c9a4d76) still contains the original stubs. The notes below describe that version. For the completed implementation, verified results and current commands see the [integration handoff](fundops-integration.md).

- **Branch:** `feature/rag-retrieval` (from `main` at `0ce5422`, after RAG 1/4 merged)
- **Code commits:** `a5de9d3`, then review fixes in the commit that also updates this file.
- **Pull request:** a draft. CI is red **on purpose** until the maths is implemented.

## Leo's next step

Implement the three functions in [`app/retrieval_maths.py`](../../app/retrieval_maths.py). Each docstring gives the exact formula and edge cases:

| Function | What it computes |
| --- | --- |
| `cosine_similarity(a, b)` | a·b / (‖a‖‖b‖). 0.0 for a zero vector; `ValueError` on length mismatch |
| `bm25_score(query_terms, document_terms, document_frequency, document_count, average_document_length, k1=1.5, b=0.75)` | Okapi BM25 over distinct query terms, with IDF = ln(1 + (N − n + 0.5)/(n + 0.5)) |
| `reciprocal_rank_fusion(rankings, k=60)` | Σ 1/(k + rank), ranks 1-based, sorted by score with ties broken by id; `ValueError` on duplicates |

Acceptance, in order:

```bash
python -m pytest -q tests/test_retrieval_maths.py   # 20 tests, hand-worked values in comments
python -m pytest -q                                  # all 234 tests
python -m app.evals.rag retrieval --embedder fastembed --output rag-retrieval.json
```

The last command prints the **baseline** recall table: hybrid, BM25-only and dense-only, per corpus. Claude then proposes pass thresholds from it.

## Current state

| Check | Result |
| --- | --- |
| `python -m pytest -q` | 211 passed, **23 failed**: the 20 maths tests and 3 search/eval tests. All raise `NotImplementedError` from the stubs. Nothing is skipped or deselected. |
| `python -m app.evals --mode fixture --fail-on-regression` | Passes, unchanged. |
| `python -m app.evals.rag retrieval` | Exits 2 with "Retrieval maths is not implemented yet". |

**Plumbing check.** Before handing over, Claude patched an uncommitted throwaway implementation in from outside the repository to run the whole path: build, save, load, search and eval. All 234 tests passed. Those numbers are not the baseline and are not recorded here. The only signal worth knowing in advance is that dense-only retrieval does poorly on the long packs, whose pages repeat glossary boilerplate; hybrid holds up better there.

## Changed interfaces

- `app/retrieval_maths.py` (new): the three scoring functions, called only through this module.
- `app/retrieval.py` (new):
  - `tokenize`;
  - the `Embedder` protocol with `FastEmbedEmbedder` (default, local, no key), `OpenAIEmbedder` (optional; reads `OPENAI_API_KEY` per request and never stores it) and `HashingEmbedder` (test double);
  - `HybridIndex` with `build`, `save`, `load`, `search(query, k, mode, candidates)`, `bm25_ranking` and `dense_ranking`;
  - `open_pack_index`, which caches under `.rag_index/` (gitignored).
- `app/evals/rag.py` (new): `chunk_covers`, `first_covering_rank`, `run_retrieval` and the `retrieval` CLI.
- `data/evals/rag_questions.json` (new): 69 questions, 14 unanswerable, built by `python -m scripts.build_rag_questions`. That script asserts the counts and that each unanswerable question's terms are absent from its pack.
- `data/evals/long_packs/` and `scripts/generate_long_packs.py`: ported unchanged from `feature/rag-ingestion`, which is kept as it is.
- `requirements.txt`: adds `numpy` and `fastembed`. CI caches the model weights (`FASTEMBED_CACHE_PATH`) and runs the retrieval evaluation. The first CI run downloads about 65 MB from Hugging Face with no key; the evaluation itself is offline.

## Still to do (PRs 3 and 4)

- PR 3: grounded extraction and an `ask` command with citations and refusal, using a fake model in tests. It adds the citation, numeric exact-match and refusal metrics.
- PR 4: intake wiring, README and STATUS.md.
- The live run needs a provider choice from Leo.
