"""Retrieval plumbing: tokenizer, embedders, on-disk index, hybrid search and the eval.

Tests that score anything call app/retrieval_maths.py, so they fail with
NotImplementedError until those three functions are implemented. Unit tests
use the deterministic HashingEmbedder and never download a model.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np
import pytest

from app.evals.rag import (
    DEFAULT_QUESTIONS,
    PackIndexes,
    chunk_covers,
    first_covering_rank,
    load_questions,
    run_retrieval,
)
from app.ingestion import ingest_pack
from app.models import ChunkKind, SourceChunk
from app.retrieval import (
    HashingEmbedder,
    HybridIndex,
    OpenAIEmbedder,
    index_directory,
    make_embedder,
    open_pack_index,
    tokenize,
)


ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "data" / "rag_packs" / "pack-01"
QUESTIONS = load_questions(DEFAULT_QUESTIONS)


@pytest.fixture(scope="module")
def pack_index() -> HybridIndex:
    return HybridIndex.build(ingest_pack([PACK]), HashingEmbedder())


# --------------------------------------------------------------------------- #
# No scoring maths needed


def test_tokenize_normalizes_numbers_and_drops_stopwords():
    assert tokenize("What is the GBP 1,875,000.00 amount due on 2026-09-28?") == [
        "gbp", "1875000.00", "amount", "due", "2026", "09", "28",
    ]
    assert tokenize("1.75% p.a.") == ["1.75", "p"]  # "a" is a stopword


def test_hashing_embedder_is_deterministic_and_unit_length():
    embedder = HashingEmbedder(64)
    first = embedder.embed_documents(["management fee rate", "net asset value"])
    second = embedder.embed_documents(["management fee rate", "net asset value"])
    assert first.shape == (2, 64)
    np.testing.assert_array_equal(first, second)
    np.testing.assert_allclose(np.linalg.norm(first, axis=1), 1.0, rtol=1e-6)
    assert not np.linalg.norm(embedder.embed_query("the of and"))  # only stopwords -> zero vector


def test_openai_embedder_uses_transport_and_never_needs_a_stored_key(monkeypatch):
    sent = []

    def transport(payload):
        sent.append(payload)
        return {"data": [{"index": 1, "embedding": [0.0, 1.0]}, {"index": 0, "embedding": [1.0, 0.0]}]}

    embedder = OpenAIEmbedder(model="m", transport=transport)
    vectors = embedder.embed_documents(["a", "b"])
    np.testing.assert_array_equal(vectors, [[1.0, 0.0], [0.0, 1.0]])  # re-ordered by index
    assert sent == [{"model": "m", "input": ["a", "b"]}]
    assert not any("key" in name.lower() for name in vars(embedder))

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY is not set"):
        OpenAIEmbedder(model="m").embed_query("x")


def test_make_embedder_names():
    assert make_embedder("hashing").name == "hashing-256"
    assert make_embedder("fastembed").name == "fastembed:BAAI/bge-small-en-v1.5"  # lazy: no download
    with pytest.raises(ValueError):
        make_embedder("tfidf")


def test_index_round_trips_on_disk(tmp_path, pack_index):
    pack_index.save(tmp_path / "idx")
    loaded = HybridIndex.load(tmp_path / "idx", HashingEmbedder())
    assert loaded.chunks == pack_index.chunks
    np.testing.assert_array_equal(loaded.embeddings, pack_index.embeddings)
    assert loaded.document_frequency == pack_index.document_frequency
    meta = json.loads((tmp_path / "idx" / "meta.json").read_text())
    assert meta["embedder"] == "hashing-256" and meta["chunk_count"] == len(pack_index.chunks)
    with pytest.raises(ValueError, match="built with"):
        HybridIndex.load(tmp_path / "idx", HashingEmbedder(32))


def test_open_pack_index_builds_once_then_loads(tmp_path, monkeypatch):
    first = open_pack_index([PACK], HashingEmbedder(), root=tmp_path)
    directory = index_directory(ingest_pack([PACK]), HashingEmbedder(), tmp_path)
    assert (directory / "embeddings.npy").exists()

    def no_rebuild(*args, **kwargs):
        raise AssertionError("index should have been loaded from disk")

    monkeypatch.setattr(HybridIndex, "build", classmethod(no_rebuild))
    second = open_pack_index([PACK], HashingEmbedder(), root=tmp_path)
    assert [c.chunk_id for c in second.chunks] == [c.chunk_id for c in first.chunks]


def test_index_cache_key_changes_with_file_names(tmp_path):
    import shutil

    for name in ("quarterly_report.pdf", "capital_account.xlsx"):
        shutil.copy(PACK / name, tmp_path / name)
    before = index_directory(ingest_pack([tmp_path]), HashingEmbedder(), tmp_path / "idx")
    (tmp_path / "quarterly_report.pdf").rename(tmp_path / "q3_report.pdf")
    after = index_directory(ingest_pack([tmp_path]), HashingEmbedder(), tmp_path / "idx")
    assert before != after


def test_chunk_covers_pages_with_text_and_cells():
    page = SourceChunk(chunk_id="p", document_id="a" * 64, source="r.pdf", source_type="pdf",
                       kind=ChunkKind.TABLE, text="Fee   (GBP)\nQ3 2026     26,465.75", page=3,
                       char_start=0, char_end=10)
    sheet = SourceChunk(chunk_id="s", document_id="a" * 64, source="b.xlsx", source_type="xlsx",
                        kind=ChunkKind.SHEET_BLOCK, text="t", sheet="Fees", cell_range="A2:F9")
    assert chunk_covers(page, {"file": "r.pdf", "page": 3, "contains": "Q3 2026 26,465.75"})
    assert not chunk_covers(page, {"file": "r.pdf", "page": 3, "contains": "1.75"})
    assert not chunk_covers(page, {"file": "r.pdf", "page": 2})
    assert chunk_covers(sheet, {"file": "b.xlsx", "sheet": "Fees", "cell": "E9"})
    assert not chunk_covers(sheet, {"file": "b.xlsx", "sheet": "Fees", "cell": "G9"})
    assert first_covering_rank([page, sheet], [{"file": "b.xlsx", "sheet": "Fees", "cell": "C2"}]) == 2


def test_question_set_meets_the_brief_and_every_gold_is_reachable():
    unanswerable = [q for q in QUESTIONS if not q["answerable"]]
    assert len(QUESTIONS) >= 30 and len(unanswerable) >= 8
    for question in QUESTIONS:
        chunks = [c for d in ingest_pack([ROOT / p for p in question["paths"]]) for c in d.chunks]
        if question["answerable"]:
            assert any(chunk_covers(c, g) for c in chunks for g in question["gold"]), question["id"]
        else:
            text = "\n".join(c.text for c in chunks)
            for pattern in question["absent_patterns"]:
                assert not re.search(pattern, text, re.IGNORECASE), question["id"]


# --------------------------------------------------------------------------- #
# Needs app/retrieval_maths.py


def test_bm25_ranks_the_chunk_with_a_distinctive_term_first(pack_index):
    ranking = pack_index.bm25_ranking("Kittiwake glossary disclaimers")
    assert pack_index._by_id[ranking[0]].section == "6. Glossary and disclaimers"


def test_hybrid_search_returns_fused_ranks_with_provenance(pack_index):
    hits = pack_index.search("What annual management fee rate does the fund charge?", k=5)
    assert [hit.rank for hit in hits] == [1, 2, 3, 4, 5]
    assert all(hit.bm25_rank or hit.dense_rank for hit in hits)
    assert [hit.score for hit in hits] == sorted((hit.score for hit in hits), reverse=True)
    assert any(hit.chunk.page == 3 or hit.chunk.sheet == "Fees" for hit in hits)
    only_bm25 = pack_index.search("management fee rate", k=3, mode="bm25")
    assert all(hit.dense_rank is None for hit in only_bm25)
    with pytest.raises(ValueError):
        pack_index.search("x", mode="tfidf")


def test_retrieval_eval_runs_on_a_subset(tmp_path):
    subset = [q for q in QUESTIONS if q["pack"] == "pack-01"]
    assert {q["corpus"] for q in subset} == {"rag_packs"}
    report = run_retrieval(subset, PackIndexes(HashingEmbedder(), tmp_path), ["hybrid", "bm25"])
    stats = report["summary"]["hybrid"]["all"]
    assert stats["questions"] == sum(1 for q in subset if q["answerable"])
    assert 0 <= stats["recall@1"] <= stats["recall@3"] <= stats["recall@5"] <= stats["questions"]
