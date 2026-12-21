from collections.abc import Sequence
from typing import Any

import pytest
from pydantic import BaseModel

from app.agent.classify import (
    ClassifiedFinding,
    ClassifiedRegression,
    GroupClassificationOutput,
)
from app.agent.evidence_store import EvidenceStore
from app.agent.gateway import ToolResult
from app.agent.graph import run_agent_graph
from app.agent.state import AgentBudgets
from app.agent.synthesize import SynthesisDraft
from app.agent.verify import CitationCheckDecision, CitationVerifyBatchOutput
from app.llm.base import ChatMessage, LLMResponse, LLMUsage
from app.mcp_server.errors import MCPErrorPayload
from tests.test_agent_graph import FakeToolGateway, _happy_responses


class _SchemaAwareFakeLLM:
    """Fake LLMClient dispatching scripted responses by requested Pydantic schema."""

    def __init__(
        self,
        *,
        classify_responses: list[GroupClassificationOutput],
        synthesize_responses: list[SynthesisDraft],
        verify_responses: list[CitationVerifyBatchOutput],
    ) -> None:
        self._classify = list(classify_responses)
        self._synth = list(synthesize_responses)
        self._verify = list(verify_responses)
        self.call_schemas: list[str] = []

    def chat(
        self,
        messages: Sequence[ChatMessage | dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]] | None = None,
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        del messages, tools, temperature
        name = response_schema.__name__ if response_schema is not None else "None"
        self.call_schemas.append(name)

        parsed: BaseModel
        if response_schema is GroupClassificationOutput:
            parsed = self._classify.pop(0) if self._classify else GroupClassificationOutput()
        elif response_schema is SynthesisDraft:
            parsed = (
                self._synth.pop(0)
                if self._synth
                else SynthesisDraft(verdict="low", summary="Default summary.")
            )
        elif response_schema is CitationVerifyBatchOutput:
            parsed = self._verify.pop(0) if self._verify else CitationVerifyBatchOutput()
        else:
            raise AssertionError(f"Unexpected response_schema: {response_schema}")

        return LLMResponse(
            text=parsed.model_dump_json(),
            parsed=parsed,
            usage=LLMUsage(prompt_tokens=100, completion_tokens=40),
            model="fake/model:free",
            latency=0.01,
            requests_made=1,
        )


@pytest.mark.asyncio
async def test_full_graph_end_to_end_classify_dedup_followup_synthesize_and_verify() -> None:
    responses = _happy_responses()
    # Second search_issues call (during targeted follow-up) returns a newly discovered regression.
    responses["search_issues"].append(
        ToolResult(
            tool_name="search_issues",
            ok=True,
            data={
                "items": [
                    {
                        "evidence_id": "ev_issue_followup_99",
                        "source_type": "issue",
                        "url": "https://github.com/encode/httpx/issues/3499",
                        "snippet": "Follow-up proxies regression",
                        "number": 3499,
                        "title": "Proxies keyword crashes middleware after 0.28.0",
                        "body": "Follow-up issue discovered by symbol search.",
                        "state": "open",
                        "comments": 7,
                        "untrusted": True,
                    }
                ],
                "truncated": False,
            },
        )
    )
    gw = FakeToolGateway(responses)
    store = EvidenceStore()

    llm = _SchemaAwareFakeLLM(
        classify_responses=[
            # 1. notes group
            GroupClassificationOutput(
                findings=[
                    ClassifiedFinding(
                        category="api_removed",
                        severity="medium",
                        affected_symbols=["Client.proxies"],
                        evidence_ids=["ev_shared_dup"],
                        confidence="high",
                        description="Removed deprecated proxies argument.",
                    )
                ]
            ),
            # 2. compare group
            GroupClassificationOutput(findings=[]),
            # 3. prs group (overlaps Client.proxies -> should merge & promote to high!)
            GroupClassificationOutput(
                findings=[
                    ClassifiedFinding(
                        category="api_removed",
                        severity="high",
                        affected_symbols=["Client.proxies", "AsyncClient.proxies"],
                        evidence_ids=["ev_pr_3301"],
                        confidence="high",
                        description="Dropped proxies kwarg on Client and AsyncClient.",
                    )
                ]
            ),
            # 4. issues group
            GroupClassificationOutput(
                findings=[],
                regressions=[
                    ClassifiedRegression(
                        evidence_id="ev_issue_3401",
                        summary="TypeError on proxies kwarg after 0.28.0",
                        status="closed",
                    )
                ],
            ),
            # 5. followup group (classifies ONLY ev_issue_followup_99)
            GroupClassificationOutput(
                findings=[],
                regressions=[
                    ClassifiedRegression(
                        evidence_id="ev_issue_followup_99",
                        summary="Middleware crash on proxies after 0.28.0",
                        status="open",
                    )
                ],
            ),
        ],
        synthesize_responses=[
            SynthesisDraft(
                verdict="high",
                summary="High risk: proxies parameter removed on Client and AsyncClient.",
                recommended_steps=["Replace proxies= with proxy= before upgrading."],
                not_found=[],
            )
        ],
        verify_responses=[
            CitationVerifyBatchOutput(
                results=[
                    CitationCheckDecision(
                        finding_id="F-001",
                        supported=True,
                        reason="Both release notes and PR #3301 confirm proxies removal.",
                    )
                ]
            )
        ],
    )

    final = await run_agent_graph(
        gw,
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        llm=llm,
        evidence_store=store,
        budgets=AgentBudgets(max_llm_requests=8, max_replan_loops=1),
    )

    assert final["stop_reason"] == "completed"
    # 4 classify groups + 1 followup classify + 1 synthesize + 1 verify = 7 <= 8
    assert final["requests_used"] == 7
    assert final["replan_count"] == 1
    assert final["revision_count"] == 0
    assert final["report"] is not None
    assert final["report"].verdict == "high"
    # Findings from notes + prs were deduplicated into a single high-severity finding.
    assert len(final["report"].findings) == 1
    assert final["report"].findings[0].severity == "high"
    assert final["report"].findings[0].evidence_ids == ["ev_shared_dup", "ev_pr_3301"]
    # Both initial issue regression and follow-up issue regression captured.
    assert len(final["report"].regressions) == 2


@pytest.mark.asyncio
async def test_full_graph_verification_failure_triggers_single_revision_round() -> None:
    gw = FakeToolGateway(_happy_responses())
    store = EvidenceStore()

    llm = _SchemaAwareFakeLLM(
        classify_responses=[
            GroupClassificationOutput(
                findings=[
                    ClassifiedFinding(
                        category="api_removed",
                        severity="medium",
                        affected_symbols=["Client.proxies"],
                        evidence_ids=["ev_shared_dup"],
                        confidence="high",
                        description="Removed proxies parameter.",
                    ),
                    ClassifiedFinding(
                        category="config_changed",
                        severity="high",
                        affected_symbols=["ENV_BOGUS"],
                        evidence_ids=["ev_changelog_28"],
                        confidence="medium",
                        description="Unsupported claim about ENV_BOGUS.",
                    ),
                ]
            ),
            GroupClassificationOutput(),
            GroupClassificationOutput(),
            GroupClassificationOutput(),
        ],
        synthesize_responses=[
            # Pass 1 synthesis
            SynthesisDraft(
                verdict="high",
                summary="Initial high-risk summary.",
                recommended_steps=["Check ENV_BOGUS and proxies."],
            ),
            # Revision synthesis after verify flags F-001 (ENV_BOGUS) as unsupported
            SynthesisDraft(
                verdict="medium",
                summary="Revised summary based only on verified proxies removal.",
                recommended_steps=["Migrate proxies= to proxy=."],
            ),
        ],
        verify_responses=[
            CitationVerifyBatchOutput(
                results=[
                    CitationCheckDecision(
                        finding_id="F-001",
                        supported=False,
                        reason="Changelog does not mention ENV_BOGUS.",
                    ),
                    CitationCheckDecision(
                        finding_id="F-002",
                        supported=True,
                        reason="Supported by release notes.",
                    ),
                ]
            )
        ],
    )

    final = await run_agent_graph(
        gw,
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        llm=llm,
        evidence_store=store,
        # Disable follow-up so budget covers 4 classify + 1 synth + 1 verify + 1 revision = 7.
        budgets=AgentBudgets(max_llm_requests=8, max_replan_loops=0),
    )

    assert final["stop_reason"] == "completed_with_unsupported_findings"
    assert final["revision_count"] == 1
    assert llm.call_schemas.count("SynthesisDraft") == 2
    assert llm.call_schemas.count("CitationVerifyBatchOutput") == 1
    assert final["requests_used"] == 7
    assert final["report"] is not None
    assert final["report"].verdict == "medium"
    assert any("unsupported_finding:F-001" in item for item in final["report"].not_found)


@pytest.mark.asyncio
async def test_full_graph_enforces_tight_request_budget_skipping_optional_nodes() -> None:
    gw = FakeToolGateway(_happy_responses())
    store = EvidenceStore()

    llm = _SchemaAwareFakeLLM(
        classify_responses=[
            GroupClassificationOutput(
                findings=[
                    ClassifiedFinding(
                        category="api_removed",
                        severity="high",
                        affected_symbols=["Client.proxies"],
                        evidence_ids=["ev_shared_dup"],
                        confidence="high",
                        description="Removed proxies.",
                    )
                ]
            ),
            GroupClassificationOutput(),
        ],
        synthesize_responses=[
            SynthesisDraft(
                verdict="high",
                summary="High risk from notes/compare.",
                recommended_steps=["Update proxies usage."],
            )
        ],
        verify_responses=[],
    )

    # Budget of 3 requests: 2 classify groups + 1 synthesize = 3; followup & verify skipped!
    final = await run_agent_graph(
        gw,
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        llm=llm,
        evidence_store=store,
        budgets=AgentBudgets(max_llm_requests=3, max_replan_loops=1),
    )

    assert final["requests_used"] == 3
    assert final["replan_count"] == 0
    assert "CitationVerifyBatchOutput" not in llm.call_schemas
    assert final["stop_reason"] == "budget_requests_exhausted"
    assert final["report"] is not None
    assert "budget_requests_exhausted" in final["report"].summary


@pytest.mark.asyncio
async def test_full_graph_wall_time_budget_and_low_coverage_override() -> None:
    responses = _happy_responses()
    # Drop changelog & compare so coverage is low.
    responses["get_changelog_section"] = [
        ToolResult(
            tool_name="get_changelog_section",
            ok=False,
            error=MCPErrorPayload(code="not_found", message="missing"),
        )
    ]
    responses["compare_versions"] = [
        ToolResult(
            tool_name="compare_versions",
            ok=False,
            error=MCPErrorPayload(code="not_found", message="missing"),
        )
    ]
    gw = FakeToolGateway(responses)
    store = EvidenceStore()
    llm = _SchemaAwareFakeLLM(classify_responses=[], synthesize_responses=[], verify_responses=[])

    # Clock starts at 10.0, then jumps to 50.0 (past max_wall_seconds=5.0).
    ticks = iter([10.0, 50.0, 50.0, 50.0, 50.0, 50.0])

    final = await run_agent_graph(
        gw,
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        llm=llm,
        evidence_store=store,
        budgets=AgentBudgets(max_wall_seconds=5.0, max_llm_requests=8),
        clock_fn=lambda: next(ticks, 50.0),
    )

    assert final["stop_reason"] == "budget_time_exhausted"
    assert final["requests_used"] == 0
    assert final["report"] is not None
    assert final["report"].verdict == "unknown"
    assert final["coverage"] is not None
    assert final["coverage"].is_low_coverage is True
