from datetime import UTC, datetime

import pytest

from app.ingestion.models import (
    ChangedFile,
    ChangelogSection,
    CommitSummary,
    CompareResult,
    IngestedCase,
    Issue,
    PullRequest,
    Release,
    SyncState,
)
from app.retrieval.chunker import FixedSizeChunker, documents_from_ingested_case
from app.retrieval.models import SourceDocument
from app.retrieval.urls import normalize_url


def test_normalize_url_strips_fragments_trailing_slashes_and_lowercases_host() -> None:
    assert (
        normalize_url("HTTPS://GitHub.COM/Encode/httpx/releases/tag/0.28.0/#breaking")
        == "https://github.com/Encode/httpx/releases/tag/0.28.0"
    )
    assert normalize_url("https://github.com/org/repo/") == "https://github.com/org/repo"
    assert (
        normalize_url("https://GitHub.com:443/org/repo/?tab=1#top")
        == "https://github.com/org/repo?tab=1"
    )


def test_fixed_size_chunker_windows_and_preserves_metadata() -> None:
    now = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)
    words = [f"word{i}" for i in range(25)]
    doc = SourceDocument(
        package="httpx",
        version_window="0.27.0..0.28.0",
        source_type="changelog",
        source_id="CHANGELOG.md#0.28.0",
        url="HTTPS://GitHub.com/encode/httpx/blob/0.28.0/CHANGELOG.md/#0280",
        title="0.28.0",
        text=" ".join(words),
        timestamp=now,
        metadata={"source_path": "CHANGELOG.md"},
    )

    chunker = FixedSizeChunker(chunk_size=10, chunk_overlap=3)
    chunks = chunker.chunk(doc)

    # Step is 7: windows [0:10], [7:17], [14:24], [21:25]
    assert len(chunks) == 4
    assert chunks[0].token_count == 10
    assert chunks[1].content.startswith("word7 word8 word9")
    assert chunks[-1].token_count == 4
    assert chunks[0].chunk_index == 0
    assert chunks[0].package == "httpx"
    assert chunks[0].version_window == "0.27.0..0.28.0"
    assert chunks[0].source_type == "changelog"
    assert chunks[0].normalized_url == "https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"
    assert chunks[0].timestamp == now
    assert chunks[0].metadata == {"source_path": "CHANGELOG.md"}

    # Deterministic chunk IDs across repeated calls.
    assert [c.chunk_id for c in chunker.chunk(doc)] == [c.chunk_id for c in chunks]


def test_fixed_size_chunker_validation_and_empty_text() -> None:
    with pytest.raises(ValueError):
        FixedSizeChunker(chunk_size=0, chunk_overlap=0)
    with pytest.raises(ValueError):
        FixedSizeChunker(chunk_size=10, chunk_overlap=10)

    chunker = FixedSizeChunker()
    empty = SourceDocument(
        package="demo",
        version_window="1.0.0..2.0.0",
        source_type="release",
        source_id="v2.0.0",
        url="https://github.com/org/demo/releases/tag/v2.0.0",
        text="   \n  ",
    )
    assert chunker.chunk(empty) == []


def test_documents_from_ingested_case_covers_all_five_source_types() -> None:
    now = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)
    case = IngestedCase(
        sync_state=SyncState(
            package="demo",
            from_version="1.0.0",
            to_version="2.0.0",
            version_window="1.0.0..2.0.0",
            status="complete",
            synced_at=now,
        ),
        releases=[
            Release(
                package="demo",
                version_window="1.0.0..2.0.0",
                tag_name="v2.0.0",
                body="Major release",
                url="https://github.com/org/demo/releases/tag/v2.0.0",
                published_at=now,
            )
        ],
        changelog_sections=[
            ChangelogSection(
                package="demo",
                version_window="1.0.0..2.0.0",
                source_path="CHANGELOG.md",
                heading="2.0.0",
                version="2.0.0",
                body="Removed old API",
                url="https://github.com/org/demo/blob/v2.0.0/CHANGELOG.md",
            )
        ],
        compare_result=CompareResult(
            package="demo",
            version_window="1.0.0..2.0.0",
            base_tag="v1.0.0",
            head_tag="v2.0.0",
            url="https://github.com/org/demo/compare/v1.0.0...v2.0.0",
            total_commits=1,
            commits=[
                CommitSummary(
                    sha="abcdef1234",
                    message="Remove deprecated client",
                    url="https://github.com/org/demo/commit/abcdef1234",
                )
            ],
            files=[ChangedFile(filename="demo/client.py", status="modified", additions=1)],
        ),
        pull_requests=[
            PullRequest(
                package="demo",
                version_window="1.0.0..2.0.0",
                number=42,
                title="Drop v1 client",
                url="https://github.com/org/demo/pull/42",
                merged_at=now,
                labels=["breaking"],
            )
        ],
        issues=[
            Issue(
                package="demo",
                version_window="1.0.0..2.0.0",
                number=99,
                title="ImportError after upgrade",
                url="https://github.com/org/demo/issues/99",
                state="open",
                created_at=now,
            )
        ],
    )

    docs = documents_from_ingested_case(case)
    assert [d.source_type for d in docs] == ["release", "changelog", "compare", "pr", "issue"]
    chunks = FixedSizeChunker().chunk_many(docs)
    assert len(chunks) == 5
