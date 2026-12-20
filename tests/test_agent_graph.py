from pathlib import Path
from typing import Any

import pytest
from mcp.client import Client

from app.agent.gateway import InProcessToolGateway, McpToolGateway, ToolResult
from app.agent.graph import run_agent_graph
from app.ingestion.snapshot import export_snapshot
from app.mcp_server.data_source import EvidenceDataSource
from app.mcp_server.errors import MCPErrorPayload
from app.mcp_server.server import MCPServerContext, create_mcp_server
from tests.test_mcp_tools import make_fixture_case, populate_memory_store


class FakeToolGateway:
    """Scripted async ToolGateway recording calls for deterministic graph tests."""

    def __init__(self, responses: dict[str, list[ToolResult]]) -> None:
        self._responses = {k: list(v) for k, v in responses.items()}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, tool_name: str, arguments: dict[str, Any]) -> ToolResult:
        self.calls.append((tool_name, dict(arguments)))
        queue = self._responses.get(tool_name, [])
        if not queue:
            return ToolResult(
                tool_name=tool_name,
                ok=False,
                error=MCPErrorPayload(code="not_found", message=f"no fixture for {tool_name}"),
            )
        return queue.pop(0) if len(queue) > 1 else queue[0]


def _happy_responses() -> dict[str, list[ToolResult]]:
    return {
        "resolve_package": [
            ToolResult(
                tool_name="resolve_package",
                ok=True,
                data={
                    "source_mode": "snapshot",
                    "repo_full_name": "encode/httpx",
                    "repo_url": "https://github.com/encode/httpx",
                    "from_tag": "0.27.0",
                    "from_tag_confidence": "high",
                    "to_tag": "0.28.0",
                    "to_tag_confidence": "high",
                    "from_requires_python": ">=3.8",
                    "to_requires_python": ">=3.9",
                    "dependency_changes": [],
                    "evidence": [
                        {
                            "evidence_id": "ev_pypi_28",
                            "source_type": "pypi_metadata",
                            "url": "https://pypi.org/project/httpx/0.28.0",
                            "snippet": "httpx 0.28.0",
                            "untrusted": True,
                        }
                    ],
                },
            )
        ],
        "list_releases": [
            ToolResult(
                tool_name="list_releases",
                ok=True,
                data={
                    "items": [
                        {
                            "evidence_id": "ev_shared_dup",
                            "source_type": "release",
                            "url": "https://github.com/encode/httpx/releases/tag/0.28.0",
                            "snippet": "Removed proxies",
                            "tag_name": "0.28.0",
                            "body": "Removed deprecated proxies argument.",
                            "untrusted": True,
                        }
                    ],
                    "truncated": False,
                },
            )
        ],
        "get_changelog_section": [
            ToolResult(
                tool_name="get_changelog_section",
                ok=True,
                data={
                    "items": [
                        {
                            "evidence_id": "ev_shared_dup",
                            "source_type": "changelog",
                            "url": "https://github.com/encode/httpx/releases/tag/0.28.0",
                            "snippet": "Duplicate ID to test reducer",
                            "heading": "## 0.28.0",
                            "body": "Duplicate item.",
                            "untrusted": True,
                        },
                        {
                            "evidence_id": "ev_changelog_28",
                            "source_type": "changelog",
                            "url": "https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md",
                            "snippet": "Dropped Python 3.8",
                            "heading": "## 0.28.0",
                            "body": "Dropped support for Python 3.8.",
                            "untrusted": True,
                        },
                    ],
                    "truncated": False,
                },
            )
        ],
        "compare_versions": [
            ToolResult(
                tool_name="compare_versions",
                ok=True,
                data={
                    "files": [
                        {
                            "evidence_id": "ev_file_client",
                            "source_type": "compare_file",
                            "url": "https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py",
                            "snippet": "httpx/_client.py (modified: +4/-18)",
                            "filename": "httpx/_client.py",
                            "status": "modified",
                            "additions": 4,
                            "deletions": 18,
                            "has_patch": True,
                            "untrusted": True,
                        }
                    ],
                    "truncated": False,
                },
            )
        ],
        "search_prs": [
            ToolResult(
                tool_name="search_prs",
                ok=True,
                data={
                    "items": [
                        {
                            "evidence_id": "ev_pr_3301",
                            "source_type": "pr",
                            "url": "https://github.com/encode/httpx/pull/3301",
                            "snippet": "Drop deprecated proxies kwarg",
                            "number": 3301,
                            "title": "Drop deprecated proxies kwarg",
                            "body": "Removes proxies argument.",
                            "untrusted": True,
                        }
                    ],
                    "truncated": False,
                },
            )
        ],
        "search_issues": [
            ToolResult(
                tool_name="search_issues",
                ok=True,
                data={
                    "items": [
                        {
                            "evidence_id": "ev_issue_3401",
                            "source_type": "issue",
                            "url": "https://github.com/encode/httpx/issues/3401",
                            "snippet": "TypeError unexpected keyword proxies",
                            "number": 3401,
                            "title": "TypeError: unexpected keyword 'proxies'",
                            "body": "Broken after upgrading to 0.28.0.",
                            "state": "closed",
                            "comments": 14,
                            "untrusted": True,
                        }
                    ],
                    "truncated": False,
                },
            )
        ],
    }


@pytest.mark.asyncio
async def test_graph_happy_path_parallel_collect_deduplicates_and_computes_coverage() -> None:
    gw = FakeToolGateway(_happy_responses())

    final = await run_agent_graph(
        gw,
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
    )

    called_tools = {name for name, _ in gw.calls}
    assert called_tools == {
        "resolve_package",
        "list_releases",
        "get_changelog_section",
        "compare_versions",
        "search_prs",
        "search_issues",
    }

    # Duplicate ev_shared_dup across releases + changelog was merged to a single record.
    ev_ids = [rec.evidence_id for rec in final["evidence"]]
    assert len(ev_ids) == len(set(ev_ids))
    assert set(ev_ids) == {
        "ev_pypi_28",
        "ev_shared_dup",
        "ev_changelog_28",
        "ev_file_client",
        "ev_pr_3301",
        "ev_issue_3401",
    }
    assert all(rec.untrusted is True for rec in final["evidence"])

    coverage = final["coverage"]
    assert coverage is not None
    assert coverage.is_low_coverage is False
    assert set(coverage.sources_found) == {
        "mapped_tags",
        "releases",
        "changelog",
        "compare",
        "prs",
        "issues",
    }
    assert final["requests_used"] == 0
    assert final["steps_used"] == 9  # resolve + plan + 5 collect + gather + finalize
    assert final["stop_reason"] == "collected_evidence_only"
    assert final["report"] is not None
    assert final["report"].verdict == "unknown"


@pytest.mark.asyncio
async def test_graph_stops_early_on_tag_mapping_failure_without_collecting() -> None:
    gw = FakeToolGateway(
        {
            "resolve_package": [
                ToolResult(
                    tool_name="resolve_package",
                    ok=True,
                    data={
                        "source_mode": "db",
                        "repo_full_name": "org/pkg",
                        "from_tag": None,
                        "to_tag": "2.0.0",
                        "from_tag_confidence": "none",
                        "to_tag_confidence": "high",
                        "evidence": [],
                    },
                )
            ]
        }
    )

    final = await run_agent_graph(
        gw,
        package="pkg",
        from_version="1.0.0",
        to_version="2.0.0",
    )

    # Conditional edge skipped plan, collect, and gather completely.
    assert [name for name, _ in gw.calls] == ["resolve_package"]
    assert final["stop_reason"] == "tag_mapping_failed"
    assert final["steps_used"] == 2  # resolve + finalize
    assert final["requests_used"] == 0
    assert final["coverage"] is not None
    assert final["coverage"].is_low_coverage is True
    assert final["report"] is not None
    assert final["report"].verdict == "unknown"
    assert "Tag mapping failed" in final["report"].summary


@pytest.mark.asyncio
async def test_graph_retries_failed_tool_once_and_records_missing_coverage_gap() -> None:
    responses = _happy_responses()
    # search_prs fails once, then succeeds on retry.
    responses["search_prs"] = [
        ToolResult(
            tool_name="search_prs",
            ok=False,
            error=MCPErrorPayload(code="upstream_error", message="transient 502", retryable=True),
        ),
        responses["search_prs"][0],
    ]
    # changelog and compare fail persistently -> triggers low coverage (2 missing core sources).
    responses["get_changelog_section"] = [
        ToolResult(
            tool_name="get_changelog_section",
            ok=False,
            error=MCPErrorPayload(code="not_found", message="no changelog"),
        )
    ]
    responses["compare_versions"] = [
        ToolResult(
            tool_name="compare_versions",
            ok=False,
            error=MCPErrorPayload(code="not_found", message="no compare"),
        )
    ]

    gw = FakeToolGateway(responses)
    final = await run_agent_graph(
        gw,
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
    )

    outcomes_by_source = {o.source: o for o in final["source_outcomes"]}
    assert outcomes_by_source["prs"].ok is True
    assert outcomes_by_source["prs"].retried is True
    assert outcomes_by_source["changelog"].ok is False
    assert outcomes_by_source["compare"].ok is False

    coverage = final["coverage"]
    assert coverage is not None
    assert coverage.is_low_coverage is True
    assert "changelog" in coverage.sources_missing
    assert "compare" in coverage.sources_missing
    assert "releases" in coverage.sources_found
    assert "prs" in coverage.sources_found
    assert final["report"] is not None
    assert "failed_collection:changelog (not_found)" in final["report"].not_found
    assert "failed_collection:compare (not_found)" in final["report"].not_found


@pytest.mark.asyncio
async def test_graph_end_to_end_matches_across_in_process_and_mcp_snapshot_gateways(
    tmp_path: Path,
) -> None:
    case = make_fixture_case()
    store = populate_memory_store(case)
    export_snapshot(store, "httpx", "0.27.0", "0.28.0", tmp_path)

    ds = EvidenceDataSource(mode="snapshot", snapshot_dir=tmp_path)
    ctx = MCPServerContext(data_source=ds, max_response_tokens=2000)

    local_final = await run_agent_graph(
        InProcessToolGateway(ctx),
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
    )

    server = create_mcp_server(ctx)
    async with Client(server) as session:
        mcp_final = await run_agent_graph(
            McpToolGateway(session),
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
        )

    assert local_final["coverage"] == mcp_final["coverage"]
    assert local_final["coverage"] is not None
    assert local_final["coverage"].is_low_coverage is False
    assert {r.evidence_id for r in local_final["evidence"]} == {
        r.evidence_id for r in mcp_final["evidence"]
    }
    assert local_final["requests_used"] == 0
    assert mcp_final["requests_used"] == 0
    assert local_final["stop_reason"] == "collected_evidence_only"
    assert mcp_final["stop_reason"] == "collected_evidence_only"
