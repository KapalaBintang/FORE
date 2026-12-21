import pytest

from app.agent.state import AgentBudgets, EvidenceRecord, initial_agent_state
from app.agent.synthesize import SynthesisDraft, make_synthesize_node
from app.llm.base import LLMResponse, LLMUsage
from app.report.schema import Coverage, Finding
from tests.test_agent_classify import ScriptedLLM


def _synth_resp(draft: SynthesisDraft) -> LLMResponse:
    return LLMResponse(
        text=draft.model_dump_json(),
        parsed=draft,
        usage=LLMUsage(prompt_tokens=80, completion_tokens=40),
        model="fake/model:free",
        latency=0.01,
        requests_made=1,
    )


@pytest.mark.asyncio
async def test_synthesize_uses_findings_only_and_enforces_low_coverage_rule() -> None:
    raw_secret_marker = "RAW_EVIDENCE_BODY_MUST_NOT_APPEAR_IN_SYNTHESIZE_PROMPT"
    state = initial_agent_state("httpx", "0.27.0", "0.28.0")
    state["evidence"] = [
        EvidenceRecord(
            evidence_id="ev_1",
            source_group="releases",
            source_type="release",
            url="https://github.com/encode/httpx/releases/tag/0.28.0",
            snippet="Release",
            excerpt=raw_secret_marker,
        )
    ]
    state["findings"] = [
        Finding(
            id="F-001",
            category="api_removed",
            severity="high",
            description="Removed proxies parameter.",
            affected_symbols=["Client.proxies"],
            evidence=["https://github.com/encode/httpx/releases/tag/0.28.0"],
            evidence_ids=["ev_1"],
        )
    ]
    state["coverage"] = Coverage(
        sources_found=["mapped_tags", "releases"],
        sources_missing=["changelog", "compare", "prs", "issues"],
        is_low_coverage=True,
        low_coverage_reason="missing core sources: changelog, compare",
    )

    # Even though the model returns verdict='low', enforce_coverage_rule forces 'unknown'.
    llm = ScriptedLLM(
        [
            _synth_resp(
                SynthesisDraft(
                    verdict="low",
                    summary="Looks safe.",
                    recommended_steps=["Upgrade directly."],
                    not_found=[],
                )
            )
        ]
    )

    out = await make_synthesize_node(llm)(state)
    assert out["requests_used"] == 1
    assert raw_secret_marker not in llm.calls[0][1].content
    assert "F-001" in llm.calls[0][1].content
    assert out["report"].verdict == "unknown"
    assert "Coverage is low" in out["report"].summary


@pytest.mark.asyncio
async def test_synthesize_falls_back_deterministically_when_budget_exhausted() -> None:
    state = initial_agent_state(
        "httpx",
        "0.27.0",
        "0.28.0",
        budgets=AgentBudgets(max_llm_requests=4),
    )
    state["requests_used"] = 4
    state["coverage"] = Coverage(
        sources_found=["mapped_tags", "releases", "changelog", "compare"],
        sources_missing=["prs", "issues"],
        is_low_coverage=False,
    )
    state["findings"] = [
        Finding(
            id="F-001",
            category="api_removed",
            severity="high",
            description="Removed proxies parameter.",
            evidence_ids=["ev_1"],
        )
    ]

    llm = ScriptedLLM([])
    out = await make_synthesize_node(llm)(state)
    assert len(llm.calls) == 0
    assert out["report"].verdict == "high"
    assert "budget was exhausted" in out["report"].summary
