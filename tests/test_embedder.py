import math
from collections.abc import Sequence

import pytest

from app.retrieval.embedder import (
    DEFAULT_EMBEDDING_MODEL,
    HashEmbedder,
    SentenceTransformerEmbedder,
    normalize_vector,
)


class _FakeTokenizer:
    def encode(
        self,
        text: str,
        *,
        add_special_tokens: bool = True,
        truncation: bool = False,
    ) -> list[int]:
        _ = truncation
        # Simulate subword expansion + [CLS]/[SEP] special tokens.
        pieces = text.split()
        extra = 2 if add_special_tokens else 0
        return list(range(len(pieces) * 2 + extra))


class _FakeSentenceTransformer:
    def __init__(self, dim: int = 4, max_seq_length: int = 512) -> None:
        self._dim = dim
        self.max_seq_length = max_seq_length
        self.tokenizer = _FakeTokenizer()
        self.calls: list[list[str]] = []

    def get_embedding_dimension(self) -> int:
        return self._dim

    def encode(
        self,
        sentences: Sequence[str],
        *,
        batch_size: int = 32,
        normalize_embeddings: bool = True,
        show_progress_bar: bool = False,
    ) -> list[list[float]]:
        _ = (batch_size, normalize_embeddings, show_progress_bar)
        self.calls.append(list(sentences))
        return [[float(len(s) + 1), 2.0, 0.0, 0.0][: self._dim] for s in sentences]


def test_normalize_vector_produces_unit_length() -> None:
    vec = normalize_vector([3.0, 4.0])
    assert math.isclose(vec[0], 0.6, rel_tol=1e-6)
    assert math.isclose(vec[1], 0.8, rel_tol=1e-6)
    assert math.isclose(sum(v * v for v in vec), 1.0, rel_tol=1e-6)
    assert normalize_vector([0.0, 0.0]) == [0.0, 0.0]


def test_sentence_transformer_embedder_reads_dim_batches_and_normalizes() -> None:
    created: list[tuple[str, str]] = []
    fake = _FakeSentenceTransformer(dim=4)

    def factory(model_name: str, device: str) -> _FakeSentenceTransformer:
        created.append((model_name, device))
        return fake

    embedder = SentenceTransformerEmbedder(
        DEFAULT_EMBEDDING_MODEL,
        batch_size=2,
        device="cpu",
        model_factory=factory,
    )
    assert embedder.model_name == DEFAULT_EMBEDDING_MODEL
    assert embedder.dimension == 4
    assert embedder.max_seq_length == 512
    assert embedder.count_tokens("one two three") == 8
    assert created == [(DEFAULT_EMBEDDING_MODEL, "cpu")]

    vectors = embedder.embed_texts(["a", "bb", "ccc", "dddd", "eeeee"])
    assert len(vectors) == 5
    assert [len(batch) for batch in fake.calls] == [2, 2, 1]
    for vec in vectors:
        assert len(vec) == 4
        assert math.isclose(sum(v * v for v in vec), 1.0, rel_tol=1e-6)

    query_vec = embedder.embed_query("breaking change")
    assert len(query_vec) == 4
    assert math.isclose(sum(v * v for v in query_vec), 1.0, rel_tol=1e-6)


def test_sentence_transformer_embedder_handles_empty_and_bad_batch_size() -> None:
    with pytest.raises(ValueError):
        SentenceTransformerEmbedder(batch_size=0)

    embedder = SentenceTransformerEmbedder(
        model_factory=lambda _m, _d: _FakeSentenceTransformer(dim=4)
    )
    assert embedder.embed_texts([]) == []


def test_hash_embedder_is_deterministic_and_unit_normalized() -> None:
    emb = HashEmbedder(model_name="test/h1", dimension=16)
    v1 = emb.embed_query("removed proxies parameter")
    v2 = emb.embed_query("removed proxies parameter")
    assert v1 == v2
    assert len(v1) == 16
    assert math.isclose(sum(x * x for x in v1), 1.0, rel_tol=1e-6)
