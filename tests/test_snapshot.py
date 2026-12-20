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
    SyncState,
)
from app.ingestion.snapshot import export_snapshot, load_snapshot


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
        "sync_state",
        "version",
        "version",
        "release",
        "changelog_section",
        "compare_result",
        "pull_request",
        "issue",
    ]


def test_export_snapshot_missing_case_raises(tmp_path: Path) -> None:
    store = InMemoryIngestionStore()
    with pytest.raises(IngestionError, match="repo-analyst ingest"):
        export_snapshot(store, "missing", "1.0.0", "2.0.0", tmp_path)
