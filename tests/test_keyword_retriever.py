import pytest

from app.db.chunk_store import InMemoryChunkStore
from app.retrieval.chunker import FixedSizeChunker
from app.retrieval.embedder import HashEmbedder
from app.retrieval.exceptions import IndexNotBuiltError
from app.retrieval.keyword import KeywordRetriever
from app.retrieval.models import SourceDocument


def test_keyword_retriever_matches_dotted_identifiers_and_versions_without_stemming() -> None:
    store = InMemoryChunkStore()
    embedder = HashEmbedder(dimension=8)
    chunker = FixedSizeChunker(chunk_size=100, chunk_overlap=20)
    docs = [
        SourceDocument(
            package="httpx",
            version_window="0.27.0..0.28.0",
            source_type="changelog",
            source_id="c1",
            url="https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md",
            text="Removed proxies parameter from httpx.AsyncClient in release 0.28.0.",
        ),
        SourceDocument(
            package="httpx",
            version_window="0.27.0..0.28.0",
            source_type="issue",
            source_id="i1",
            url="https://github.com/encode/httpx/issues/1",
            text="Updated README link formatting for contributors.",
        ),
    ]
    chunks = chunker.chunk_many(docs)
    embeddings = embedder.embed_texts([c.content for c in chunks])
    store.ensure_index(
        embedding_model=embedder.model_name,
        embedding_dim=embedder.dimension,
        chunker_name=chunker.name,
        index_name="kw_idx",
    )
    store.upsert_chunks(
        chunks,
        embeddings,
        embedding_model=embedder.model_name,
        embedding_dim=embedder.dimension,
        index_name="kw_idx",
    )

    retriever = KeywordRetriever(store=store, index_name="kw_idx")
    hits = retriever.retrieve("httpx.AsyncClient 0.28.0", top_k=5)
    assert len(hits) == 1
    assert hits[0].chunk.source_id == "c1"
    assert hits[0].score == 1.0

    # Queries against another unbuilt index name fail cleanly.
    with pytest.raises(IndexNotBuiltError):
        KeywordRetriever(store=store, index_name="missing_idx").retrieve("httpx.AsyncClient")
