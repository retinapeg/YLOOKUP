"""Hybrid retrieval over ingested chunks: BM25 + dense embeddings, fused by RRF.

One index covers one document pack. It lives on disk in-process (no server):

    <index_dir>/meta.json        version, embedder name, documents, chunk count
    <index_dir>/chunks.jsonl     one SourceChunk per line (full provenance)
    <index_dir>/embeddings.npy   float32 matrix, one row per chunk

BM25 statistics are recomputed from chunk text when an index is loaded.
Use HybridIndex.build_sparse for in-memory BM25 without a model or network.
Only open_pack_index compares cached evidence to the original documents.
All scoring goes through ``app.retrieval_maths`` (cosine, BM25, RRF).

Embedders share one interface. ``FastEmbedEmbedder`` (local ONNX model, no key)
is the default; ``OpenAIEmbedder`` is optional and reads ``OPENAI_API_KEY`` from
the environment at call time; ``HashingEmbedder`` is a deterministic,
non-semantic stand-in for unit tests.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Union
from urllib import request

import numpy as np

from app import retrieval_maths
from app.ingestion import IngestedDocument, ingest_pack
from app.models import SourceChunk


INDEX_VERSION = 2
DEFAULT_INDEX_ROOT = Path(".rag_index")
DEFAULT_FASTEMBED_MODEL = "BAAI/bge-small-en-v1.5"
DEFAULT_OPENAI_EMBEDDING_MODEL = "text-embedding-3-small"
RETRIEVAL_MODES = ("hybrid", "bm25", "dense")

_TOKEN = re.compile(r"[a-z0-9]+(?:[.,][0-9]+)*")
STOPWORDS = frozenset(
    "a an and are as at be by did do does for from has have how in is it its of on or "
    "that the this to was what when where which who whom why will with".split()
)


def tokenize(text: str) -> List[str]:
    """Lowercase word/number tokens; thousands separators dropped, stopwords removed.

    ``"GBP 1,875,000.00 due"`` -> ``["gbp", "1875000.00", "due"]``.
    """
    tokens = []
    for token in _TOKEN.findall(text.casefold()):
        if re.fullmatch(r"[0-9]{1,3}(,[0-9]{3})+(\.[0-9]+)?", token):
            token = token.replace(",", "")
        if token not in STOPWORDS:
            tokens.append(token)
    return tokens


_CALL_LABEL = re.compile(
    r"^\s*(?:capital call(?: amount)?|amount due|call amount|drawdown amount)\s*:\s*\S",
    re.IGNORECASE | re.MULTILINE,
)
_DUE_LABEL = re.compile(
    r"^\s*(?:payment due(?: date)?|due date|payment deadline)\s*:\s*\S",
    re.IGNORECASE | re.MULTILINE,
)


def index_text(chunk: SourceChunk) -> str:
    """Add search terms for labelled facts, never to the citable passage.

    A glossary can repeat every word in a question. A field label followed by
    a value is a stronger structural signal. Use the same expansion for the
    lexical and dense indexes. An archive still competes on its original text.
    """
    parts = []
    if chunk.page and not chunk.is_archived and not chunk.is_untrusted_instruction:
        if _CALL_LABEL.search(chunk.text):
            parts.append("Capital call notice. Investor contribution requested. Capital amount due.")
        if _DUE_LABEL.search(chunk.text):
            parts.append("Capital call notice. Payment deadline and due date for paying the call.")
    parts.append(chunk.source.rsplit(".", 1)[0].replace("_", " "))
    if chunk.section and not chunk.text.startswith(chunk.section):
        parts.append(chunk.section)
    parts.append(chunk.text)
    return "\n".join(parts)


# --------------------------------------------------------------------------- #
# Embedders


class Embedder(Protocol):
    name: str

    def embed_documents(self, texts: Sequence[str]) -> np.ndarray: ...

    def embed_query(self, text: str) -> np.ndarray: ...


class HashingEmbedder:
    """Deterministic feature-hashing vectors. Not semantic: a test double only."""

    def __init__(self, dimension: int = 256) -> None:
        self.dimension = dimension
        self.name = f"hashing-{dimension}"

    def _vector(self, text: str) -> np.ndarray:
        vector = np.zeros(self.dimension, dtype=np.float32)
        tokens = tokenize(text)
        for feature in tokens + [f"{a} {b}" for a, b in zip(tokens, tokens[1:])]:
            digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
            value = int.from_bytes(digest, "little")
            vector[value % self.dimension] += 1.0 if (value >> 63) & 1 else -1.0
        norm = float(np.linalg.norm(vector))
        return vector / norm if norm else vector

    def embed_documents(self, texts: Sequence[str]) -> np.ndarray:
        return np.stack([self._vector(text) for text in texts]) if texts else np.zeros((0, self.dimension), np.float32)

    def embed_query(self, text: str) -> np.ndarray:
        return self._vector(text)


class FastEmbedEmbedder:
    """Small local embedding model (ONNX via fastembed). Downloads once, then offline.

    Weights are cached in ``FASTEMBED_CACHE_PATH`` (default ``.cache/fastembed`` under the project root).
    """

    def __init__(self, model: str = DEFAULT_FASTEMBED_MODEL, cache_dir: Optional[str] = None) -> None:
        self.model_name = model
        self.name = f"fastembed:{model}"
        self.cache_dir = cache_dir or os.getenv("FASTEMBED_CACHE_PATH") or str(
            Path(__file__).resolve().parents[1] / ".cache" / "fastembed"
        )
        self._model = None
        # A single Streamlit resource can serve more than one session. Avoid
        # concurrent model loads and bound peak memory during local inference.
        self._inference = threading.Lock()

    def _load(self):
        if self._model is None:
            os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
            from fastembed import TextEmbedding
            import onnxruntime

            onnxruntime.disable_telemetry_events()
            self._model = TextEmbedding(self.model_name, cache_dir=self.cache_dir, threads=2)
        return self._model

    def embed_documents(self, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            return np.empty((0, 0), dtype=np.float32)
        # Self-attention pads each batch to the longest passage. A default
        # 256-row batch with one long notice can exhaust a small laptop.
        with self._inference:
            vectors = list(self._load().passage_embed(texts, batch_size=8))
        return np.asarray(vectors, dtype=np.float32).reshape(len(texts), -1)

    def embed_query(self, text: str) -> np.ndarray:
        with self._inference:
            return np.asarray(next(iter(self._load().query_embed([text]))), dtype=np.float32)


def _finite_vectors(values: object) -> np.ndarray:
    """Validate real numbers before ranking, including overflow on conversion."""
    try:
        raw = np.asarray(values)
        if raw.dtype.kind not in "iuf":
            raise ValueError
        with np.errstate(over="ignore"):
            vectors = raw.astype(np.float32)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("invalid embedding data") from None
    if not np.isfinite(vectors).all():
        raise ValueError("embedding components must be finite")
    return vectors


EmbeddingTransport = Callable[[Mapping[str, object]], Mapping[str, object]]


class OpenAIEmbedder:
    """Optional API embeddings (OpenAI-compatible ``/embeddings``).

    The key is read from ``OPENAI_API_KEY`` when a request is made; it is never
    stored on disk, logged or included in the index metadata.
    """

    def __init__(
        self,
        model: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: float = 30.0,
        transport: Optional[EmbeddingTransport] = None,
    ) -> None:
        self.model = model or os.getenv("OPENAI_EMBEDDING_MODEL") or DEFAULT_OPENAI_EMBEDDING_MODEL
        self.base_url = (base_url or os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        self.timeout = timeout
        self.transport = transport
        self.name = f"openai:{self.model}"

    def _post(self, payload: Mapping[str, object]) -> Mapping[str, object]:
        if self.transport is not None:
            return self.transport(payload)
        key = os.getenv("OPENAI_API_KEY")
        if not key:
            raise RuntimeError("OPENAI_API_KEY is not set; use the local fastembed embedder instead")
        http_request = request.Request(
            f"{self.base_url}/embeddings",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            method="POST",
        )
        with request.urlopen(http_request, timeout=self.timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    def _embed(self, texts: Sequence[str]) -> np.ndarray:
        body = self._post({"model": self.model, "input": list(texts)})
        rows = body.get("data") if isinstance(body, Mapping) else None
        if not isinstance(rows, list) or len(rows) != len(texts):
            raise ValueError("incomplete embeddings response")
        for row in rows:
            if not isinstance(row, Mapping) or type(row.get("index")) is not int:
                raise ValueError("invalid embedding index")
            vector = row.get("embedding")
            if not isinstance(vector, list) or not vector or any(type(n) not in (int, float) for n in vector):
                raise ValueError("invalid embedding vector")
        ordered = sorted(rows, key=lambda row: row["index"])
        if [row["index"] for row in ordered] != list(range(len(texts))):
            raise ValueError("incomplete embeddings response")
        return _finite_vectors([row["embedding"] for row in ordered])

    def embed_documents(self, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            return np.empty((0, 0), dtype=np.float32)
        batches = [self._embed(texts[i:i + 64]) for i in range(0, len(texts), 64)]
        return np.concatenate(batches)

    def embed_query(self, text: str) -> np.ndarray:
        return self._embed([text])[0]


def make_embedder(kind: str = "fastembed") -> Embedder:
    if kind == "fastembed":
        return FastEmbedEmbedder()
    if kind == "openai":
        return OpenAIEmbedder()
    if kind == "hashing":
        return HashingEmbedder()
    raise ValueError(f"Unknown embedder {kind!r}; choose fastembed, openai or hashing")


# --------------------------------------------------------------------------- #
# Index


@dataclass(frozen=True)
class RetrievedChunk:
    chunk: SourceChunk
    rank: int
    score: float
    bm25_rank: Optional[int]
    dense_rank: Optional[int]


def _pack_chunks(documents: Iterable[IngestedDocument]) -> tuple[SourceChunk, ...]:
    """Keep the first copy of identical bytes and reject ambiguous source names."""
    chunks = []
    names: Dict[str, str] = {}
    originals: Dict[str, IngestedDocument] = {}
    for document in documents:
        if names.setdefault(document.source, document.document_id) != document.document_id:
            raise ValueError("different documents cannot share a source name")
        for chunk in document.chunks:
            if (chunk.document_id, chunk.source, chunk.source_type) != (
                document.document_id, document.source, document.source_type
            ):
                raise ValueError("chunk provenance must match its document")
        previous = originals.get(document.document_id)
        if previous is not None:
            # A filename can mark evidence as archived. Never let input order
            # resolve conflicting eligibility for two copies of the same bytes.
            if len(document.chunks) != len(previous.chunks) or any(
                current.model_copy(update={"source": previous.source}) != original
                for current, original in zip(document.chunks, previous.chunks)
            ):
                raise ValueError("duplicate documents have inconsistent evidence or status")
            continue
        originals[document.document_id] = document
        chunks.extend(document.chunks)
    return tuple(chunks)


def _replace_file(path: Path, data: bytes) -> None:
    """Avoid partial cache writes by replacing each file atomically."""
    temp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    pending = Path(temp.name)
    try:
        with temp:
            temp.write(data)
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


class HybridIndex:
    def __init__(self, chunks: Sequence[SourceChunk], embeddings: np.ndarray, embedder: Optional[Embedder]) -> None:
        self.chunks = tuple(chunks)
        self.embeddings = _finite_vectors(embeddings)
        if self.embeddings.ndim != 2 or self.embeddings.shape[0] != len(self.chunks):
            raise ValueError("one embedding row is required per chunk")
        if self.chunks and (self.embeddings.shape[1] == 0) != (embedder is None):
            raise ValueError("only sparse indexes may have zero embedding dimensions")
        self.embeddings.flags.writeable = False
        self.embedder = embedder
        self._by_id = {chunk.chunk_id: chunk for chunk in self.chunks}
        if len(self._by_id) != len(self.chunks):
            raise ValueError("chunk ids must be unique within an index")
        self.tokens = [tokenize(index_text(chunk)) for chunk in self.chunks]
        self.document_frequency: Dict[str, int] = {}
        for tokens in self.tokens:
            for token in set(tokens):
                self.document_frequency[token] = self.document_frequency.get(token, 0) + 1
        self.average_length = (sum(map(len, self.tokens)) / len(self.tokens)) if self.tokens else 0.0

    # -- construction and persistence ------------------------------------- #

    @classmethod
    def build_sparse(cls, documents: Iterable[IngestedDocument]) -> "HybridIndex":
        """BM25 only. No embedding provider is constructed or called."""
        chunks = _pack_chunks(documents)
        return cls(chunks, np.empty((len(chunks), 0), dtype=np.float32), None)

    @classmethod
    def build(cls, documents: Iterable[IngestedDocument], embedder: Embedder) -> "HybridIndex":
        chunks = _pack_chunks(documents)
        if not chunks:
            return cls(chunks, np.empty((0, 0), dtype=np.float32), embedder)
        embeddings = embedder.embed_documents([index_text(chunk) for chunk in chunks])
        return cls(chunks, embeddings, embedder)

    def _metadata(self) -> dict:
        documents = sorted({(chunk.source, chunk.document_id) for chunk in self.chunks})
        return {
            "version": INDEX_VERSION,
            "embedder": self.embedder.name if self.embedder is not None else None,
            "dimension": self.embeddings.shape[1],
            "chunk_count": len(self.chunks),
            "documents": [{"source": source, "document_id": digest} for source, digest in documents],
        }

    def save(self, directory: Union[str, Path]) -> Path:
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        chunks = b"".join(chunk.model_dump_json().encode("utf-8") + b"\n" for chunk in self.chunks)
        stream = io.BytesIO()
        np.save(stream, self.embeddings, allow_pickle=False)
        vectors = stream.getvalue()
        meta = self._metadata()
        meta["chunks_sha256"] = hashlib.sha256(chunks).hexdigest()
        meta["embeddings_sha256"] = hashlib.sha256(vectors).hexdigest()
        _replace_file(directory / "chunks.jsonl", chunks)
        _replace_file(directory / "embeddings.npy", vectors)
        _replace_file(directory / "meta.json", (json.dumps(meta, indent=2) + "\n").encode("utf-8"))
        return directory

    @classmethod
    def load(cls, directory: Union[str, Path], embedder: Optional[Embedder]) -> "HybridIndex":
        """Check cache consistency. Use open_pack_index to verify against sources."""
        directory = Path(directory)
        meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
        if not isinstance(meta, dict) or meta.get("version") != INDEX_VERSION:
            raise ValueError("index version mismatch; rebuild the index")
        expected = embedder.name if embedder is not None else None
        if meta.get("embedder") != expected:
            raise ValueError("index was built with a different embedder; rebuild it")
        lines = (directory / "chunks.jsonl").read_bytes()
        vectors = (directory / "embeddings.npy").read_bytes()
        if (
            hashlib.sha256(lines).hexdigest() != meta.pop("chunks_sha256", None)
            or hashlib.sha256(vectors).hexdigest() != meta.pop("embeddings_sha256", None)
        ):
            raise ValueError("index file checksum mismatch; rebuild the index")
        chunks = [SourceChunk.model_validate_json(line) for line in lines.splitlines()]
        if not vectors.startswith(b"\x93NUMPY"):
            raise ValueError("invalid embedding file; rebuild the index")
        embeddings = np.load(io.BytesIO(vectors), allow_pickle=False)
        index = cls(chunks, embeddings, embedder)
        if index._metadata() != meta:
            raise ValueError("index metadata mismatch; rebuild the index")
        return index

    # -- search ------------------------------------------------------------ #

    def _ranked(self, scores: Sequence[float], positive_only: bool) -> List[str]:
        order = sorted(range(len(scores)), key=lambda i: (-scores[i], i))
        return [self.chunks[i].chunk_id for i in order if not positive_only or scores[i] > 0]

    def bm25_ranking(self, query: str) -> List[str]:
        terms = tokenize(query)
        scores = [
            retrieval_maths.bm25_score(
                terms, tokens, self.document_frequency, len(self.chunks), self.average_length
            )
            for tokens in self.tokens
        ]
        return self._ranked(scores, positive_only=True)

    def dense_ranking(self, query: str) -> List[str]:
        if self.embedder is None:
            raise ValueError("a sparse index only supports BM25 search")
        if not self.chunks or not query.strip():
            return []
        query_vector = _finite_vectors(self.embedder.embed_query(query))
        if query_vector.shape != (self.embeddings.shape[1],):
            raise ValueError("query vector dimension does not match this index")
        scores = [retrieval_maths.cosine_similarity(query_vector, row) for row in self.embeddings]
        return self._ranked(scores, positive_only=False)

    def search(
        self, query: str, k: int = 5, *, mode: str = "hybrid", candidates: int = 20
    ) -> List[RetrievedChunk]:
        """Top-k chunks for a query. ``candidates`` caps each list before fusion."""
        if mode not in RETRIEVAL_MODES:
            raise ValueError(f"mode must be one of {RETRIEVAL_MODES}")
        if type(k) is not int or type(candidates) is not int or k < 1 or candidates < 1:
            raise ValueError("k and candidates must be positive integers")
        bm25 = self.bm25_ranking(query)[:candidates] if mode in ("hybrid", "bm25") else []
        dense = self.dense_ranking(query)[:candidates] if mode in ("hybrid", "dense") else []
        rankings = [ranking for ranking in (bm25, dense) if ranking]
        fused = retrieval_maths.reciprocal_rank_fusion(rankings)
        bm25_positions = {chunk_id: n for n, chunk_id in enumerate(bm25, start=1)}
        dense_positions = {chunk_id: n for n, chunk_id in enumerate(dense, start=1)}
        return [
            RetrievedChunk(
                chunk=self._by_id[chunk_id],
                rank=rank,
                score=float(score),
                bm25_rank=bm25_positions.get(chunk_id),
                dense_rank=dense_positions.get(chunk_id),
            )
            for rank, (chunk_id, score) in enumerate(fused[:k], start=1)
        ]


def _code_fingerprint() -> str:
    """Hash of the code that shapes chunks and index text, so edits invalidate caches."""
    digest = hashlib.sha256()
    for module in ("ingestion.py", "retrieval.py"):
        digest.update((Path(__file__).parent / module).read_bytes())
    return digest.hexdigest()


def index_directory(documents: Sequence[IngestedDocument], embedder: Embedder,
                    root: Union[str, Path] = DEFAULT_INDEX_ROOT) -> Path:
    """Cache location keyed by file names, content hashes, embedder and code version."""
    # Source order breaks ranking ties, so the cache must preserve it.
    sources = [(d.source, d.document_id) for d in documents]
    key = json.dumps([sources, embedder.name, INDEX_VERSION, _code_fingerprint()])
    return Path(root) / hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def open_pack_index(paths: Sequence[Union[str, Path]], embedder: Embedder,
                    root: Union[str, Path] = DEFAULT_INDEX_ROOT) -> HybridIndex:
    """Rebuild stale or corrupt caches. Fresh ingestion always defines evidence."""
    documents = ingest_pack(paths)
    directory = index_directory(documents, embedder, root)
    if (directory / "meta.json").exists():
        try:
            cached = HybridIndex.load(directory, embedder)
        except (ValueError, OSError, EOFError):
            pass  # A broken cache is a miss. Source and embedder errors still propagate.
        else:
            if cached.chunks == _pack_chunks(documents):
                return cached
    index = HybridIndex.build(documents, embedder)
    index.save(directory)
    return index
