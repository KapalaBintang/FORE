from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Protocol

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.retrieval.embedder import normalize_vector
from app.retrieval.exceptions import (
    EmbeddingModelMismatchError,
    IndexNotBuiltError,
    RetrievalError,
)
from app.retrieval.models import Chunk, IndexMetadata, RetrievedChunk

_MAX_HNSW_VECTOR_DIM = 2000


def format_pgvector(vector: Sequence[float]) -> str:
    normalized = normalize_vector(vector)
    return "[" + ",".join(f"{v:.8f}" for v in normalized) + "]"


def _validate_dim(embedding_dim: int) -> int:
    if not isinstance(embedding_dim, int) or not (1 <= embedding_dim <= _MAX_HNSW_VECTOR_DIM):
        raise RetrievalError(
            f"Invalid embedding dimension {embedding_dim!r}; expected 1..{_MAX_HNSW_VECTOR_DIM}."
        )
    return embedding_dim


class ChunkStore(Protocol):
    def get_index_metadata(self, index_name: str = "default") -> IndexMetadata | None: ...

    def ensure_index(
        self,
        *,
        embedding_model: str,
        embedding_dim: int,
        chunker_name: str,
        embedder_max_seq_length: int | None = None,
        chunks_exceeding_max_length: int = 0,
        rebuild: bool = False,
        index_name: str = "default",
    ) -> IndexMetadata: ...

    def upsert_chunks(
        self,
        chunks: Sequence[Chunk],
        embeddings: Sequence[Sequence[float]],
        *,
        embedding_model: str,
        embedding_dim: int,
    ) -> int: ...

    def search_vector(
        self,
        query_embedding: Sequence[float],
        *,
        embedding_model: str,
        embedding_dim: int,
        top_k: int = 5,
        package: str | None = None,
        version_window: str | None = None,
        source_types: Sequence[str] | None = None,
        index_name: str = "default",
    ) -> list[RetrievedChunk]: ...

    def count_chunks(
        self,
        *,
        package: str | None = None,
        version_window: str | None = None,
    ) -> int: ...


class InMemoryChunkStore:
    def __init__(self) -> None:
        self._indexes: dict[str, IndexMetadata] = {}
        self._chunks: dict[str, tuple[Chunk, list[float], str, int]] = {}

    def get_index_metadata(self, index_name: str = "default") -> IndexMetadata | None:
        return self._indexes.get(index_name)

    def ensure_index(
        self,
        *,
        embedding_model: str,
        embedding_dim: int,
        chunker_name: str,
        embedder_max_seq_length: int | None = None,
        chunks_exceeding_max_length: int = 0,
        rebuild: bool = False,
        index_name: str = "default",
    ) -> IndexMetadata:
        dim = _validate_dim(embedding_dim)
        existing = self._indexes.get(index_name)
        if (
            existing is not None
            and not rebuild
            and (existing.embedding_model != embedding_model or existing.embedding_dim != dim)
        ):
            raise EmbeddingModelMismatchError(
                f"Index {index_name!r} was built with model {existing.embedding_model!r} "
                f"(dim={existing.embedding_dim}), cannot index with {embedding_model!r} "
                f"(dim={dim}). Re-run with --rebuild to replace the index."
            )
        if rebuild:
            self._chunks.clear()

        meta = IndexMetadata(
            index_name=index_name,
            embedding_model=embedding_model,
            embedding_dim=dim,
            chunker_name=chunker_name,
            embedder_max_seq_length=embedder_max_seq_length,
            chunks_exceeding_max_length=chunks_exceeding_max_length,
            updated_at=datetime.now(UTC),
        )
        self._indexes[index_name] = meta
        return meta

    def upsert_chunks(
        self,
        chunks: Sequence[Chunk],
        embeddings: Sequence[Sequence[float]],
        *,
        embedding_model: str,
        embedding_dim: int,
    ) -> int:
        if len(chunks) != len(embeddings):
            raise RetrievalError("chunks and embeddings lengths must match")
        dim = _validate_dim(embedding_dim)
        for chunk, embedding in zip(chunks, embeddings, strict=True):
            if len(embedding) != dim:
                raise RetrievalError(
                    f"Embedding dimension mismatch: expected {dim}, got {len(embedding)}."
                )
            self._chunks[chunk.chunk_id] = (
                chunk,
                normalize_vector(embedding),
                embedding_model,
                dim,
            )
        return len(chunks)

    def search_vector(
        self,
        query_embedding: Sequence[float],
        *,
        embedding_model: str,
        embedding_dim: int,
        top_k: int = 5,
        package: str | None = None,
        version_window: str | None = None,
        source_types: Sequence[str] | None = None,
        index_name: str = "default",
    ) -> list[RetrievedChunk]:
        meta = self.get_index_metadata(index_name)
        if meta is None:
            raise IndexNotBuiltError(
                f"Vector index {index_name!r} has not been built yet. Run 'repo-analyst index'."
            )
        if meta.embedding_model != embedding_model or meta.embedding_dim != embedding_dim:
            raise EmbeddingModelMismatchError(
                f"Index {index_name!r} was built with model {meta.embedding_model!r} "
                f"(dim={meta.embedding_dim}), refusing to query with {embedding_model!r} "
                f"(dim={embedding_dim})."
            )
        if len(query_embedding) != embedding_dim:
            raise RetrievalError(
                f"Query embedding dimension {len(query_embedding)} does not match {embedding_dim}."
            )

        q_vec = normalize_vector(query_embedding)
        allowed_types = set(source_types) if source_types else None
        scored: list[RetrievedChunk] = []
        for chunk, vec, _, _ in self._chunks.values():
            if package is not None and chunk.package != package:
                continue
            if version_window is not None and chunk.version_window != version_window:
                continue
            if allowed_types is not None and chunk.source_type not in allowed_types:
                continue
            cosine_sim = sum(a * b for a, b in zip(q_vec, vec, strict=True))
            scored.append(RetrievedChunk(chunk=chunk, score=cosine_sim))

        scored.sort(key=lambda item: (-item.score, item.chunk.chunk_id))
        return scored[:top_k]

    def count_chunks(
        self,
        *,
        package: str | None = None,
        version_window: str | None = None,
    ) -> int:
        count = 0
        for chunk, _, _, _ in self._chunks.values():
            if package is not None and chunk.package != package:
                continue
            if version_window is not None and chunk.version_window != version_window:
                continue
            count += 1
        return count


class PostgresChunkStore:
    def __init__(self, database_url: str) -> None:
        self._database_url = database_url

    def _connect(self) -> psycopg.Connection[dict[str, Any]]:
        return psycopg.connect(self._database_url, row_factory=dict_row)

    def get_index_metadata(self, index_name: str = "default") -> IndexMetadata | None:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT index_name, embedding_model, embedding_dim, chunker_name,
                       embedder_max_seq_length, chunks_exceeding_max_length, updated_at
                FROM chunk_indexes
                WHERE index_name = %s
                """,
                (index_name,),
            )
            row = cur.fetchone()
        return IndexMetadata.model_validate(row) if row is not None else None

    def ensure_index(
        self,
        *,
        embedding_model: str,
        embedding_dim: int,
        chunker_name: str,
        embedder_max_seq_length: int | None = None,
        chunks_exceeding_max_length: int = 0,
        rebuild: bool = False,
        index_name: str = "default",
    ) -> IndexMetadata:
        dim = _validate_dim(embedding_dim)
        existing = self.get_index_metadata(index_name)
        if (
            existing is not None
            and not rebuild
            and (existing.embedding_model != embedding_model or existing.embedding_dim != dim)
        ):
            raise EmbeddingModelMismatchError(
                f"Index {index_name!r} was built with model {existing.embedding_model!r} "
                f"(dim={existing.embedding_dim}), cannot index with {embedding_model!r} "
                f"(dim={dim}). Re-run with --rebuild to replace the index."
            )

        needs_hnsw_recreate = rebuild or existing is None or existing.embedding_dim != dim

        now = datetime.now(UTC)
        with self._connect() as conn, conn.cursor() as cur:
            if rebuild:
                cur.execute("TRUNCATE TABLE chunks")

            if needs_hnsw_recreate:
                cur.execute("DROP INDEX IF EXISTS idx_chunks_embedding_hnsw")
                # Dimension is validated as an int in [1, 2000], safe to embed as vector(dim).
                create_idx = sql.SQL(
                    "CREATE INDEX idx_chunks_embedding_hnsw ON chunks "
                    "USING hnsw ((embedding::vector({dim})) vector_cosine_ops)"
                ).format(dim=sql.Literal(dim))
                cur.execute(create_idx)

            cur.execute(
                """
                INSERT INTO chunk_indexes (
                    index_name, embedding_model, embedding_dim, chunker_name,
                    embedder_max_seq_length, chunks_exceeding_max_length, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (index_name) DO UPDATE SET
                    embedding_model = EXCLUDED.embedding_model,
                    embedding_dim = EXCLUDED.embedding_dim,
                    chunker_name = EXCLUDED.chunker_name,
                    embedder_max_seq_length = EXCLUDED.embedder_max_seq_length,
                    chunks_exceeding_max_length = EXCLUDED.chunks_exceeding_max_length,
                    updated_at = EXCLUDED.updated_at
                """,
                (
                    index_name,
                    embedding_model,
                    dim,
                    chunker_name,
                    embedder_max_seq_length,
                    chunks_exceeding_max_length,
                    now,
                ),
            )
            conn.commit()

        return IndexMetadata(
            index_name=index_name,
            embedding_model=embedding_model,
            embedding_dim=dim,
            chunker_name=chunker_name,
            embedder_max_seq_length=embedder_max_seq_length,
            chunks_exceeding_max_length=chunks_exceeding_max_length,
            updated_at=now,
        )

    def upsert_chunks(
        self,
        chunks: Sequence[Chunk],
        embeddings: Sequence[Sequence[float]],
        *,
        embedding_model: str,
        embedding_dim: int,
    ) -> int:
        if len(chunks) != len(embeddings):
            raise RetrievalError("chunks and embeddings lengths must match")
        if not chunks:
            return 0
        dim = _validate_dim(embedding_dim)
        rows = []
        for chunk, embedding in zip(chunks, embeddings, strict=True):
            if len(embedding) != dim:
                raise RetrievalError(
                    f"Embedding dimension mismatch: expected {dim}, got {len(embedding)}."
                )
            rows.append(
                (
                    chunk.chunk_id,
                    chunk.package,
                    chunk.version_window,
                    chunk.source_type,
                    chunk.source_id,
                    chunk.url,
                    chunk.normalized_url,
                    chunk.title,
                    chunk.content,
                    chunk.token_count,
                    chunk.chunk_index,
                    chunk.timestamp,
                    Jsonb(chunk.metadata),
                    embedding_model,
                    dim,
                    format_pgvector(embedding),
                )
            )

        with self._connect() as conn, conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO chunks (
                    chunk_id, package, version_window, source_type, source_id,
                    url, normalized_url, title, content, token_count, chunk_index,
                    source_timestamp, metadata, embedding_model, embedding_dim, embedding
                )
                VALUES (
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s::vector
                )
                ON CONFLICT (chunk_id) DO UPDATE SET
                    url = EXCLUDED.url,
                    normalized_url = EXCLUDED.normalized_url,
                    title = EXCLUDED.title,
                    content = EXCLUDED.content,
                    token_count = EXCLUDED.token_count,
                    source_timestamp = EXCLUDED.source_timestamp,
                    metadata = EXCLUDED.metadata,
                    embedding_model = EXCLUDED.embedding_model,
                    embedding_dim = EXCLUDED.embedding_dim,
                    embedding = EXCLUDED.embedding
                """,
                rows,
            )
            conn.commit()
        return len(rows)

    @staticmethod
    def build_vector_search_query(
        query_embedding: Sequence[float],
        *,
        embedding_dim: int,
        top_k: int = 5,
        package: str | None = None,
        version_window: str | None = None,
        source_types: Sequence[str] | None = None,
    ) -> tuple[sql.Composed, list[Any]]:
        dim = _validate_dim(embedding_dim)
        vec_literal = format_pgvector(query_embedding)
        where_clauses: list[sql.Composed] = []
        params: list[Any] = [vec_literal]

        if package is not None:
            where_clauses.append(sql.SQL("package = %s"))
            params.append(package)
        if version_window is not None:
            where_clauses.append(sql.SQL("version_window = %s"))
            params.append(version_window)
        if source_types:
            where_clauses.append(sql.SQL("source_type = ANY(%s)"))
            params.append(list(source_types))

        where_sql = (
            sql.SQL("WHERE ") + sql.SQL(" AND ").join(where_clauses)
            if where_clauses
            else sql.SQL("")
        )
        params.extend([vec_literal, top_k])

        query = sql.SQL(
            """
            SELECT chunk_id, package, version_window, source_type, source_id,
                   url, normalized_url, title, content, token_count, chunk_index,
                   source_timestamp, metadata,
                   1.0 - ((embedding::vector({dim})) <=> %s::vector({dim})) AS score
            FROM chunks
            {where_sql}
            ORDER BY (embedding::vector({dim})) <=> %s::vector({dim})
            LIMIT %s
            """
        ).format(dim=sql.Literal(dim), where_sql=where_sql)
        return query, params

    def search_vector(
        self,
        query_embedding: Sequence[float],
        *,
        embedding_model: str,
        embedding_dim: int,
        top_k: int = 5,
        package: str | None = None,
        version_window: str | None = None,
        source_types: Sequence[str] | None = None,
        index_name: str = "default",
    ) -> list[RetrievedChunk]:
        meta = self.get_index_metadata(index_name)
        if meta is None:
            raise IndexNotBuiltError(
                f"Vector index {index_name!r} has not been built yet. Run 'repo-analyst index'."
            )
        dim = _validate_dim(embedding_dim)
        if meta.embedding_model != embedding_model or meta.embedding_dim != dim:
            raise EmbeddingModelMismatchError(
                f"Index {index_name!r} was built with model {meta.embedding_model!r} "
                f"(dim={meta.embedding_dim}), refusing to query with {embedding_model!r} "
                f"(dim={dim})."
            )
        if len(query_embedding) != dim:
            raise RetrievalError(
                f"Query embedding dimension {len(query_embedding)} does not match {dim}."
            )

        query, params = self.build_vector_search_query(
            query_embedding,
            embedding_dim=dim,
            top_k=top_k,
            package=package,
            version_window=version_window,
            source_types=source_types,
        )
        has_filter = package is not None or version_window is not None or bool(source_types)

        with self._connect() as conn, conn.cursor() as cur:
            if has_filter:
                # Ensure HNSW continues scanning past ef_search when selective filters drop
                # top unfiltered candidates (required on pgvector 0.8+ where default is 'off').
                cur.execute("SET LOCAL hnsw.iterative_scan = strict_order")
            cur.execute(query, params)
            rows = cur.fetchall()

        results: list[RetrievedChunk] = []
        for row in rows:
            chunk = Chunk(
                chunk_id=str(row["chunk_id"]),
                package=str(row["package"]),
                version_window=str(row["version_window"]),
                source_type=row["source_type"],
                source_id=str(row["source_id"]),
                url=str(row["url"]),
                normalized_url=str(row["normalized_url"]),
                title=row["title"],
                content=str(row["content"]),
                token_count=int(row["token_count"]),
                chunk_index=int(row["chunk_index"]),
                timestamp=row["source_timestamp"],
                metadata=dict(row["metadata"] or {}),
            )
            results.append(RetrievedChunk(chunk=chunk, score=float(row["score"])))
        return results

    def count_chunks(
        self,
        *,
        package: str | None = None,
        version_window: str | None = None,
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if package is not None:
            clauses.append("package = %s")
            params.append(package)
        if version_window is not None:
            clauses.append("version_window = %s")
            params.append(version_window)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) AS cnt FROM chunks {where}", params)
            row = cur.fetchone()
        return int(row["cnt"]) if row is not None else 0
