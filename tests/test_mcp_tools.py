import json
from datetime import UTC, datetime

import pytest
from mcp.client import Client

from app.db.repository import InMemoryIngestionStore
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
    SyncState,
)
from app.mcp_server.data_source import EvidenceDataSource
from app.mcp_server.models import make_evidence_id
from app.mcp_server.server import MCPServerContext, create_mcp_server


def make_fixture_case() -> IngestedCase:
    window = "0.27.0..0.28.0"
    now = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)
    return IngestedCase(
        sync_state=SyncState(
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            version_window=window,
            repo_owner="encode",
            repo_name="httpx",
            from_tag="0.27.0",
            to_tag="0.28.0",
            from_tag_confidence="high",
            to_tag_confidence="high",
            status="complete",
            synced_at=now,
        ),
        versions=[
            PackageVersion(
                package="httpx",
                version="0.27.0",
                requires_python=">=3.8",
                requires_dist=["anyio", "certifi", "httpcore==1.*", "sniffio"],
                upload_time=datetime(2024, 2, 20, tzinfo=UTC),
                pypi_url="https://pypi.org/project/httpx/0.27.0/",
            ),
            PackageVersion(
                package="httpx",
                version="0.28.0",
                requires_python=">=3.9",
                requires_dist=["anyio", "certifi", "httpcore==1.*"],
                upload_time=datetime(2024, 11, 28, tzinfo=UTC),
                pypi_url="https://pypi.org/project/httpx/0.28.0/",
            ),
        ],
        releases=[
            Release(
                package="httpx",
                version_window=window,
                tag_name="0.28.0",
                name="Version 0.28.0",
                body="Removed deprecated `proxies` argument in favor of `proxy`.",
                url="https://github.com/encode/httpx/releases/tag/0.28.0",
                published_at=datetime(2024, 11, 28, tzinfo=UTC),
            ),
            Release(
                package="httpx",
                version_window=window,
                tag_name="0.28.0rc1",
                name="Version 0.28.0rc1",
                body="Release candidate.",
                url="https://github.com/encode/httpx/releases/tag/0.28.0rc1",
                published_at=datetime(2024, 11, 20, tzinfo=UTC),
                prerelease=True,
            ),
            Release(
                package="httpx",
                version_window=window,
                tag_name="0.27.2",
                name="Version 0.27.2",
                body="Bugfix release for streaming responses.",
                url="https://github.com/encode/httpx/releases/tag/0.27.2",
                published_at=datetime(2024, 8, 28, tzinfo=UTC),
            ),
        ],
        changelog_sections=[
            ChangelogSection(
                package="httpx",
                version_window=window,
                source_path="CHANGELOG.md",
                heading="## 0.28.0 (28th November, 2024)",
                version="0.28.0",
                body=(
                    "### Removed\n\n"
                    "- Removed deprecated `proxies` argument from `Client` and `AsyncClient`.\n"
                    "- Dropped support for Python 3.8."
                ),
                url="https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md",
            )
        ],
        compare_result=CompareResult(
            package="httpx",
            version_window=window,
            base_tag="0.27.0",
            head_tag="0.28.0",
            url="https://github.com/encode/httpx/compare/0.27.0...0.28.0",
            total_commits=2,
            commits=[
                CommitSummary(
                    sha="aaa111",
                    message="Remove deprecated proxies parameter",
                    author="tomchristie",
                    committed_at=datetime(2024, 11, 10, tzinfo=UTC),
                    url="https://github.com/encode/httpx/commit/aaa111",
                ),
                CommitSummary(
                    sha="bbb222",
                    message="Drop Python 3.8 support",
                    author="tomchristie",
                    committed_at=datetime(2024, 11, 15, tzinfo=UTC),
                    url="https://github.com/encode/httpx/commit/bbb222",
                ),
            ],
            files=[
                ChangedFile(
                    filename="httpx/_client.py",
                    status="modified",
                    additions=4,
                    deletions=18,
                    changes=22,
                    patch="@@ -10,5 +10,2 @@\n-    proxies=None,\n+    proxy=None,\n",
                ),
                ChangedFile(
                    filename="pyproject.toml",
                    status="modified",
                    additions=1,
                    deletions=1,
                    changes=2,
                    patch=(
                        '@@ -1,1 +1,1 @@\n-requires-python = ">=3.8"\n+requires-python = ">=3.9"\n'
                    ),
                ),
            ],
        ),
        pull_requests=[
            PullRequest(
                package="httpx",
                version_window=window,
                number=3301,
                title="Drop deprecated proxies kwarg",
                body="Removes the deprecated `proxies` argument on `httpx.Client`.",
                url="https://github.com/encode/httpx/pull/3301",
                merged_at=datetime(2024, 11, 10, tzinfo=UTC),
                labels=["breaking"],
            ),
            PullRequest(
                package="httpx",
                version_window=window,
                number=3310,
                title="Update docs examples",
                body="Minor documentation cleanup.",
                url="https://github.com/encode/httpx/pull/3310",
                merged_at=datetime(2024, 11, 12, tzinfo=UTC),
                labels=["docs"],
            ),
        ],
        issues=[
            Issue(
                package="httpx",
                version_window=window,
                number=3401,
                title="TypeError: Client.__init__() got unexpected keyword argument 'proxies'",
                body="Upgrading to 0.28.0 breaks callers passing proxies=...",
                url="https://github.com/encode/httpx/issues/3401",
                state="closed",
                created_at=datetime(2024, 11, 29, tzinfo=UTC),
                labels=["regression"],
                comments=14,
            ),
            Issue(
                package="httpx",
                version_window=window,
                number=3405,
                title="Question about HTTP/2 pooling",
                body="General usage question.",
                url="https://github.com/encode/httpx/issues/3405",
                state="open",
                created_at=datetime(2024, 12, 2, tzinfo=UTC),
                labels=["question"],
                comments=2,
            ),
        ],
    )


def populate_memory_store(case: IngestedCase) -> InMemoryIngestionStore:
    store = InMemoryIngestionStore()
    store.upsert_sync_state(case.sync_state)
    for ver in case.versions:
        store.upsert_version(ver, case.sync_state.version_window)
    store.upsert_releases(case.releases)
    store.upsert_changelog_sections(case.changelog_sections)
    if case.compare_result is not None:
        store.upsert_compare_result(case.compare_result)
    store.upsert_pull_requests(case.pull_requests)
    store.upsert_issues(case.issues)
    return store


@pytest.mark.asyncio
async def test_resolve_package_and_list_releases_in_db_mode() -> None:
    case = make_fixture_case()
    store = populate_memory_store(case)
    ds = EvidenceDataSource(mode="db", ingestion_store=store)
    server = create_mcp_server(MCPServerContext(data_source=ds, max_response_tokens=2000))

    async with Client(server) as session:
        res = await session.call_tool(
            "resolve_package",
            {"package": "httpx", "from_version": "0.27.0", "to_version": "0.28.0"},
        )
        assert res.is_error is False
        data = json.loads(res.content[0].text)
        assert data["ok"] is True
        assert data["source_mode"] == "db"
        assert data["repo_full_name"] == "encode/httpx"
        assert data["from_tag"] == "0.27.0"
        assert data["to_tag"] == "0.28.0"
        assert data["from_requires_python"] == ">=3.8"
        assert data["to_requires_python"] == ">=3.9"
        assert data["dependency_changes"] == [{"change": "removed", "requirement": "sniffio"}]
        assert len(data["evidence"]) == 2
        assert all(ev["untrusted"] is True for ev in data["evidence"])
        assert data["evidence"][0]["evidence_id"] == make_evidence_id(
            "pypi_metadata",
            "https://pypi.org/project/httpx/0.27.0",
            "0.27.0..0.28.0",
        )

        # list_releases with limit=1 exercises cursor pagination and excludes prereleases by default
        page1 = await session.call_tool(
            "list_releases",
            {"package": "httpx", "from_version": "0.27.0", "to_version": "0.28.0", "limit": 1},
        )
        assert page1.is_error is False
        p1 = json.loads(page1.content[0].text)
        assert p1["total_items"] == 2
        assert len(p1["items"]) == 1
        assert p1["items"][0]["tag_name"] == "0.28.0"
        assert p1["items"][0]["untrusted"] is True
        assert p1["truncated"] is True
        assert p1["next_cursor"] is not None

        page2 = await session.call_tool(
            "list_releases",
            {
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "limit": 1,
                "cursor": p1["next_cursor"],
            },
        )
        p2 = json.loads(page2.content[0].text)
        assert len(p2["items"]) == 1
        assert p2["items"][0]["tag_name"] == "0.27.2"
        assert p2["truncated"] is False
        assert p2["next_cursor"] is None
