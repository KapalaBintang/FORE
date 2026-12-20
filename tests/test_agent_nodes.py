from typing import Any

import pytest

from app.agent.gateway import ToolResult
from app.agent.nodes import (
    dispatch_collect,
    make_plan_node,
    make_resolve_node,
    route_after_resolve,
)
from app.agent.state import initial_agent_state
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
