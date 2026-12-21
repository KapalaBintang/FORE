from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from app.db.repository import InMemoryIngestionStore
from app.ingestion.exceptions import IngestionError
from app.ingestion.models import (
    ChangelogSection,
    CompareResult,
    Issue,
    PackageVersion,
    PullRequest,
    Release,
    RepoRef,
    SnapshotFileContent,
    SyncState,
)
from app.ingestion.snapshot import (
    SNAPSHOT_SCHEMA_VERSION,
    SnapshotFileCaps,
    export_snapshot,
    export_snapshot_with_stats,
    load_snapshot,
)
from app.retrieval.indexer import load_case_from_snapshot


def _seed_store() -> InMemoryIngestionStore:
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
    store.upsert_version(
        PackageVersion(
            package="demo",
            version="2.0.0",
            pypi_url="https://pypi.org/project/demo/2.0.0/",
        ),
        window,
    )
    store.upsert_releases(
        [
            Release(
                package="demo",
                version_window=window,
                tag_name="v2.0.0",
                url="https://github.com/org/demo/releases/tag/v2.0.0",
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
                body="Breaking change",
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
                number=7,
                title="Drop legacy",
                url="https://github.com/org/demo/pull/7",
            )
        ]
    )
    store.upsert_issues(
        [
            Issue(
                package="demo",
                version_window=window,
                number=9,
                title="Regression",
                url="https://github.com/org/demo/issues/9",
                state="open",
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
    return store


def test_export_snapshot_writes_deterministic_dated_jsonl(tmp_path: Path) -> None:
    store = _seed_store()
    out_dir = tmp_path / "demo-1-to-2"

    first_path = export_snapshot(
        store,
        "demo",
        "1.0.0",
        "2.0.0",
        out_dir,
        snapshot_date=date(2026, 3, 10),
    )
    first_bytes = first_path.read_text(encoding="utf-8")

    second_path = export_snapshot(
        store,
        "demo",
        "1.0.0",
        "2.0.0",
        out_dir,
        snapshot_date=date(2026, 3, 10),
    )
    assert first_path == second_path
    assert first_path.name == "2026-03-10.jsonl"
    assert second_path.read_text(encoding="utf-8") == first_bytes

    records = load_snapshot(first_path)
    record_types = [r["record_type"] for r in records]
    assert record_types == [
        "snapshot_meta",
        "sync_state",
        "version",
        "version",
        "release",
        "changelog_section",
        "compare_result",
        "pull_request",
        "issue",
    ]


def test_snapshot_v2_round_trip_with_bounded_file_contents_and_v1_compat(tmp_path: Path) -> None:
    store = _seed_store()
    files = [
        SnapshotFileContent(
            path="demo/client.py",
            from_ref="v1.0.0",
            to_ref="v2.0.0",
            from_content="def fetch(url, timeout=5):\n    return url\n",
            to_content="def fetch(url, *, timeout=10):\n    return url\n",
        ),
        SnapshotFileContent(
            path="demo/huge.py",
            from_ref="v1.0.0",
            to_ref="v2.0.0",
            from_content="x = 1\n" * 500,  # exceeds max_bytes_per_file=1024
            to_content="x = 2\n" * 500,
        ),
    ]

    stats = export_snapshot_with_stats(
        store,
        "demo",
        "1.0.0",
        "2.0.0",
        tmp_path / "v2",
        snapshot_date=date(2026, 3, 11),
        file_contents=files,
        caps=SnapshotFileCaps(max_files=5, max_bytes_per_file=1024, max_total_bytes=4096),
    )
    assert stats.schema_version == SNAPSHOT_SCHEMA_VERSION
    assert stats.files_captured == 1
    assert stats.files_skipped == 1
    assert stats.truncated is True
    assert stats.total_bytes > stats.file_contents_bytes > 0

    loaded = load_case_from_snapshot(stats.path)
    assert loaded.snapshot_schema_version == SNAPSHOT_SCHEMA_VERSION
    assert len(loaded.changed_file_contents) == 1
    assert loaded.changed_file_contents[0].path == "demo/client.py"
    assert loaded.file_contents_truncated is True

    # Backward compatibility: strip snapshot_meta & changed_file_content to simulate a v1 snapshot.
    v1_path = tmp_path / "v1.jsonl"
    v1_lines = [
        line
        for line in stats.path.read_text(encoding="utf-8").splitlines()
        if '"snapshot_meta"' not in line and '"changed_file_content"' not in line
    ]
    v1_path.write_text("\n".join(v1_lines) + "\n", encoding="utf-8")
    loaded_v1 = load_case_from_snapshot(v1_path)
    assert loaded_v1.snapshot_schema_version == 1
    assert loaded_v1.changed_file_contents == []


def test_export_snapshot_missing_case_raises(tmp_path: Path) -> None:
    store = InMemoryIngestionStore()
    with pytest.raises(IngestionError, match="repo-analyst ingest"):
        export_snapshot(store, "missing", "1.0.0", "2.0.0", tmp_path)
