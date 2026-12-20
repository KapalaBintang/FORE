from typing import Any

import pytest

from app.agent.gateway import ToolResult
from app.agent.nodes import (
    dispatch_collect,
    make_collect_node,
    make_gather_node,
    make_plan_node,
    make_resolve_node,
    make_stub_finalize_node,
    route_after_resolve,
)
from app.agent.state import (
    CollectionTask,
    CollectTaskInput,
    EvidenceRecord,
    ResolvedMeta,
    SourceOutcome,
    initial_agent_state,
)
from app.mcp_server.errors import MCPErrorPayload


class _StubGateway:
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
                error=MCPErrorPayload(code="not_found", message="missing"),
            )
        return queue.pop(0) if len(queue) > 1 else queue[0]


@pytest.mark.asyncio
async def test_resolve_and_plan_nodes_happy_path_and_tag_failure_route() -> None:
    gw = _StubGateway(
        {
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
                        "dependency_changes": [{"change": "removed", "requirement": "sniffio"}],
                        "evidence": [
                            {
                                "evidence_id": "ev_pypi_1",
                                "source_type": "pypi_metadata",
                                "url": "https://pypi.org/project/httpx/0.28.0",
                                "snippet": "httpx 0.28.0 requires_python>=3.9",
                                "untrusted": True,
                            }
                        ],
                    },
                )
            ]
        }
    )

    state = initial_agent_state("httpx", "0.27.0", "0.28.0")
    res_update = await make_resolve_node(gw)(state)
    state["resolved"] = res_update["resolved"]
    assert state["resolved"].tags_mapped is True
    assert route_after_resolve(state) == "plan"
    assert len(res_update["evidence"]) == 1
    assert res_update["evidence"][0].evidence_id == "ev_pypi_1"

    plan_update = await make_plan_node()(state)
    state["plan"] = plan_update["plan"]
    assert [t.source for t in state["plan"]] == [
        "releases",
        "changelog",
        "compare",
        "prs",
        "issues",
    ]
    sends = dispatch_collect(state)
    assert len(sends) == 5
    assert all(s.node == "collect" for s in sends)

    # Unmapped tags route straight to finalize with stop_reason='tag_mapping_failed'
    unmapped_gw = _StubGateway(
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
    bad_state = initial_agent_state("pkg", "1.0.0", "2.0.0")
    bad_update = await make_resolve_node(unmapped_gw)(bad_state)
    bad_state["resolved"] = bad_update["resolved"]
    assert bad_update["stop_reason"] == "tag_mapping_failed"
    assert route_after_resolve(bad_state) == "finalize"


@pytest.mark.asyncio
async def test_collect_node_retries_once_and_handles_persistent_failure() -> None:
    transient_gw = _StubGateway(
        {
            "search_prs": [
                ToolResult(
                    tool_name="search_prs",
                    ok=False,
                    error=MCPErrorPayload(
                        code="upstream_error", message="temp 503", retryable=True
                    ),
                ),
                ToolResult(
                    tool_name="search_prs",
                    ok=True,
                    data={
                        "items": [
                            {
                                "evidence_id": "ev_pr_3301",
                                "source_type": "pr",
                                "url": "https://github.com/encode/httpx/pull/3301",
                                "snippet": "Drop proxies",
                                "number": 3301,
                                "title": "Drop deprecated proxies kwarg",
                                "body": "Removes proxies argument.",
                                "untrusted": True,
                            }
                        ],
                        "truncated": True,
                    },
                ),
            ]
        }
    )

    pr_task = CollectionTask(
        source="prs",
        tool_name="search_prs",
        arguments={"package": "httpx", "from_version": "0.27.0", "to_version": "0.28.0"},
    )
    payload = CollectTaskInput(
        task=pr_task,
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        repo_override=None,
    )
    out = await make_collect_node(transient_gw)(payload)
    assert len(transient_gw.calls) == 2
    assert len(out["evidence"]) == 1
    assert out["evidence"][0].evidence_id == "ev_pr_3301"
    assert out["source_outcomes"][0].ok is True
    assert out["source_outcomes"][0].retried is True
    assert out["source_outcomes"][0].truncated is True

    # Persistent failure retries once then records error outcome without raising.
    failing_gw = _StubGateway(
        {
            "compare_versions": [
                ToolResult(
                    tool_name="compare_versions",
                    ok=False,
                    error=MCPErrorPayload(code="not_found", message="compare missing"),
                )
            ]
        }
    )
    comp_task = CollectionTask(
        source="compare",
        tool_name="compare_versions",
        arguments={"package": "httpx", "from_version": "0.27.0", "to_version": "0.28.0"},
    )
    fail_out = await make_collect_node(failing_gw)(
        CollectTaskInput(
            task=comp_task,
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            repo_override=None,
        )
    )
    assert len(failing_gw.calls) == 2
    assert fail_out["evidence"] == []
    assert fail_out["source_outcomes"][0].ok is False
    assert fail_out["source_outcomes"][0].error_code == "not_found"


@pytest.mark.asyncio
async def test_gather_and_stub_finalize_compute_coverage_and_unknown_report() -> None:
    state = initial_agent_state("httpx", "0.27.0", "0.28.0")
    state["resolved"] = ResolvedMeta(
        repo_full_name="encode/httpx",
        from_tag="0.27.0",
        to_tag="0.28.0",
        tags_mapped=True,
    )
    state["evidence"] = [
        EvidenceRecord(
            evidence_id="ev_rel_1",
            source_group="releases",
            source_type="release",
            url="https://github.com/encode/httpx/releases/tag/0.28.0",
            snippet="Release 0.28.0",
        )
    ]
    state["source_outcomes"] = [
        SourceOutcome(source="releases", tool_name="list_releases", ok=True, item_count=1),
        SourceOutcome(source="changelog", tool_name="get_changelog_section", ok=True, item_count=0),
        SourceOutcome(
            source="compare",
            tool_name="compare_versions",
            ok=False,
            error_code="not_found",
            error_message="compare missing",
        ),
    ]

    gather_out = await make_gather_node()(state)
    coverage = gather_out["coverage"]
    assert coverage.is_low_coverage is True
    assert "changelog" in coverage.sources_missing
    assert "compare" in coverage.sources_missing

    state["coverage"] = coverage
    fin_out = await make_stub_finalize_node()(state)
    report = fin_out["report"]
    assert report.verdict == "unknown"
    assert report.coverage.is_low_coverage is True
    assert fin_out["stop_reason"] == "collected_evidence_only"
    assert "failed_collection:compare (not_found)" in report.not_found
