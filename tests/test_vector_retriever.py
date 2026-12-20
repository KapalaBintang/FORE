import pytest

from app.db.chunk_store import InMemoryChunkStore
from app.retrieval.chunker import FixedSizeChunker
from app.retrieval.embedder import HashEmbedder
from app.retrieval.exceptions import EmbeddingModelMismatchError, IndexNotBuiltError
from app.retrieval.models import SourceDocument
from app.retrieval.vector import VectorRetriever


def _build_populated_store(
    embedder: HashEmbedder,
) -> InMemoryChunkStore:
    store = InMemoryChunkStore()
    chunker = FixedSizeChunker(chunk_size=100, chunk_overlap=20)
    docs = [
        SourceDocument(
            package="httpx",
            version_window="0.27.0..0.28.0",
            source_type="changelog",
            source_id="CHANGELOG.md#0.28.0",
            url="https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md",
            text="Removed deprecated proxies argument from Client and AsyncClient.",
        ),
        SourceDocument(
            package="httpx",
            version_window="0.27.0..0.28.0",
            source_type="issue",
            source_id="issue-101",
            url="https://github.com/encode/httpx/issues/101",
            text="Typo fix in tutorial documentation for installation.",
        ),
        SourceDocument(
            package="pydantic",
            version_window="1.10.0..2.0.0",
            source_type="changelog",
            source_id="CHANGELOG.md#2.0.0",
            url="https://github.com/pydantic/pydantic/blob/v2.0.0/CHANGELOG.md",
            text="Removed deprecated proxies and validator v1 APIs.",
        ),
    ]
    chunks = chunker.chunk_many(docs)
    embeddings = embedder.embed_texts([c.content for c in chunks])
    store.ensure_index(
        embedding_model=embedder.model_name,
        embedding_dim=embedder.dimension,
        chunker_name=chunker.name,
    )
    store.upsert_chunks(
        chunks,
        embeddings,
        embedding_model=embedder.model_name,
        embedding_dim=embedder.dimension,
    )
    return store


def test_vector_retriever_ranks_top_k_and_filters() -> None:
    embedder = HashEmbedder(model_name="test/hash-16", dimension=16)
    store = _build_populated_store(embedder)
    retriever = VectorRetriever(embedder=embedder, store=store)

    hits = retriever.retrieve(
        "Removed deprecated proxies argument from Client",
        top_k=2,
        package="httpx",
        version_window="0.27.0..0.28.0",
    )
    assert len(hits) == 2
    assert hits[0].chunk.source_id == "CHANGELOG.md#0.28.0"
    assert hits[0].score > hits[1].score

    issue_only = retriever.retrieve(
        "documentation tutorial",
        top_k=5,
        package="httpx",
        source_types=["issue"],
    )
    assert len(issue_only) == 1
    assert issue_only[0].chunk.source_type == "issue"


def test_vector_retriever_refuses_mismatched_model_or_dim() -> None:
    index_embedder = HashEmbedder(model_name="test/model-a", dimension=16)
    store = _build_populated_store(index_embedder)

    wrong_model = HashEmbedder(model_name="test/model-b", dimension=16)
    with pytest.raises(EmbeddingModelMismatchError, match="test/model-a"):
        VectorRetriever(embedder=wrong_model, store=store).retrieve("proxies")

    wrong_dim = HashEmbedder(model_name="test/model-a", dimension=32)
    with pytest.raises(EmbeddingModelMismatchError):
        VectorRetriever(embedder=wrong_dim, store=store).retrieve("proxies")


def test_vector_retriever_raises_when_index_not_built_and_handles_blank_query() -> None:
    embedder = HashEmbedder(model_name="test/model-a", dimension=16)
    retriever = VectorRetriever(embedder=embedder, store=InMemoryChunkStore())

    assert retriever.retrieve("   ") == []
    with pytest.raises(IndexNotBuiltError):
        retriever.retrieve("breaking changes")
    with pytest.raises(ValueError):
        retriever.retrieve("breaking changes", top_k=0)


def test_filtered_search_returns_k_results_when_filter_drops_most_candidates() -> None:
    embedder = HashEmbedder(model_name="test/filter-16", dimension=16)
    chunker = FixedSizeChunker(chunk_size=100, chunk_overlap=20)
    store = InMemoryChunkStore()

    docs = [
        SourceDocument(
            package="other-pkg",
            version_window="1.0.0..2.0.0",
            source_type="changelog",
            source_id=f"other-{i}",
            url=f"https://github.com/org/other/issues/{i}",
            text=f"Removed proxies argument breaking change {i}",
        )
        for i in range(90)
    ]
    docs.extend(
        SourceDocument(
            package="target-pkg",
            version_window="1.0.0..2.0.0",
            source_type="changelog",
            source_id=f"target-{i}",
            url=f"https://github.com/org/target/blob/v2.0.0/CHANGELOG.md#{i}",
            text=f"Target release note entry {i} changed config defaults",
        )
        for i in range(7)
    )
    chunks = chunker.chunk_many(docs)
    embeddings = embedder.embed_texts([c.content for c in chunks])
    store.ensure_index(
        embedding_model=embedder.model_name,
        embedding_dim=embedder.dimension,
        chunker_name=chunker.name,
    )
    store.upsert_chunks(
        chunks,
        embeddings,
        embedding_model=embedder.model_name,
        embedding_dim=embedder.dimension,
    )

    retriever = VectorRetriever(embedder=embedder, store=store)
    hits = retriever.retrieve(
        "Removed proxies argument breaking change",
        top_k=5,
        package="target-pkg",
        version_window="1.0.0..2.0.0",
        source_types=["changelog"],
    )
    assert len(hits) == 5
    assert all(h.chunk.package == "target-pkg" for h in hits)
    assert all(h.chunk.version_window == "1.0.0..2.0.0" for h in hits)
    assert all(h.chunk.source_type == "changelog" for h in hits)
