import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from mcp.client import Client

from app.db.chunk_store import InMemoryChunkStore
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
from app.ingestion.snapshot import export_snapshot
from app.mcp_server.data_source import EvidenceDataSource
from app.mcp_server.models import make_evidence_id
from app.mcp_server.server import MCPServerContext, create_mcp_server
from app.retrieval.chunker import FixedSizeChunker
from app.retrieval.embedder import HashEmbedder
from app.retrieval.indexer import IndexService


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


@pytest.mark.asyncio
async def test_changelog_compare_and_file_at_tag_in_snapshot_mode(tmp_path: Path) -> None:
    case = make_fixture_case()
    # Make a large patch (> 40 lines) so compare_versions file_diff paginates into multiple chunks.
    assert case.compare_result is not None
    big_patch = "\n".join(f"+line_{i} = 'change_{i}'" for i in range(95))
    case.compare_result.files[0].patch = big_patch

    store = populate_memory_store(case)
    export_snapshot(store, "httpx", "0.27.0", "0.28.0", tmp_path)

    ds = EvidenceDataSource(mode="snapshot", snapshot_dir=tmp_path)
    server = create_mcp_server(MCPServerContext(data_source=ds, max_response_tokens=1800))

    async with Client(server) as session:
        # 1. get_changelog_section
        cl_res = await session.call_tool(
            "get_changelog_section",
            {
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "version_filter": "0.28",
            },
        )
        assert cl_res.is_error is False
        cl = json.loads(cl_res.content[0].text)
        assert cl["source_mode"] == "snapshot"
        assert len(cl["items"]) == 1
        assert cl["items"][0]["source_type"] == "changelog"
        assert "proxies" in cl["items"][0]["body"]
        assert cl["items"][0]["untrusted"] is True

        # 2. compare_versions summary omits raw patch bodies and reports file stats
        sum_res = await session.call_tool(
            "compare_versions",
            {"package": "httpx", "from_version": "0.27.0", "to_version": "0.28.0"},
        )
        assert sum_res.is_error is False
        summary = json.loads(sum_res.content[0].text)
        assert summary["view"] == "summary"
        assert summary["total_files"] == 2
        assert summary["total_commits"] == 2
        assert summary["files"][0]["filename"] == "httpx/_client.py"
        assert summary["files"][0]["has_patch"] is True
        assert summary["diff_chunks"] == []

        # 3. compare_versions file_diff returns paginated chunks on request
        diff1_res = await session.call_tool(
            "compare_versions",
            {
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "file_path": "httpx/_client.py",
                "limit": 1,
            },
        )
        assert diff1_res.is_error is False
        d1 = json.loads(diff1_res.content[0].text)
        assert d1["view"] == "file_diff"
        assert d1["total_items"] == 3
        assert len(d1["diff_chunks"]) == 1
        assert d1["diff_chunks"][0]["start_line"] == 1
        assert d1["diff_chunks"][0]["end_line"] == 40
        assert d1["truncated"] is True
        assert d1["next_cursor"] is not None

        diff2_res = await session.call_tool(
            "compare_versions",
            {
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "view": "file_diff",
                "file_path": "httpx/_client.py",
                "limit": 2,
                "cursor": d1["next_cursor"],
            },
        )
        d2 = json.loads(diff2_res.content[0].text)
        assert len(d2["diff_chunks"]) == 2
        assert d2["diff_chunks"][-1]["end_line"] == 95
        assert d2["truncated"] is False

        # 4. compare_versions commits view
        comm_res = await session.call_tool(
            "compare_versions",
            {
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "view": "commits",
                "limit": 1,
            },
        )
        comm = json.loads(comm_res.content[0].text)
        assert comm["view"] == "commits"
        assert len(comm["commits"]) == 1
        assert comm["commits"][0]["source_type"] == "compare_commit"
        assert comm["truncated"] is True

        # 5. get_file_at_tag reads stored changelog with line pagination
        file_res = await session.call_tool(
            "get_file_at_tag",
            {
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "path": "CHANGELOG.md",
                "ref": "0.28.0",
                "limit": 2,
            },
        )
        assert file_res.is_error is False
        fdata = json.loads(file_res.content[0].text)
        assert fdata["source_mode"] == "snapshot"
        assert fdata["evidence"]["source_type"] == "file"
        assert fdata["evidence"]["untrusted"] is True
        assert fdata["start_line"] == 1
        assert fdata["end_line"] == 2
        assert fdata["truncated"] is True
        assert fdata["next_cursor"] is not None


@pytest.mark.asyncio
async def test_search_prs_and_search_issues_filtering_and_post_release_cutoff() -> None:
    case = make_fixture_case()
    # Add a pre-release issue that must be excluded by default after_release_only=True.
    case.issues.append(
        Issue(
            package="httpx",
            version_window="0.27.0..0.28.0",
            number=3200,
            title="Old issue before 0.28.0 release",
            body="Filed before target release shipped.",
            url="https://github.com/encode/httpx/issues/3200",
            state="closed",
            created_at=datetime(2024, 10, 1, tzinfo=UTC),
            labels=["bug"],
            comments=5,
        )
    )
    store = populate_memory_store(case)
    ds = EvidenceDataSource(mode="db", ingestion_store=store)
    server = create_mcp_server(MCPServerContext(data_source=ds, max_response_tokens=2000))

    async with Client(server) as session:
        pr_res = await session.call_tool(
            "search_prs",
            {
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "query": "proxies",
                "label": "breaking",
            },
        )
        assert pr_res.is_error is False
        pr_data = json.loads(pr_res.content[0].text)
        assert pr_data["total_items"] == 1
        assert pr_data["items"][0]["number"] == 3301
        assert pr_data["items"][0]["source_type"] == "pr"
        assert pr_data["items"][0]["untrusted"] is True

        issue_res = await session.call_tool(
            "search_issues",
            {
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
            },
        )
        assert issue_res.is_error is False
        issue_data = json.loads(issue_res.content[0].text)
        numbers = [it["number"] for it in issue_data["items"]]
        assert numbers == [
            3401,
            3405,
        ]  # #3200 excluded by release_cutoff, #3401 first (14 comments)
        assert issue_data["release_cutoff"] is not None
        assert all(
            it["source_type"] == "issue" and it["untrusted"] is True for it in issue_data["items"]
        )

        # Query + state filter
        filtered = await session.call_tool(
            "search_issues",
            {
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "query": "proxies",
                "state": "closed",
            },
        )
        fdata = json.loads(filtered.content[0].text)
        assert [it["number"] for it in fdata["items"]] == [3401]


@pytest.mark.asyncio
async def test_search_code_context_uses_hybrid_retriever_and_filters_by_package_window() -> None:
    httpx_case = make_fixture_case()
    other_case = IngestedCase(
        sync_state=SyncState(
            package="otherpkg",
            from_version="1.0.0",
            to_version="2.0.0",
            version_window="1.0.0..2.0.0",
            status="complete",
            synced_at=datetime(2026, 2, 1, tzinfo=UTC),
        ),
        releases=[
            Release(
                package="otherpkg",
                version_window="1.0.0..2.0.0",
                tag_name="2.0.0",
                body="otherpkg also mentions proxies removed in 2.0.0",
                url="https://github.com/org/otherpkg/releases/tag/2.0.0",
            )
        ],
    )

    chunk_store = InMemoryChunkStore()
    embedder = HashEmbedder(dimension=16)
    IndexService(
        chunker=FixedSizeChunker(chunk_size=120, chunk_overlap=20),
        embedder=embedder,
        chunk_store=chunk_store,
        index_name="exp_hybrid",
    ).index_cases([httpx_case, other_case], rebuild=True)

    ds = EvidenceDataSource(
        mode="db",
        ingestion_store=populate_memory_store(httpx_case),
        chunk_store=chunk_store,
        retrieval_mode="hybrid",
        index_name="exp_hybrid",
        embedder=embedder,
    )
    server = create_mcp_server(MCPServerContext(data_source=ds, max_response_tokens=2000))

    async with Client(server) as session:
        res = await session.call_tool(
            "search_code_context",
            {
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "query": "proxies argument removed",
                "limit": 3,
            },
        )
        assert res.is_error is False
        data = json.loads(res.content[0].text)
        assert data["retrieval_mode"] == "hybrid"
        assert data["index_name"] == "exp_hybrid"
        assert len(data["items"]) >= 1
        assert all("otherpkg" not in item["url"] for item in data["items"])
        assert all(
            item["source_type"] == "chunk" and item["untrusted"] is True for item in data["items"]
        )

        # Restricting source_types=['pr'] returns only PR chunks
        pr_only = await session.call_tool(
            "search_code_context",
            {
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "query": "proxies",
                "source_types": ["pr"],
                "limit": 5,
            },
        )
        pr_data = json.loads(pr_only.content[0].text)
        assert len(pr_data["items"]) >= 1
        assert all(item["origin_source_type"] == "pr" for item in pr_data["items"])


@pytest.mark.asyncio
async def test_compare_versions_removed_file_uses_base_tag_never_head_tag() -> None:
    case = make_fixture_case()
    assert case.compare_result is not None
    case.compare_result.files.append(
        ChangedFile(
            filename="httpx/_compat.py",
            status="removed",
            additions=0,
            deletions=41,
            changes=41,
            patch="@@ -1,3 +0,0 @@\n-import ssl\n-def old(): pass\n",
        )
    )
    ds = EvidenceDataSource(mode="db", ingestion_store=populate_memory_store(case))
    server = create_mcp_server(MCPServerContext(data_source=ds, max_response_tokens=2000))

    async with Client(server) as session:
        summary_res = await session.call_tool(
            "compare_versions",
            {
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "view": "summary",
            },
        )
        assert summary_res.is_error is False
        summary_data = json.loads(summary_res.content[0].text)
        by_name = {item["filename"]: item for item in summary_data["files"]}
        removed_url = by_name["httpx/_compat.py"]["url"]
        modified_url = by_name["httpx/_client.py"]["url"]

        # Removed file URL must NEVER point to head_tag (0.28.0); it must use base_tag (0.27.0).
        assert "/blob/0.28.0/" not in removed_url
        assert removed_url == "https://github.com/encode/httpx/blob/0.27.0/httpx/_compat.py"
        assert modified_url == "https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py"

        # file_diff view for a removed file also uses base_tag (never head_tag).
        diff_res = await session.call_tool(
            "compare_versions",
            {
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "view": "file_diff",
                "file_path": "httpx/_compat.py",
            },
        )
        assert diff_res.is_error is False
        diff_data = json.loads(diff_res.content[0].text)
        assert len(diff_data["diff_chunks"]) == 1
        chunk_url = diff_data["diff_chunks"][0]["url"]
        assert "/blob/0.28.0/" not in chunk_url
        assert chunk_url == "https://github.com/encode/httpx/blob/0.27.0/httpx/_compat.py"
