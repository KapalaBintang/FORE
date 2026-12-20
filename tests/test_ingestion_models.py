from datetime import UTC, datetime

from app.ingestion.exceptions import GitHubAPIError, IngestionError
from app.ingestion.models import (
    ChangedFile,
    ChangelogSection,
    CommitSummary,
    CompareResult,
    IngestedCase,
    Issue,
    PackageVersion,
    PullRequest,
    Release,
    RepoRef,
    SyncState,
    TagMatch,
)


def test_repo_ref_full_name() -> None:
    ref = RepoRef(
        owner="pydantic",
        name="pydantic",
        source="project_urls",
        url="https://github.com/pydantic/pydantic",
    )
    assert ref.full_name == "pydantic/pydantic"


def test_ingested_case_round_trip_json() -> None:
    now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    case = IngestedCase(
        sync_state=SyncState(
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            version_window="0.27.0..0.28.0",
            repo_owner="encode",
            repo_name="httpx",
            from_tag="0.27.0",
            to_tag="0.28.0",
            from_tag_confidence="high",
            to_tag_confidence="high",
            status="complete",
            truncated={"commits": False, "prs": False, "issues": False},
            etags={"https://api.github.com/repos/encode/httpx/releases": '"abc"'},
            synced_at=now,
        ),
        versions=[
            PackageVersion(
                package="httpx",
                version="0.27.0",
                requires_python=">=3.8",
                requires_dist=["anyio", "certifi"],
                upload_time=now,
                pypi_url="https://pypi.org/project/httpx/0.27.0/",
            ),
        ],
        releases=[
            Release(
                package="httpx",
                version_window="0.27.0..0.28.0",
                tag_name="0.28.0",
                name="Version 0.28.0",
                body="Dropped deprecated proxies argument.",
                url="https://github.com/encode/httpx/releases/tag/0.28.0",
                published_at=now,
            ),
        ],
        changelog_sections=[
            ChangelogSection(
                package="httpx",
                version_window="0.27.0..0.28.0",
                source_path="CHANGELOG.md",
                heading="0.28.0",
                version="0.28.0",
                body="Removed proxies keyword argument.",
                url="https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md",
            ),
        ],
        compare_result=CompareResult(
            package="httpx",
            version_window="0.27.0..0.28.0",
            base_tag="0.27.0",
            head_tag="0.28.0",
            url="https://github.com/encode/httpx/compare/0.27.0...0.28.0",
            total_commits=1,
            commits=[
                CommitSummary(
                    sha="abc123",
                    message="Drop proxies argument",
                    author="tom",
                    committed_at=now,
                    url="https://github.com/encode/httpx/commit/abc123",
                ),
            ],
            files=[ChangedFile(filename="httpx/_client.py", status="modified", changes=12)],
        ),
        pull_requests=[
            PullRequest(
                package="httpx",
                version_window="0.27.0..0.28.0",
                number=42,
                title="Remove proxies argument",
                url="https://github.com/encode/httpx/pull/42",
                merged_at=now,
                labels=["breaking"],
            ),
        ],
        issues=[
            Issue(
                package="httpx",
                version_window="0.27.0..0.28.0",
                number=99,
                title="TypeError on proxies after upgrading",
                url="https://github.com/encode/httpx/issues/99",
                state="open",
                created_at=now,
            ),
        ],
    )

    restored = IngestedCase.model_validate_json(case.model_dump_json())
    assert restored == case


def test_tag_match_and_github_error() -> None:
    match = TagMatch(
        version="1.0.0",
        tag=None,
        matched=False,
        confidence="none",
        strategy="unmatched",
        reason="No matching tag found",
    )
    assert not match.matched
    err = GitHubAPIError("Rate limit exceeded", status_code=403)
    assert isinstance(err, IngestionError)
    assert err.status_code == 403
