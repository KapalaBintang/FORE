import hashlib
import logging
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Protocol

from app.extras import require_psycopg
from app.retrieval.embedder import normalize_vector
from app.retrieval.exceptions import (
    EmbeddingModelMismatchError,
    IndexNotBuiltError,
    RetrievalError,
)
from app.retrieval.models import Chunk, IndexMetadata, RetrievedChunk

_MAX_HNSW_VECTOR_DIM = 2000
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+(?:[.\-][A-Za-z0-9_]+)*")
_MAX_FTS_QUERY_TERMS = 64

logger = logging.getLogger(__name__)


def format_pgvector(vector: Sequence[float]) -> str:
    normalized = normalize_vector(vector)
    return "[" + ",".join(f"{v:.8f}" for v in normalized) + "]"


def extract_keyword_terms(query: str) -> list[str]:
    """Extract case-folded unstemmed terms preserving dotted identifiers and version strings."""
    seen: set[str] = set()
    terms: list[str] = []
    for match in _FTS_TOKEN_RE.findall(query):
        token = match.lower()
        if token and token not in seen:
            seen.add(token)
            terms.append(token)
            if len(terms) >= _MAX_FTS_QUERY_TERMS:
                break
    return terms


def _validate_dim(embedding_dim: int) -> int:
    if not isinstance(embedding_dim, int) or not (1 <= embedding_dim <= _MAX_HNSW_VECTOR_DIM):
        raise RetrievalError(
            f"Invalid embedding dimension {embedding_dim!r}; expected 1..{_MAX_HNSW_VECTOR_DIM}."
        )
    return embedding_dim


def hnsw_index_name_for(index_name: str) -> str:
    if index_name == "default":
        return "idx_chunks_embedding_hnsw"
    digest = hashlib.sha256(index_name.encode("utf-8")).hexdigest()[:12]
    return f"idx_chunks_hnsw_{digest}"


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
        config: dict[str, Any] | None = None,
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
        index_name: str = "default",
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

    def search_keyword(
        self,
        query: str,
        *,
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
        index_name: str = "default",
    ) -> int: ...


class InMemoryChunkStore:
    def __init__(self) -> None:
        self._indexes: dict[str, IndexMetadata] = {}
        self._chunks: dict[tuple[str, str], tuple[Chunk, list[float], str, int]] = {}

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
        config: dict[str, Any] | None = None,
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
            logger.info(
                "Rebuilding in-memory index %r (model=%s, dim=%d, chunker=%s).",
                index_name,
                embedding_model,
                dim,
                chunker_name,
            )
            keys_to_remove = [k for k in self._chunks if k[0] == index_name]
            for key in keys_to_remove:
                del self._chunks[key]

        meta = IndexMetadata(
            index_name=index_name,
            embedding_model=embedding_model,
            embedding_dim=dim,
            chunker_name=chunker_name,
            embedder_max_seq_length=embedder_max_seq_length,
            chunks_exceeding_max_length=chunks_exceeding_max_length,
            config=dict(config) if config else {},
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
        index_name: str = "default",
    ) -> int:
        if len(chunks) != len(embeddings):
            raise RetrievalError("chunks and embeddings lengths must match")
        dim = _validate_dim(embedding_dim)
        for chunk, embedding in zip(chunks, embeddings, strict=True):
            if len(embedding) != dim:
                raise RetrievalError(
                    f"Embedding dimension mismatch: expected {dim}, got {len(embedding)}."
                )
            self._chunks[(index_name, chunk.chunk_id)] = (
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
        for (row_index, _), (chunk, vec, _, _) in self._chunks.items():
            if row_index != index_name:
                continue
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

    def search_keyword(
        self,
        query: str,
        *,
        top_k: int = 5,
        package: str | None = None,
        version_window: str | None = None,
        source_types: Sequence[str] | None = None,
        index_name: str = "default",
    ) -> list[RetrievedChunk]:
        if self.get_index_metadata(index_name) is None:
            raise IndexNotBuiltError(
                f"Index {index_name!r} has not been built yet. Run 'repo-analyst index'."
            )
        terms = extract_keyword_terms(query)
        if not terms:
            return []

        allowed_types = set(source_types) if source_types else None
        scored: list[RetrievedChunk] = []
        for (row_index, _), (chunk, _, _, _) in self._chunks.items():
            if row_index != index_name:
                continue
            if package is not None and chunk.package != package:
                continue
            if version_window is not None and chunk.version_window != version_window:
                continue
            if allowed_types is not None and chunk.source_type not in allowed_types:
                continue
            doc_text = f"{chunk.title or ''} {chunk.content}"
            doc_tokens = extract_keyword_terms(doc_text)
            doc_set = set(doc_tokens)
            # Match full identifier/version tokens without stemming.
            matched_terms = [t for t in terms if t in doc_set]
            if not matched_terms:
                continue
            score = len(matched_terms) / len(terms)
            scored.append(RetrievedChunk(chunk=chunk, score=score))

        scored.sort(key=lambda item: (-item.score, item.chunk.chunk_id))
        return scored[:top_k]

    def count_chunks(
        self,
        *,
        package: str | None = None,
        version_window: str | None = None,
        index_name: str = "default",
    ) -> int:
        count = 0
        for (row_index, _), (chunk, _, _, _) in self._chunks.items():
            if row_index != index_name:
                continue
            if package is not None and chunk.package != package:
                continue
            if version_window is not None and chunk.version_window != version_window:
                continue
            count += 1
        return count


class PostgresChunkStore:
    def __init__(self, database_url: str) -> None:
        self._psycopg, self._sql, self._dict_row, self._jsonb = require_psycopg(
            "Postgres chunk store"
        )
        self._database_url = database_url

    def _connect(self) -> Any:
        return self._psycopg.connect(self._database_url, row_factory=self._dict_row)

    def get_index_metadata(self, index_name: str = "default") -> IndexMetadata | None:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT index_name, embedding_model, embedding_dim, chunker_name,
                       embedder_max_seq_length, chunks_exceeding_max_length,
                       config_json AS config, updated_at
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
        config: dict[str, Any] | None = None,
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
        hnsw_ident = hnsw_index_name_for(index_name)
        now = datetime.now(UTC)

        with self._connect() as conn, conn.cursor() as cur:
            if rebuild:
                logger.info(
                    "Rebuilding Postgres index %r (model=%s, dim=%d, chunker=%s).",
                    index_name,
                    embedding_model,
                    dim,
                    chunker_name,
                )
                cur.execute("DELETE FROM chunks WHERE index_name = %s", (index_name,))

            if needs_hnsw_recreate:
                cur.execute(
                    self._sql.SQL("DROP INDEX IF EXISTS {idx}").format(
                        idx=self._sql.Identifier(hnsw_ident)
                    )
                )
                # Dimension is validated as an int in [1, 2000], safe to embed as vector(dim).
                create_idx = self._sql.SQL(
                    "CREATE INDEX {idx} ON chunks "
                    "USING hnsw ((embedding::vector({dim})) vector_cosine_ops) "
                    "WHERE index_name = {index_name}"
                ).format(
                    idx=self._sql.Identifier(hnsw_ident),
                    dim=self._sql.Literal(dim),
                    index_name=self._sql.Literal(index_name),
                )
                cur.execute(create_idx)

            cur.execute(
                """
                INSERT INTO chunk_indexes (
                    index_name, embedding_model, embedding_dim, chunker_name,
                    embedder_max_seq_length, chunks_exceeding_max_length,
                    config_json, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (index_name) DO UPDATE SET
                    embedding_model = EXCLUDED.embedding_model,
                    embedding_dim = EXCLUDED.embedding_dim,
                    chunker_name = EXCLUDED.chunker_name,
                    embedder_max_seq_length = EXCLUDED.embedder_max_seq_length,
                    chunks_exceeding_max_length = EXCLUDED.chunks_exceeding_max_length,
                    config_json = EXCLUDED.config_json,
                    updated_at = EXCLUDED.updated_at
                """,
                (
                    index_name,
                    embedding_model,
                    dim,
                    chunker_name,
                    embedder_max_seq_length,
                    chunks_exceeding_max_length,
                    self._jsonb(dict(config) if config else {}),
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
            config=dict(config) if config else {},
            updated_at=now,
        )

    def upsert_chunks(
        self,
        chunks: Sequence[Chunk],
        embeddings: Sequence[Sequence[float]],
        *,
        embedding_model: str,
        embedding_dim: int,
        index_name: str = "default",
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
                    index_name,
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
                    self._jsonb(chunk.metadata),
                    embedding_model,
                    dim,
                    format_pgvector(embedding),
                )
            )

        with self._connect() as conn, conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO chunks (
                    index_name, chunk_id, package, version_window, source_type, source_id,
                    url, normalized_url, title, content, token_count, chunk_index,
                    source_timestamp, metadata, embedding_model, embedding_dim, embedding
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s::vector
                )
                ON CONFLICT (index_name, chunk_id) DO UPDATE SET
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
        index_name: str = "default",
    ) -> tuple[Any, list[Any]]:
        _, sql, _, _ = require_psycopg("Postgres chunk store")
        dim = _validate_dim(embedding_dim)
        vec_literal = format_pgvector(query_embedding)
        # Literal index_name matches the partial HNSW index predicate WHERE index_name = '...'
        where_clauses: list[Any] = [
            sql.SQL("index_name = {idx_name}").format(idx_name=sql.Literal(index_name))
        ]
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

        where_sql = sql.SQL("WHERE ") + sql.SQL(" AND ").join(where_clauses)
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
            index_name=index_name,
        )
        has_filter = package is not None or version_window is not None or bool(source_types)

        with self._connect() as conn, conn.cursor() as cur:
            if has_filter:
                # Ensure HNSW continues scanning past ef_search when selective filters drop
                # top unfiltered candidates (required on pgvector 0.8+ where default is 'off').
                cur.execute("SET LOCAL hnsw.iterative_scan = strict_order")
            cur.execute(query, params)
            rows = cur.fetchall()

        return self._rows_to_retrieved(rows)

    def search_keyword(
        self,
        query: str,
        *,
        top_k: int = 5,
        package: str | None = None,
        version_window: str | None = None,
        source_types: Sequence[str] | None = None,
        index_name: str = "default",
    ) -> list[RetrievedChunk]:
        if self.get_index_metadata(index_name) is None:
            raise IndexNotBuiltError(
                f"Index {index_name!r} has not been built yet. Run 'repo-analyst index'."
            )
        terms = extract_keyword_terms(query)
        if not terms:
            return []

        where_clauses: list[Any] = [
            self._sql.SQL("c.index_name = %s"),
            self._sql.SQL("c.fts_vector @@ q.tsq"),
        ]
        params: list[Any] = [terms, index_name]

        if package is not None:
            where_clauses.append(self._sql.SQL("c.package = %s"))
            params.append(package)
        if version_window is not None:
            where_clauses.append(self._sql.SQL("c.version_window = %s"))
            params.append(version_window)
        if source_types:
            where_clauses.append(self._sql.SQL("c.source_type = ANY(%s)"))
            params.append(list(source_types))

        params.append(top_k)
        where_sql = self._sql.SQL(" AND ").join(where_clauses)

        # Build OR-joined tsquery using 'simple' config so dotted identifiers and versions
        # are preserved without stemming.
        stmt = self._sql.SQL(
            """
            WITH q AS (
                SELECT string_agg(plainto_tsquery('simple', term)::text, ' | ')::tsquery AS tsq
                FROM unnest(%s::text[]) AS term
                WHERE plainto_tsquery('simple', term)::text <> ''
            )
            SELECT c.chunk_id, c.package, c.version_window, c.source_type, c.source_id,
                   c.url, c.normalized_url, c.title, c.content, c.token_count, c.chunk_index,
                   c.source_timestamp, c.metadata,
                   ts_rank_cd(c.fts_vector, q.tsq) AS score
            FROM chunks AS c
            CROSS JOIN q
            WHERE q.tsq IS NOT NULL AND {where_sql}
            ORDER BY score DESC, c.chunk_id ASC
            LIMIT %s
            """
        ).format(where_sql=where_sql)

        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(stmt, params)
            rows = cur.fetchall()

        return self._rows_to_retrieved(rows)

    @staticmethod
    def _rows_to_retrieved(rows: Sequence[dict[str, Any]]) -> list[RetrievedChunk]:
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
        index_name: str = "default",
    ) -> int:
        clauses: list[str] = ["index_name = %s"]
        params: list[Any] = [index_name]
        if package is not None:
            clauses.append("package = %s")
            params.append(package)
        if version_window is not None:
            clauses.append("version_window = %s")
            params.append(version_window)
        where = f"WHERE {' AND '.join(clauses)}"
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) AS cnt FROM chunks {where}", params)
            row = cur.fetchone()
        return int(row["cnt"]) if row is not None else 0
