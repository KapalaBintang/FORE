import logging
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from app.db.chunk_store import InMemoryChunkStore
from app.db.repository import InMemoryIngestionStore
from app.ingestion.models import (
    ChangelogSection,
    CompareResult,
    Issue,
    PackageVersion,
    PullRequest,
    Release,
    RepoRef,
    SyncState,
)
from app.ingestion.snapshot import export_snapshot
from app.retrieval.chunker import FixedSizeChunker
from app.retrieval.embedder import HashEmbedder
from app.retrieval.exceptions import EmbeddingModelMismatchError, RetrievalError
from app.retrieval.indexer import IndexService, load_case_from_snapshot
from app.retrieval.vector import VectorRetriever


def _create_snapshot_file(tmp_path: Path) -> Path:
    store = InMemoryIngestionStore()
    now = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)
    window = "1.0.0..2.0.0"
    store.upsert_package(
        "demo",
        RepoRef(
            owner="org",
            name="demo",
            source="project_urls",
            url="https://github.com/org/demo",
        ),
    )
    store.upsert_version(
        PackageVersion(
            package="demo",
            version="1.0.0",
            pypi_url="https://pypi.org/project/demo/1.0.0/",
        ),
        window,
    )
    store.upsert_releases(
        [
            Release(
                package="demo",
                version_window=window,
                tag_name="v2.0.0",
                body="Dropped legacy sync_fetch helper.",
                url="https://github.com/org/demo/releases/tag/v2.0.0",
                published_at=now,
            )
        ]
    )
    store.upsert_changelog_sections(
        [
            ChangelogSection(
                package="demo",
                version_window=window,
                source_path="CHANGELOG.md",
                heading="2.0.0",
                version="2.0.0",
                body="Removed sync_fetch function and tightened httpx dependency.",
                url="https://github.com/org/demo/blob/v2.0.0/CHANGELOG.md",
            )
        ]
    )
    store.upsert_compare_result(
        CompareResult(
            package="demo",
            version_window=window,
            base_tag="v1.0.0",
            head_tag="v2.0.0",
            url="https://github.com/org/demo/compare/v1.0.0...v2.0.0",
        )
    )
    store.upsert_pull_requests(
        [
            PullRequest(
                package="demo",
                version_window=window,
                number=14,
                title="Remove sync_fetch",
                url="https://github.com/org/demo/pull/14",
                merged_at=now,
            )
        ]
    )
    store.upsert_issues(
        [
            Issue(
                package="demo",
                version_window=window,
                number=21,
                title="ImportError: cannot import name sync_fetch",
                url="https://github.com/org/demo/issues/21",
                state="open",
                created_at=now,
            )
        ]
    )
    store.upsert_sync_state(
        SyncState(
            package="demo",
            from_version="1.0.0",
            to_version="2.0.0",
            version_window=window,
            repo_owner="org",
            repo_name="demo",
            from_tag="v1.0.0",
            to_tag="v2.0.0",
            from_tag_confidence="high",
            to_tag_confidence="high",
            status="complete",
            synced_at=now,
        )
    )
    return export_snapshot(
        store,
        "demo",
        "1.0.0",
        "2.0.0",
        tmp_path,
        snapshot_date=date(2026, 3, 1),
    )


def test_index_service_indexes_snapshot_and_retrieves_end_to_end(tmp_path: Path) -> None:
    snap_path = _create_snapshot_file(tmp_path)
    case = load_case_from_snapshot(snap_path)

    chunk_store = InMemoryChunkStore()
    embedder = HashEmbedder(model_name="test/hash-16", dimension=16)
    service = IndexService(
        chunker=FixedSizeChunker(chunk_size=100, chunk_overlap=20),
        embedder=embedder,
        chunk_store=chunk_store,
    )

    summary = service.index_cases([case])
    assert summary.cases_indexed == 1
    assert summary.documents_count == 5
    assert summary.chunks_count == 5
    assert summary.embedding_model == "test/hash-16"
    assert summary.embedding_dim == 16

    retriever = VectorRetriever(embedder=embedder, store=chunk_store)
    hits = retriever.retrieve("Removed sync_fetch function", top_k=3, package="demo")
    assert len(hits) == 3
    assert any("sync_fetch" in hit.chunk.content for hit in hits)

    # Re-indexing with a different model fails unless rebuild=True.
    other_embedder = HashEmbedder(model_name="test/other-32", dimension=32)
    other_service = IndexService(
        chunker=FixedSizeChunker(chunk_size=100, chunk_overlap=20),
        embedder=other_embedder,
        chunk_store=chunk_store,
    )
    with pytest.raises(EmbeddingModelMismatchError):
        other_service.index_cases([case], rebuild=False)

    rebuilt = other_service.index_cases([case], rebuild=True)
    assert rebuilt.embedding_model == "test/other-32"
    assert rebuilt.embedding_dim == 32


def test_load_case_from_snapshot_and_empty_cases_errors(tmp_path: Path) -> None:
    with pytest.raises(RetrievalError, match="Snapshot file not found"):
        load_case_from_snapshot(tmp_path / "missing.jsonl")

    service = IndexService(
        chunker=FixedSizeChunker(),
        embedder=HashEmbedder(),
        chunk_store=InMemoryChunkStore(),
    )
    with pytest.raises(RetrievalError, match="No ingested cases"):
        service.index_cases([])


def test_index_service_logs_and_stores_chunks_exceeding_max_length(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)
    window = "1.0.0..2.0.0"
    long_text = " ".join(f"symbol_{i}" for i in range(60))
    store = InMemoryIngestionStore()
    store.upsert_releases(
        [
            Release(
                package="demo",
                version_window=window,
                tag_name="v2.0.0",
                body=long_text,
                url="https://github.com/org/demo/releases/tag/v2.0.0",
                published_at=now,
            )
        ]
    )
    store.upsert_sync_state(
        SyncState(
            package="demo",
            from_version="1.0.0",
            to_version="2.0.0",
            version_window=window,
            status="complete",
            synced_at=now,
        )
    )
    case = store.load_case_data("demo", window)
    assert case is not None

    chunk_store = InMemoryChunkStore()
    # Chunk size 100 produces one chunk with ~63 words, deliberately exceeding max_seq_length=25.
    embedder = HashEmbedder(model_name="test/short-ctx", dimension=8, max_seq_length=25)
    service = IndexService(
        chunker=FixedSizeChunker(chunk_size=100, chunk_overlap=10),
        embedder=embedder,
        chunk_store=chunk_store,
    )

    with caplog.at_level(logging.WARNING):
        summary = service.index_cases([case])

    assert summary.chunks_count == 1
    assert summary.embedder_max_seq_length == 25
    assert summary.chunks_exceeding_max_length == 1
    assert any("exceed embedder" in rec.message for rec in caplog.records)

    meta = chunk_store.get_index_metadata()
    assert meta is not None
    assert meta.embedder_max_seq_length == 25
    assert meta.chunks_exceeding_max_length == 1
