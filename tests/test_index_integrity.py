"""Provenance, model isolation and corruption checks for the retrieval index."""

import hashlib
import json
from dataclasses import replace

import numpy as np
import pytest

from app.ingestion import ingest_document
from app.retrieval import (
    FastEmbedEmbedder,
    HashingEmbedder,
    HybridIndex,
    OpenAIEmbedder,
    index_directory,
    open_pack_index,
)


@pytest.fixture
def notice(tmp_path):
    path = tmp_path / "notice.txt"
    path.write_text("Capital call amount: GBP 125.00\fDue date: 2026-02-10", encoding="utf-8")
    return path


def fail_if_called(*args, **kwargs):
    pytest.fail("an embedding provider was called")


def test_sparse_uses_no_model_and_requires_explicit_bm25(notice, monkeypatch, tmp_path):
    for provider in (FastEmbedEmbedder, HashingEmbedder, OpenAIEmbedder):
        monkeypatch.setattr(provider, "__init__", fail_if_called)
    document = ingest_document(notice)
    index = HybridIndex.build_sparse(iter([document]))
    assert index.embedder is None
    assert index.embeddings.shape == (len(document.chunks), 0)
    hits = index.search("amount", mode="bm25")
    assert len(hits) == 1 and hits[0].chunk == document.chunks[0]
    assert hits[0].dense_rank is None and hits[0].bm25_rank == 1
    loaded = HybridIndex.load(index.save(tmp_path / "sparse"), None)
    assert loaded.search("amount", mode="bm25") == hits
    for mode in ("dense", "hybrid"):
        with pytest.raises(ValueError, match="sparse"):
            index.search("amount", mode=mode)


def test_empty_pack_never_calls_an_embedding_provider(tmp_path):
    provider = OpenAIEmbedder(transport=fail_if_called)
    assert provider.embed_documents([]).shape == (0, 0)
    index = HybridIndex.build([], provider)
    saved = HybridIndex.load(index.save(tmp_path), provider)
    for mode in ("dense", "bm25", "hybrid"):
        assert saved.search("amount", mode=mode) == []
    assert HybridIndex.build_sparse([]).search("amount", mode="bm25") == []


def test_deduplicate_identical_bytes_and_reject_ambiguous_sources_before_embedding(notice, tmp_path):
    document = ingest_document(notice)
    copy = ingest_document(notice, source_name="duplicate.txt")
    index = HybridIndex.build([document, copy, document], HashingEmbedder())
    assert index.chunks == tuple(document.chunks)
    assert len(index.embeddings) == len(document.chunks)

    other_path = tmp_path / "other.txt"
    other_path.write_text("Capital call amount: GBP 500.00", encoding="utf-8")
    other = ingest_document(other_path, source_name=notice.name)
    with pytest.raises(ValueError, match="source name"):
        HybridIndex.build([document, other], OpenAIEmbedder(transport=fail_if_called))
    with pytest.raises(ValueError, match="provenance"):
        HybridIndex.build_sparse([replace(document, source="mislabeled.txt")])


def test_renamed_copies_cannot_change_evidence_eligibility_by_order(notice):
    current = ingest_document(notice)
    archived = ingest_document(notice, source_name="archived_notice.txt")
    assert archived.chunks[0].is_archived and not current.chunks[0].is_archived
    for documents in ([current, archived], [archived, current]):
        with pytest.raises(ValueError, match="inconsistent"):
            HybridIndex.build_sparse(documents)


def test_index_snapshots_chunks_and_vectors(notice):
    chunks = list(ingest_document(notice).chunks)
    original = tuple(chunks)
    vectors = np.ones((len(chunks), 8), dtype=np.float32)
    index = HybridIndex(chunks, vectors, HashingEmbedder(8))
    chunks.clear()
    vectors.fill(0)
    assert index.chunks == original and np.all(index.embeddings == 1)
    with pytest.raises(ValueError):
        index.chunks[0].text = "edited"
    with pytest.raises(ValueError):
        index.embeddings[0, 0] = 0


@pytest.mark.parametrize("invalid", [0, -1, 1.5, True])
def test_invalid_search_limits_fail_before_query_embedding(notice, invalid, monkeypatch):
    index = HybridIndex.build([ingest_document(notice)], HashingEmbedder())
    monkeypatch.setattr(index.embedder, "embed_query", fail_if_called)
    for field in ("k", "candidates"):
        with pytest.raises(ValueError, match="positive integers"):
            index.search("amount", **{field: invalid})
    assert index.search("   ") == []


def test_embeddings_validate_batch_indices_and_restore_each_batch_to_input_order():
    sizes = []

    def transport(payload):
        texts = payload["input"]
        sizes.append(len(texts))
        rows = [{"index": i, "embedding": [int(text)]} for i, text in enumerate(texts)]
        return {"data": rows[::-1]}

    matrix = OpenAIEmbedder(transport=transport).embed_documents([str(i) for i in range(65)])
    assert sizes == [64, 1]
    np.testing.assert_array_equal(matrix[:, 0], np.arange(65))


@pytest.mark.parametrize("data", [
    None, [], [{}], [{"index": 1, "embedding": [1]}], [{"index": False, "embedding": [1]}],
    *([{"index": 0, "embedding": v}] for v in ([], [True], ["1"], [1e300], [np.inf], [np.nan])),
])
def test_openai_rejects_invalid_rows(data):
    embedder = OpenAIEmbedder(transport=lambda _: {"data": data})
    with pytest.raises(ValueError):
        embedder.embed_query("amount")


@pytest.mark.parametrize("second", [
    {"index": 0, "embedding": [1]},  # repeated index
    {"index": 1, "embedding": [1, 2]},  # different dimension
])
def test_openai_rejects_duplicate_or_ragged_response(second):
    body = {"data": [{"index": 0, "embedding": [1]}, second]}
    with pytest.raises(ValueError):
        OpenAIEmbedder(transport=lambda _: body).embed_documents(["one", "two"])


def test_reject_invalid_chunk_and_query_vectors(notice, monkeypatch):
    chunks = ingest_document(notice).chunks
    provider = HashingEmbedder(2)
    n = len(chunks)
    for invalid in (np.empty((n, 0)), np.zeros(n), np.zeros((n + 1, 2)), np.full((n, 2), np.nan)):
        with pytest.raises(ValueError):
            HybridIndex(chunks, invalid, provider)
    index = HybridIndex(chunks, np.ones((n, 2)), provider)
    for vector in (np.ones(3), np.full(2, np.inf), np.ones((1, 2))):
        monkeypatch.setattr(provider, "embed_query", lambda _: vector)
        with pytest.raises(ValueError):
            index.search("amount", mode="dense")


@pytest.mark.parametrize("filename", ["meta.json", "embeddings.npy", "chunks.jsonl"])
def test_broken_cache_rebuilt_from_fresh_ingestion(notice, tmp_path, filename):
    provider = HashingEmbedder()
    original = open_pack_index([notice], provider, tmp_path)
    directory = index_directory([ingest_document(notice)], provider, tmp_path)
    (directory / filename).write_bytes(b"broken")
    with pytest.raises(ValueError):
        HybridIndex.load(directory, provider)
    recovered = open_pack_index([notice], provider, tmp_path)
    assert recovered.chunks == original.chunks
    np.testing.assert_array_equal(recovered.embeddings, original.embeddings)
    assert HybridIndex.load(directory, provider).chunks == original.chunks


def test_load_rejects_inconsistent_vector_metadata(notice, tmp_path):
    provider = HashingEmbedder()
    index = HybridIndex.build([ingest_document(notice)], provider)
    path = index.save(tmp_path / "cache") / "meta.json"
    metadata = json.loads(path.read_text(encoding="utf-8"))
    metadata["dimension"] += 1
    path.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ValueError, match="metadata"):
        HybridIndex.load(path.parent, provider)


def test_cache_never_supplies_altered_evidence_even_with_consistent_checksums(notice, tmp_path):
    provider = HashingEmbedder()
    original = open_pack_index([notice], provider, tmp_path)
    directory = index_directory([ingest_document(notice)], provider, tmp_path)
    data_path, metadata_path = directory / "chunks.jsonl", directory / "meta.json"
    forged = data_path.read_bytes().replace(b"125.00", b"000.00")
    assert b"000.00" in forged
    data_path.write_bytes(forged)
    meta = json.loads(metadata_path.read_text(encoding="utf-8"))
    meta["chunks_sha256"] = hashlib.sha256(forged).hexdigest()
    metadata_path.write_text(json.dumps(meta), encoding="utf-8")

    recovered = open_pack_index([notice], provider, tmp_path)
    assert recovered.chunks == original.chunks
    assert "125.00" in recovered.search("amount", mode="bm25")[0].chunk.text


def test_local_backend_caps_padding_while_preserving_order(monkeypatch):
    class Model:
        @staticmethod
        def passage_embed(texts, *, batch_size):
            assert 0 < batch_size <= 8
            return ([int(text), 1.] for text in texts)

    backend = FastEmbedEmbedder()
    monkeypatch.setattr(backend, "_load", lambda: Model())
    assert backend.embed_documents([]).shape == (0, 0)
    vectors = backend.embed_documents([str(i) for i in range(29)])
    np.testing.assert_array_equal(vectors[:, 0], np.arange(29))
