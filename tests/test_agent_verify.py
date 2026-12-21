import pytest

from app.agent.evidence_store import EvidenceStore, StoredEvidence
from app.agent.state import AgentBudgets, initial_agent_state
from app.agent.verify import (
    CitationCheckDecision,
    CitationVerifyBatchOutput,
    make_verify_node,
    route_after_verify,
)
from app.llm.base import LLMResponse, LLMUsage
from app.report.schema import Coverage, Finding, UpgradeReport
from tests.test_agent_classify import ScriptedLLM


def _verify_resp(output: CitationVerifyBatchOutput) -> LLMResponse:
    return LLMResponse(
        text=output.model_dump_json(),
        parsed=output,
        usage=LLMUsage(prompt_tokens=90, completion_tokens=30),
        model="fake/model:free",
        latency=0.01,
        requests_made=1,
    )


@pytest.mark.asyncio
async def test_verify_flags_missing_and_unsupported_citations_and_removes_from_verdict() -> None:
    store = EvidenceStore()
    store.put(
        StoredEvidence(
            evidence_id="ev_good",
            source_group="changelog",
            source_type="changelog",
            url="https://github.com/org/pkg/blob/2.0/CHANGELOG.md",
            snippet="Removed foo()",
            full_text="Breaking: removed foo() in 2.0.",
        )
    )
    store.put(
        StoredEvidence(
            evidence_id="ev_unrelated",
            source_group="releases",
            source_type="release",
            url="https://github.com/org/pkg/releases/tag/2.0",
            snippet="Docs typo fix",
            full_text="Fixed a typo in README.",
        )
    )

    f_good = Finding(
        id="F-001",
        category="api_removed",
        severity="medium",
        description="Removed foo().",
        evidence=["https://github.com/org/pkg/blob/2.0/CHANGELOG.md"],
        evidence_ids=["ev_good"],
    )
    f_bad_claim = Finding(
        id="F-002",
        category="api_removed",
        severity="high",
        description="Removed bar() completely.",
        evidence=["https://github.com/org/pkg/releases/tag/2.0"],
        evidence_ids=["ev_unrelated"],
    )
    f_missing_id = Finding(
        id="F-003",
        category="config_changed",
        severity="high",
        description="Changed config format.",
        evidence=[],
        evidence_ids=["ev_nonexistent"],
    )

    coverage = Coverage(
        sources_found=["mapped_tags", "releases", "changelog", "compare"],
        sources_missing=[],
        is_low_coverage=False,
    )
    state = initial_agent_state(
        "pkg",
        "1.0",
        "2.0",
        budgets=AgentBudgets(max_llm_requests=8),
    )
    state["findings"] = [f_good, f_bad_claim, f_missing_id]
    state["coverage"] = coverage
    state["report"] = UpgradeReport(
        package="pkg",
        from_version="1.0",
        to_version="2.0",
        mode="agent",
        verdict="high",
        summary="High risk upgrade.",
        findings=state["findings"],
        coverage=coverage,
    )

    llm = ScriptedLLM(
        [
            _verify_resp(
                CitationVerifyBatchOutput(
                    results=[
                        CitationCheckDecision(
                            finding_id="F-001",
                            supported=True,
                            reason="Changelog explicitly states foo() removed.",
                        ),
                        CitationCheckDecision(
                            finding_id="F-002",
                            supported=False,
                            reason="Release notes only mention a README typo fix.",
                        ),
                    ]
                )
            )
        ]
    )

    out = await make_verify_node(llm, store)(state)
    # Exactly ONE batched LLM call for all valid-ID findings.
    assert len(llm.calls) == 1
    assert out["requests_used"] == 1
    assert set(out["unsupported_finding_ids"]) == {"F-002", "F-003"}
    # Both high-severity findings were unsupported, so verdict drops from 'high' -> 'medium'!
    assert out["report"].verdict == "medium"
    assert any("unsupported_finding:F-002" in item for item in out["report"].not_found)
    assert any("unsupported_finding:F-003" in item for item in out["report"].not_found)
    # Budget remains, so revision_count bumped to 1 and route_after_verify requests 1 revision.
    state["unsupported_finding_ids"] = out["unsupported_finding_ids"]
    state["revision_count"] = out["revision_count"]
    state["requests_used"] = out["requests_used"]
    assert route_after_verify(state) == "synthesize"
