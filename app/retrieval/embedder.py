import hashlib
import math
import re
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from app.retrieval.exceptions import RetrievalError

DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
_WORD_RE = re.compile(r"\w+", re.UNICODE)
_MAX_REASONABLE_SEQ_LEN = 1_000_000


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

    @property
    def max_seq_length(self) -> int | None: ...

    def count_tokens(self, text: str) -> int: ...

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, query: str) -> list[float]: ...


def _default_st_factory(model_name: str, device: str) -> Any:
    from app.extras import require_extra

    st = require_extra(
        "sentence_transformers",
        "retrieval",
        feature="Vector embeddings",
        expected_missing_roots=("sentence_transformers", "torch"),
    )
    return st.SentenceTransformer(model_name, device=device)


def _read_model_dimension(model: Any) -> int | None:
    getter = getattr(model, "get_embedding_dimension", None) or getattr(
        model, "get_sentence_embedding_dimension", None
    )
    if getter is None:
        return None
    dim = getter()
    return dim if isinstance(dim, int) and dim >= 1 else None


def _read_model_max_seq_length(model: Any) -> int | None:
    raw = getattr(model, "max_seq_length", None)
    if isinstance(raw, int) and 1 <= raw < _MAX_REASONABLE_SEQ_LEN:
        return raw
    tokenizer = getattr(model, "tokenizer", None)
    tok_max = getattr(tokenizer, "model_max_length", None)
    if isinstance(tok_max, int) and 1 <= tok_max < _MAX_REASONABLE_SEQ_LEN:
        return tok_max
    return None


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
        self._max_seq_length: int | None = None

    @property
    def model_name(self) -> str:
        return self._model_name

    def _load(self) -> Any:
        if self._model is None:
            self._model = self._model_factory(self._model_name, self.device)
            dim = _read_model_dimension(self._model)
            if dim is None:
                raise RetrievalError(
                    f"Embedding model {self._model_name!r} returned an invalid dimension."
                )
            self._dimension = dim
            self._max_seq_length = _read_model_max_seq_length(self._model)
        return self._model

    @property
    def dimension(self) -> int:
        if self._dimension is None:
            self._load()
        assert self._dimension is not None
        return self._dimension

    @property
    def max_seq_length(self) -> int | None:
        if self._model is None:
            self._load()
        return self._max_seq_length

    def count_tokens(self, text: str) -> int:
        if not text:
            return 0
        model = self._load()
        tokenizer = getattr(model, "tokenizer", None)
        if tokenizer is not None and hasattr(tokenizer, "encode"):
            encoded = tokenizer.encode(text, add_special_tokens=True, truncation=False)
            return len(encoded)
        return len(_WORD_RE.findall(text))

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

    def __init__(
        self,
        *,
        model_name: str = "test/hash-embedder",
        dimension: int = 16,
        max_seq_length: int | None = 512,
    ) -> None:
        if dimension < 1:
            raise ValueError("dimension must be >= 1")
        self._model_name = model_name
        self._dimension = dimension
        self._max_seq_length = max_seq_length

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dimension(self) -> int:
        return self._dimension

    @property
    def max_seq_length(self) -> int | None:
        return self._max_seq_length

    def count_tokens(self, text: str) -> int:
        return len(_WORD_RE.findall(text))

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
