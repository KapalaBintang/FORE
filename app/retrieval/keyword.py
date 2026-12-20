from collections.abc import Sequence

from app.db.chunk_store import ChunkStore
from app.retrieval.models import RetrievedChunk


class KeywordRetriever:
    """Full-text keyword retriever using Postgres 'simple' tsvector configuration."""

    def __init__(self, *, store: ChunkStore, index_name: str = "default") -> None:
        self._store = store
        self._index_name = index_name

    def retrieve(
        self,
        query: str,
        *,
        top_k: int = 5,
        package: str | None = None,
        version_window: str | None = None,
        source_types: Sequence[str] | None = None,
    ) -> list[RetrievedChunk]:
        if top_k < 1:
            raise ValueError("top_k must be >= 1")
        cleaned = query.strip()
        if not cleaned:
            return []
        return self._store.search_keyword(
            cleaned,
            top_k=top_k,
            package=package,
            version_window=version_window,
            source_types=source_types,
            index_name=self._index_name,
        )
