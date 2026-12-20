import hashlib
import math
import re
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from app.retrieval.exceptions import RetrievalError

DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
_WORD_RE = re.compile(r"\w+", re.UNICODE)


def normalize_vector(vector: Sequence[float]) -> list[float]:
    values = [float(v) for v in vector]
    norm = math.sqrt(sum(v * v for v in values))
    if norm == 0.0:
        return values
    return [v / norm for v in values]


class Embedder(Protocol):
    @property
    def model_name(self) -> str: ...

    @property
    def dimension(self) -> int: ...

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, query: str) -> list[float]: ...


def _default_st_factory(model_name: str, device: str) -> Any:
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(model_name, device=device)


class SentenceTransformerEmbedder:
    """CPU sentence-transformers embedder with lazy loading, batching, and L2 normalization."""

    def __init__(
        self,
        model_name: str = DEFAULT_EMBEDDING_MODEL,
        *,
        batch_size: int = 32,
        device: str = "cpu",
        model_factory: Callable[[str, str], Any] | None = None,
    ) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        self._model_name = model_name
        self.batch_size = batch_size
        self.device = device
        self._model_factory = model_factory or _default_st_factory
        self._model: Any | None = None
        self._dimension: int | None = None

    @property
    def model_name(self) -> str:
        return self._model_name

    def _load(self) -> Any:
        if self._model is None:
            self._model = self._model_factory(self._model_name, self.device)
            dim = self._model.get_sentence_embedding_dimension()
            if not isinstance(dim, int) or dim < 1:
                raise RetrievalError(
                    f"Embedding model {self._model_name!r} returned invalid dimension: {dim!r}"
                )
            self._dimension = dim
        return self._model

    @property
    def dimension(self) -> int:
        if self._dimension is None:
            self._load()
        assert self._dimension is not None
        return self._dimension

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        model = self._load()
        results: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            batch = list(texts[start : start + self.batch_size])
            raw_vectors = model.encode(
                batch,
                batch_size=self.batch_size,
                normalize_embeddings=True,
                show_progress_bar=False,
            )
            for row in raw_vectors:
                vec = normalize_vector(row.tolist() if hasattr(row, "tolist") else row)
                if len(vec) != self.dimension:
                    raise RetrievalError(
                        f"Expected embedding dimension {self.dimension}, got {len(vec)}."
                    )
                results.append(vec)
        return results

    def embed_query(self, query: str) -> list[float]:
        vectors = self.embed_texts([query])
        return vectors[0]


class HashEmbedder:
    """Deterministic local unit-vector embedder for fast offline tests."""

    def __init__(self, *, model_name: str = "test/hash-embedder", dimension: int = 16) -> None:
        if dimension < 1:
            raise ValueError("dimension must be >= 1")
        self._model_name = model_name
        self._dimension = dimension

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dimension(self) -> int:
        return self._dimension

    def _encode_one(self, text: str) -> list[float]:
        buckets = [0.0] * self._dimension
        tokens = _WORD_RE.findall(text.lower())
        if not tokens:
            buckets[0] = 1.0
            return buckets
        for token in tokens:
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            idx = int.from_bytes(digest[:4], "big") % self._dimension
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            buckets[idx] += sign
        if all(v == 0.0 for v in buckets):
            buckets[0] = 1.0
        return normalize_vector(buckets)

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._encode_one(text) for text in texts]

    def embed_query(self, query: str) -> list[float]:
        return self._encode_one(query)
