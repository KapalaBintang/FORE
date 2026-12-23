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


@pytest.mark.asyncio
async def test_skipped_verify_sets_report_fields_and_does_not_claim_supported_findings() -> None:
    from app.agent.graph import make_finalize_node
    from app.agent.synthesize import build_deterministic_report
    from app.agent.trace import NodeTraceEntry

    coverage = Coverage(
        sources_found=["mapped_tags", "releases", "changelog", "compare"],
        sources_missing=[],
        is_low_coverage=False,
    )
    findings = [
        Finding(
            id="F-001",
            category="signature_changed",
            severity="high",
            description="Removed parameter `proxies` from `httpx.Client.__init__`.",
            affected_symbols=["httpx.Client.__init__"],
            evidence=["https://github.com/encode/httpx/blob/0.27.0/httpx/_client.py"],
            evidence_ids=["ev_1"],
            deterministic=True,
        ),
        Finding(
            id="F-002",
            category="behavior_changed",
            severity="medium",
            description="JSON bodies now use compact representation.",
            affected_symbols=["httpx.Request"],
            evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
            evidence_ids=["ev_2"],
            deterministic=False,
        ),
    ]

    # Case A: verify skipped due to budget_tokens_exhausted (deterministic synthesis path).
    state = initial_agent_state(
        "httpx",
        "0.27.0",
        "0.28.0",
        budgets=AgentBudgets(max_tokens=24_000, max_llm_requests=8),
    )
    state["findings"] = findings
    state["coverage"] = coverage
    state["requests_used"] = 5
    state["tokens_used"] = 25_680
    state["node_traces"] = [
        NodeTraceEntry(node="classify", status="ran", llm_requests=4, tokens=20_079),
        NodeTraceEntry(node="followup", status="ran", llm_requests=1, tokens=5_601),
        NodeTraceEntry(node="synthesize", status="ran", llm_requests=0, tokens=0),
    ]
    state["report"] = build_deterministic_report(
        state,
        caveat=(
            "Synthesized deterministically with partial budget because the LLM budget was "
            "exhausted before synthesis (budget_tokens_exhausted)."
        ),
    )

    out_skipped = await make_finalize_node()(state)
    rep_skipped = out_skipped["report"]
    assert rep_skipped is not None
    assert rep_skipped.verification == "skipped"
    assert rep_skipped.verification_reason == "budget_tokens_exhausted"
    assert "supported finding(s)" not in rep_skipped.summary.lower()
    assert "unverified" in rep_skipped.summary.lower()
    assert "2" in rep_skipped.summary
    assert "budget_tokens_exhausted" in rep_skipped.summary

    # Case B: verify ran cleanly -> report.verification == "ran" and reason is None.
    state_ran = initial_agent_state(
        "httpx",
        "0.27.0",
        "0.28.0",
        budgets=AgentBudgets(max_tokens=24_000, max_llm_requests=8),
    )
    state_ran["findings"] = findings
    state_ran["coverage"] = coverage
    state_ran["requests_used"] = 6
    state_ran["tokens_used"] = 12_000
    state_ran["node_traces"] = [
        NodeTraceEntry(node="classify", status="ran", llm_requests=4, tokens=8_000),
        NodeTraceEntry(node="synthesize", status="ran", llm_requests=1, tokens=2_000),
        NodeTraceEntry(node="verify", status="ran", llm_requests=1, tokens=2_000),
    ]
    state_ran["report"] = UpgradeReport(
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        mode="agent",
        verdict="high",
        summary="Verified upgrade summary.",
        findings=findings,
        coverage=coverage,
    )
    out_ran = await make_finalize_node()(state_ran)
    rep_ran = out_ran["report"]
    assert rep_ran is not None
    assert rep_ran.verification == "ran"
    assert rep_ran.verification_reason is None


@pytest.mark.asyncio
async def test_verify_receives_full_cited_changelog_text_intact_across_many_findings() -> None:
    store = EvidenceStore()
    changelog_full = (
        "## 0.28.0 (28th November, 2024)\n\n"
        "The 0.28 release includes a limited set of deprecations and removals.\n\n"
        "**Deprecations**:\n\n"
        "We are working towards a simplified SSL configuration API.\n"
        "For users of the standard verify=True or verify=False cases, nothing changes.\n"
        "Use ssl.create_default_context() for custom SSL configuration.\n"
        + ("Additional context about SSL migration guidance and examples.\n" * 12)
        + "\n**Removed**:\n"
        "- The deprecated `proxies` argument has been removed.\n"
        "- The deprecated `app` argument has been removed.\n\n"
        "**Changed**:\n"
        "- JSON request bodies now use a compact representation.\n"
    )
    release_full = "Release 0.28.0 notes mirror the changelog.\n" + ("Release detail.\n" * 20)
    store.put(
        StoredEvidence(
            evidence_id="ev_cl_028",
            source_group="changelog",
            source_type="changelog",
            url="https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md",
            snippet="The 0.28 release includes a limited set of deprecations.",
            full_text=changelog_full,
        )
    )
    store.put(
        StoredEvidence(
            evidence_id="ev_rel_028",
            source_group="releases",
            source_type="release",
            url="https://github.com/encode/httpx/releases/tag/0.28.0",
            snippet="Release 0.28.0",
            full_text=release_full,
        )
    )

    # 20 findings all citing the same 2 evidence items (previously triggered 80-token clipping!).
    findings = [
        Finding(
            id=f"F-{i:03d}",
            category="behavior_changed",
            severity="medium",
            description=f"Finding {i}: JSON request bodies now use a compact representation.",
            evidence=[
                "https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md",
                "https://github.com/encode/httpx/releases/tag/0.28.0",
            ],
            evidence_ids=["ev_cl_028", "ev_rel_028"],
        )
        for i in range(1, 21)
    ]

    state = initial_agent_state(
        "httpx",
        "0.27.0",
        "0.28.0",
        budgets=AgentBudgets(max_llm_requests=8, context_token_budget=5500),
    )
    state["findings"] = findings
    state["coverage"] = Coverage(sources_found=["mapped_tags", "changelog", "releases"])
    state["report"] = UpgradeReport(
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        mode="agent",
        verdict="medium",
        summary="Summary",
        findings=findings,
        coverage=state["coverage"],
    )

    llm = ScriptedLLM(
        [
            _verify_resp(
                CitationVerifyBatchOutput(
                    results=[
                        CitationCheckDecision(finding_id=f.id, supported=True, reason="ok")
                        for f in findings
                    ]
                )
            )
        ]
    )

    await make_verify_node(llm, store)(state)
    assert len(llm.calls) == 1
    user_prompt = llm.calls[0][-1].content
    # Entire cited changelog must reach the verifier intact (not clipped to 80 tokens).
    assert "The deprecated `proxies` argument has been removed." in user_prompt
    assert "JSON request bodies now use a compact representation." in user_prompt
    assert changelog_full.strip() in user_prompt


@pytest.mark.asyncio
async def test_unsupported_findings_marked_inline_with_reason_and_ordered_after_supported() -> None:
    import json

    from app.agent.graph import make_finalize_node
    from app.agent.trace import NodeTraceEntry
    from app.report.render import render_report_markdown

    coverage = Coverage(
        sources_found=["mapped_tags", "releases", "changelog", "compare"],
        sources_missing=[],
        is_low_coverage=False,
    )
    f_unsupported_high = Finding(
        id="F-001",
        category="signature_changed",
        severity="high",
        description="verify no longer accepts string paths.",
        affected_symbols=["httpx.Client"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
        evidence_ids=["ev_cl"],
        unsupported=True,
        verification_note="Changelog says string paths are deprecated, not removed.",
    )
    f_supported_med = Finding(
        id="F-002",
        category="behavior_changed",
        severity="medium",
        description="JSON request bodies now use a compact representation.",
        affected_symbols=["httpx.Request"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
        evidence_ids=["ev_cl"],
        unsupported=False,
    )

    state = initial_agent_state("httpx", "0.27.0", "0.28.0")
    state["findings"] = [f_unsupported_high, f_supported_med]
    state["unsupported_finding_ids"] = ["F-001"]
    state["coverage"] = coverage
    state["node_traces"] = [
        NodeTraceEntry(node="classify", status="ran", llm_requests=1, tokens=500),
        NodeTraceEntry(node="synthesize", status="ran", llm_requests=1, tokens=200),
        NodeTraceEntry(node="verify", status="ran", llm_requests=1, tokens=200),
    ]
    state["report"] = UpgradeReport(
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        mode="agent",
        verdict="medium",
        summary="Verified summary.",
        findings=[f_unsupported_high, f_supported_med],
        coverage=coverage,
    )

    out = await make_finalize_node()(state)
    report = out["report"]
    assert report is not None

    # Unsupported findings are kept (never deleted), ordered AFTER supported findings.
    assert [f.id for f in report.findings] == ["F-002", "F-001"]
    assert report.findings[0].verification == "supported"
    assert report.findings[1].verification == "unsupported"

    payload = json.loads(report.model_dump_json())
    assert payload["findings"][0]["verification"] == "supported"
    assert payload["findings"][1]["verification"] == "unsupported"

    md = render_report_markdown(report)
    findings_block = md.split("## Findings", 1)[1].split("## Regressions", 1)[0]
    assert findings_block.index("F-002") < findings_block.index("F-001")
    assert 'verification="unsupported"' in findings_block
    assert "Changelog says string paths are deprecated, not removed." in findings_block


@pytest.mark.asyncio
async def test_summary_states_stop_reason_and_names_skipped_steps_only_when_skipped() -> None:
    from app.agent.graph import make_finalize_node
    from app.agent.trace import NodeTraceEntry

    coverage = Coverage(
        sources_found=["mapped_tags", "releases", "changelog", "compare"],
        sources_missing=[],
        is_low_coverage=False,
    )
    finding = Finding(
        id="F-001",
        category="signature_changed",
        severity="high",
        description="Removed parameter `proxies` from `httpx.Client.__init__`.",
        affected_symbols=["httpx.Client.__init__"],
        evidence=["https://github.com/encode/httpx/blob/0.27.0/httpx/_client.py"],
        evidence_ids=["ev_1"],
        deterministic=True,
    )

    # Case A: budget_requests_exhausted (8/8) AFTER all optional nodes ran -> NO skipped steps!
    state_all_ran = initial_agent_state(
        "httpx",
        "0.27.0",
        "0.28.0",
        budgets=AgentBudgets(max_llm_requests=8),
    )
    state_all_ran["findings"] = [finding]
    state_all_ran["coverage"] = coverage
    state_all_ran["requests_used"] = 8
    state_all_ran["node_traces"] = [
        NodeTraceEntry(node="classify", status="ran", llm_requests=4, tokens=4000),
        NodeTraceEntry(node="followup", status="ran", llm_requests=1, tokens=1000),
        NodeTraceEntry(node="synthesize", status="ran", llm_requests=1, tokens=500),
        NodeTraceEntry(node="verify", status="ran", llm_requests=1, tokens=500),
        NodeTraceEntry(node="revision", status="ran", llm_requests=1, tokens=500),
    ]
    state_all_ran["report"] = UpgradeReport(
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        mode="agent",
        verdict="high",
        summary="High risk upgrade.",
        findings=[finding],
        coverage=coverage,
    )

    out_all = await make_finalize_node()(state_all_ran)
    rep_all = out_all["report"]
    assert rep_all is not None
    assert out_all["stop_reason"] == "budget_requests_exhausted"
    assert out_all["trace"].skipped_optional_nodes == []
    assert "budget_requests_exhausted" in rep_all.summary
    assert "optional steps were skipped" not in rep_all.summary.lower()

    # Case B: budget_requests_exhausted with verify & revision skipped -> names skipped nodes!
    state_skipped = initial_agent_state(
        "httpx",
        "0.27.0",
        "0.28.0",
        budgets=AgentBudgets(max_llm_requests=6),
    )
    state_skipped["findings"] = [finding]
    state_skipped["coverage"] = coverage
    state_skipped["requests_used"] = 6
    state_skipped["node_traces"] = [
        NodeTraceEntry(node="classify", status="ran", llm_requests=4, tokens=4000),
        NodeTraceEntry(node="followup", status="ran", llm_requests=1, tokens=1000),
        NodeTraceEntry(node="synthesize", status="ran", llm_requests=1, tokens=500),
    ]
    state_skipped["report"] = UpgradeReport(
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        mode="agent",
        verdict="high",
        summary="High risk upgrade.",
        findings=[finding],
        coverage=coverage,
    )

    out_skip = await make_finalize_node()(state_skipped)
    rep_skip = out_skip["report"]
    assert rep_skip is not None
    assert out_skip["trace"].skipped_optional_nodes == ["verify", "revision"]
    assert "budget_requests_exhausted" in rep_skip.summary
    assert "optional steps were skipped" in rep_skip.summary.lower()
    assert "verify" in rep_skip.summary and "revision" in rep_skip.summary
