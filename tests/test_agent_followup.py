from typing import Any

import pytest

from app.agent.classify import (
    ClassifiedFinding,
    ClassifiedRegression,
    GroupClassificationOutput,
)
from app.agent.evidence_store import EvidenceStore, StoredEvidence
from app.agent.followup import (
    build_followup_queries,
    make_assess_node,
    make_followup_node,
    route_after_assess,
)
from app.agent.gateway import ToolResult
from app.agent.state import AgentBudgets, initial_agent_state
from app.mcp_server.errors import MCPErrorPayload
from app.report.schema import Finding
from tests.test_agent_classify import ScriptedLLM, _llm_resp


class _FollowupGateway:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, tool_name: str, arguments: dict[str, Any]) -> ToolResult:
        self.calls.append((tool_name, dict(arguments)))
        if tool_name == "search_issues":
            return ToolResult(
                tool_name=tool_name,
                ok=True,
                data={
                    "items": [
                        {
                            "evidence_id": "ev_existing_1",
                            "source_type": "issue",
                            "url": "https://github.com/org/pkg/issues/1",
                            "snippet": "Already in store",
                            "number": 1,
                            "title": "Existing issue",
                            "body": "Old body",
                            "state": "open",
                            "untrusted": True,
                        },
                        {
                            "evidence_id": "ev_new_issue_99",
                            "source_type": "issue",
                            "url": "https://github.com/org/pkg/issues/99",
                            "snippet": "Hidden regression on Client.proxies",
                            "number": 99,
                            "title": "TypeError on proxies after upgrade",
                            "body": "Breaking regression discovered post-release.",
                            "state": "open",
                            "untrusted": True,
                        },
                    ]
                },
            )
        if tool_name == "search_prs":
            return ToolResult(tool_name=tool_name, ok=True, data={"items": []})
        return ToolResult(
            tool_name=tool_name,
            ok=False,
            error=MCPErrorPayload(code="not_found", message="index not built"),
        )


def test_build_followup_queries_prioritizes_high_medium_and_enforces_caps() -> None:
    findings = [
        Finding(
            id="F-001",
            category="deprecation",
            severity="low",
            description="Low finding ignored",
            affected_symbols=["ignored_low_sym"],
        ),
        Finding(
            id="F-002",
            category="api_removed",
            severity="high",
            description="High 1",
            affected_symbols=["Client.proxies", "AsyncClient.proxies"],
        ),
        Finding(
            id="F-003",
            category="signature_changed",
            severity="medium",
            description="Med 1",
            affected_symbols=["Timeout", "Limits", "Transport"],
        ),
    ]
    queries = build_followup_queries(findings, max_symbols=4, max_queries=2)
    assert len(queries) == 2
    assert queries[0] == "Client.proxies"
    assert "AsyncClient.proxies" in queries[1]
    assert "Timeout" in queries[1]
    assert "ignored_low_sym" not in " ".join(queries)
    assert "Transport" not in " ".join(queries)


@pytest.mark.asyncio
async def test_assess_and_followup_classify_only_new_evidence_in_one_call() -> None:
    store = EvidenceStore()
    store.put(
        StoredEvidence(
            evidence_id="ev_existing_1",
            source_group="issues",
            source_type="issue",
            url="https://github.com/org/pkg/issues/1",
            snippet="Already known",
            full_text="Already known issue.",
            metadata={"after_release": True},
        )
    )

    state = initial_agent_state(
        "httpx",
        "0.27.0",
        "0.28.0",
        budgets=AgentBudgets(
            max_llm_requests=8,
            max_replan_loops=1,
            max_followup_symbols=2,
            max_followup_queries=1,
        ),
    )
    state["findings"] = [
        Finding(
            id="F-001",
            category="api_removed",
            severity="high",
            description="Removed proxies parameter.",
            affected_symbols=["Client.proxies"],
            evidence=["https://github.com/org/pkg/releases/tag/0.28.0"],
            evidence_ids=["ev_existing_1"],
        )
    ]

    assess_out = await make_assess_node()(state)
    state["followup_queries"] = assess_out["followup_queries"]
    assert state["followup_queries"] == ["Client.proxies"]
    assert route_after_assess(state) == "followup"

    gw = _FollowupGateway()
    llm = ScriptedLLM(
        [
            _llm_resp(
                GroupClassificationOutput(
                    findings=[
                        ClassifiedFinding(
                            category="behavior_changed",
                            severity="medium",
                            affected_symbols=["Client.proxies"],
                            evidence_ids=["ev_new_issue_99"],
                            confidence="high",
                            description="Post-release crash when passing proxies.",
                        )
                    ],
                    regressions=[
                        ClassifiedRegression(
                            evidence_id="ev_new_issue_99",
                            summary="TypeError on proxies after upgrade",
                            status="open",
                        )
                    ],
                )
            )
        ]
    )

    fup_out = await make_followup_node(gw, llm, store)(state)
    assert fup_out["replan_count"] == 1
    assert fup_out["requests_used"] == 1
    assert len(llm.calls) == 1
    # Only NEW evidence (ev_new_issue_99) was sent to the follow-up LLM call, not ev_existing_1.
    prompt_text = llm.calls[0][1].content
    assert "ev_new_issue_99" in prompt_text
    assert "ev_existing_1" not in prompt_text
    assert len(fup_out["findings"]) == 2
    assert len(fup_out["regressions"]) == 1
    assert fup_out["regressions"][0].evidence_id == "ev_new_issue_99"

    # Second assess skips follow-up because max_replan_loops=1 reached.
    state["replan_count"] = fup_out["replan_count"]
    state["followup_queries"] = []
    assess_2 = await make_assess_node()(state)
    state["followup_queries"] = assess_2["followup_queries"]
    assert route_after_assess(state) == "synthesize"
