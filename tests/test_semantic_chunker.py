from collections.abc import Sequence
from datetime import UTC, datetime

import pytest

from app.retrieval.embedder import HashEmbedder
from app.retrieval.models import SourceDocument
from app.retrieval.semantic_chunker import SemanticChunker, split_markdown_paragraphs


class _TopicEmbedder:
    """Deterministic embedder assigning orthogonal unit vectors by topic keyword."""

    model_name = "test/topic-embedder"
    dimension = 4

    def __init__(self, max_seq_length: int = 30) -> None:
        self.max_seq_length = max_seq_length

    def count_tokens(self, text: str) -> int:
        # Simulate subword expansion (+2 special tokens).
        return len(text.split()) + 2

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text in texts:
            lower = text.lower()
            if "proxy" in lower or "client" in lower:
                vectors.append([1.0, 0.0, 0.0, 0.0])
            elif "python" in lower or "3.8" in lower:
                vectors.append([0.0, 1.0, 0.0, 0.0])
            else:
                vectors.append([0.0, 0.0, 1.0, 0.0])
        return vectors

    def embed_query(self, query: str) -> list[float]:
        return self.embed_texts([query])[0]


def test_split_markdown_paragraphs_handles_headings_code_and_rst() -> None:
    text = """# Changelog

## 2.0.0

Removed old proxy argument.

```python
client = Client()
```

---

Python 3.8
----------
Dropped Python 3.8 support.
"""
    segments = split_markdown_paragraphs(text)
    assert segments[0] == "# Changelog"
    assert segments[1] == "## 2.0.0"
    assert "```python" in segments[3]
    assert any("Python 3.8" in seg for seg in segments)


def test_semantic_chunker_merges_similar_paragraphs_and_splits_distinct_topics() -> None:
    embedder = _TopicEmbedder(max_seq_length=60)
    chunker = SemanticChunker(embedder=embedder, similarity_threshold=0.8, min_tokens=5)
    now = datetime(2026, 2, 1, tzinfo=UTC)
    doc = SourceDocument(
        package="httpx",
        version_window="0.27.0..0.28.0",
        source_type="changelog",
        source_id="CHANGELOG.md#0.28.0",
        url="https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md/",
        title="0.28.0",
        text=(
            "Client removed proxy argument in constructor for synchronous calls.\n\n"
            "AsyncClient also removed proxy argument in constructor calls.\n\n"
            "Python 3.8 support was dropped in favor of Python 3.9 and newer."
        ),
        timestamp=now,
        metadata={"source_path": "CHANGELOG.md"},
    )

    chunks = chunker.chunk(doc)

    assert len(chunks) == 2
    assert "Client removed proxy" in chunks[0].content
    assert "AsyncClient also removed proxy" in chunks[0].content
    assert "Python 3.8 support" in chunks[1].content
    assert chunks[0].normalized_url == "https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"
    assert chunks[0].timestamp == now
    assert chunks[0].metadata == {"source_path": "CHANGELOG.md"}


def test_semantic_chunker_never_exceeds_embedder_max_seq_length() -> None:
    embedder = _TopicEmbedder(max_seq_length=20)
    chunker = SemanticChunker(embedder=embedder, similarity_threshold=0.5, min_tokens=5)

    # Identical-topic paragraphs + one oversized paragraph well above max_seq_length=20.
    huge_para = " ".join(f"client_sym_{i}" for i in range(45))
    doc = SourceDocument(
        package="demo",
        version_window="1.0.0..2.0.0",
        source_type="release",
        source_id="v2.0.0",
        url="https://github.com/org/demo/releases/tag/v2.0.0",
        text=f"Client breaking change one.\n\nClient breaking change two.\n\n{huge_para}",
    )

    chunks = chunker.chunk(doc)
    assert len(chunks) >= 4
    for chunk in chunks:
        assert embedder.count_tokens(chunk.content) <= embedder.max_seq_length


def test_semantic_chunker_validation_and_empty_document() -> None:
    embedder = HashEmbedder(max_seq_length=64)
    with pytest.raises(ValueError):
        SemanticChunker(embedder=embedder, similarity_threshold=1.5)
    with pytest.raises(ValueError):
        SemanticChunker(embedder=embedder, max_tokens=0)

    chunker = SemanticChunker(embedder=embedder)
    empty = SourceDocument(
        package="demo",
        version_window="1.0.0..2.0.0",
        source_type="release",
        source_id="v2.0.0",
        url="https://github.com/org/demo/releases/tag/v2.0.0",
        text="   ",
    )
    assert chunker.chunk(empty) == []
