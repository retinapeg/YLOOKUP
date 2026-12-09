"""Hybrid retrieval over ingested chunks: BM25 + dense embeddings, fused by RRF.

One index covers one document pack. It lives on disk in-process (no server):

    <index_dir>/meta.json        version, embedder name, documents, chunk count
    <index_dir>/chunks.jsonl     one SourceChunk per line (full provenance)
    <index_dir>/embeddings.npy   float32 matrix, one row per chunk

BM25 statistics are recomputed from chunk text when an index is loaded.
All scoring goes through ``app.retrieval_maths`` (cosine, BM25, RRF).

Embedders share one interface. ``FastEmbedEmbedder`` (local ONNX model, no key)
is the default; ``OpenAIEmbedder`` is optional and reads ``OPENAI_API_KEY`` from
the environment at call time; ``HashingEmbedder`` is a deterministic,
non-semantic stand-in for unit tests.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Union
from urllib import request

import numpy as np

from app import retrieval_maths
from app.ingestion import IngestedDocument, ingest_pack
from app.models import SourceChunk


INDEX_VERSION = 1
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


def index_text(chunk: SourceChunk) -> str:
    """Text that is indexed for a chunk: its file name, section and body."""
    parts = [chunk.source.rsplit(".", 1)[0].replace("_", " ")]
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

    Weights are cached in ``FASTEMBED_CACHE_PATH`` (default ``~/.cache/fastembed``).
    """

    def __init__(self, model: str = DEFAULT_FASTEMBED_MODEL, cache_dir: Optional[str] = None) -> None:
        self.model_name = model
        self.name = f"fastembed:{model}"
        self.cache_dir = cache_dir or os.getenv("FASTEMBED_CACHE_PATH") or str(
            Path.home() / ".cache" / "fastembed"
        )
        self._model = None

    def _load(self):
        if self._model is None:
            os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
            from fastembed import TextEmbedding

            self._model = TextEmbedding(self.model_name, cache_dir=self.cache_dir)
        return self._model

    def embed_documents(self, texts: Sequence[str]) -> np.ndarray:
        vectors = list(self._load().passage_embed(list(texts)))
        return np.asarray(vectors, dtype=np.float32).reshape(len(vectors), -1)

    def embed_query(self, text: str) -> np.ndarray:
        return np.asarray(next(iter(self._load().query_embed([text]))), dtype=np.float32)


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
        rows = sorted(body["data"], key=lambda item: item["index"])
        return np.asarray([row["embedding"] for row in rows], dtype=np.float32)

    def embed_documents(self, texts: Sequence[str]) -> np.ndarray:
        return self._embed(texts)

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


class HybridIndex:
    def __init__(self, chunks: Sequence[SourceChunk], embeddings: np.ndarray, embedder: Embedder) -> None:
        if len(chunks) != len(embeddings):
            raise ValueError("one embedding row is required per chunk")
        self.chunks = list(chunks)
        self.embeddings = np.asarray(embeddings, dtype=np.float32)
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
    def build(cls, documents: Iterable[IngestedDocument], embedder: Embedder) -> "HybridIndex":
        chunks = [chunk for document in documents for chunk in document.chunks]
        embeddings = embedder.embed_documents([index_text(chunk) for chunk in chunks])
        return cls(chunks, embeddings, embedder)

    def save(self, directory: Union[str, Path]) -> Path:
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        documents = sorted({(chunk.source, chunk.document_id) for chunk in self.chunks})
        meta = {
            "version": INDEX_VERSION,
            "embedder": self.embedder.name,
            "dimension": int(self.embeddings.shape[1]) if self.embeddings.ndim == 2 and len(self.chunks) else 0,
            "chunk_count": len(self.chunks),
            "documents": [{"source": source, "document_id": digest} for source, digest in documents],
        }
        with (directory / "chunks.jsonl").open("w", encoding="utf-8") as handle:
            for chunk in self.chunks:
                handle.write(chunk.model_dump_json() + "\n")
        np.save(directory / "embeddings.npy", self.embeddings)
        (directory / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        return directory

    @classmethod
    def load(cls, directory: Union[str, Path], embedder: Embedder) -> "HybridIndex":
        directory = Path(directory)
        meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
        if meta.get("version") != INDEX_VERSION:
            raise ValueError("index version mismatch; rebuild the index")
        if meta.get("embedder") != embedder.name:
            raise ValueError(
                f"index was built with {meta.get('embedder')!r}, not {embedder.name!r}; rebuild it"
            )
        lines = (directory / "chunks.jsonl").read_text(encoding="utf-8").splitlines()
        chunks = [SourceChunk.model_validate_json(line) for line in lines if line.strip()]
        embeddings = np.load(directory / "embeddings.npy")
        if len(chunks) != meta.get("chunk_count"):
            raise ValueError("index files are inconsistent; rebuild the index")
        return cls(chunks, embeddings, embedder)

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
        query_vector = self.embedder.embed_query(query)
        scores = [retrieval_maths.cosine_similarity(query_vector, row) for row in self.embeddings]
        return self._ranked(scores, positive_only=False)

    def search(
        self, query: str, k: int = 5, *, mode: str = "hybrid", candidates: int = 20
    ) -> List[RetrievedChunk]:
        """Top-k chunks for a query. ``candidates`` caps each list before fusion."""
        if mode not in RETRIEVAL_MODES:
            raise ValueError(f"mode must be one of {RETRIEVAL_MODES}")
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
    parts = sorted(f"{d.source}\t{d.document_id}" for d in documents)
    parts += [embedder.name, str(INDEX_VERSION), _code_fingerprint()]
    return Path(root) / hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


def open_pack_index(paths: Sequence[Union[str, Path]], embedder: Embedder,
                    root: Union[str, Path] = DEFAULT_INDEX_ROOT) -> HybridIndex:
    """Ingest a pack and load its cached index, building and saving it if absent."""
    documents = ingest_pack(paths)
    directory = index_directory(documents, embedder, root)
    if (directory / "meta.json").exists():
        return HybridIndex.load(directory, embedder)
    index = HybridIndex.build(documents, embedder)
    index.save(directory)
    return index
