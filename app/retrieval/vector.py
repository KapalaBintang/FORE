from collections.abc import Sequence
from typing import Protocol

from app.db.chunk_store import ChunkStore
from app.retrieval.embedder import Embedder
from app.retrieval.exceptions import EmbeddingModelMismatchError, IndexNotBuiltError
from app.retrieval.models import RetrievedChunk


class Retriever(Protocol):
    def retrieve(
        self,
        query: str,
        *,
        top_k: int = 5,
        package: str | None = None,
        version_window: str | None = None,
        source_types: Sequence[str] | None = None,
    ) -> list[RetrievedChunk]: ...


class VectorRetriever:
    def __init__(
        self,
        *,
        embedder: Embedder,
        store: ChunkStore,
        index_name: str = "default",
    ) -> None:
        self._embedder = embedder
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

        meta = self._store.get_index_metadata(self._index_name)
        if meta is None:
            raise IndexNotBuiltError(
                f"Vector index {self._index_name!r} has not been built yet. "
                "Run 'repo-analyst index' first."
            )
        if (
            meta.embedding_model != self._embedder.model_name
            or meta.embedding_dim != self._embedder.dimension
        ):
            raise EmbeddingModelMismatchError(
                f"Index {self._index_name!r} was built with model {meta.embedding_model!r} "
                f"(dim={meta.embedding_dim}), refusing to query with "
                f"{self._embedder.model_name!r} (dim={self._embedder.dimension})."
            )

        query_vec = self._embedder.embed_query(cleaned)
        return self._store.search_vector(
            query_vec,
            embedding_model=self._embedder.model_name,
            embedding_dim=self._embedder.dimension,
            top_k=top_k,
            package=package,
            version_window=version_window,
            source_types=source_types,
            index_name=self._index_name,
        )
