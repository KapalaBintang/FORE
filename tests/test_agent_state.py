from app.agent.context import estimate_tokens_conservative
from app.agent.state import (
    AgentBudgets,
    EvidenceRecord,
    initial_agent_state,
    merge_evidence,
)


def test_merge_evidence_appends_and_deduplicates_by_evidence_id() -> None:
    ev1 = EvidenceRecord(
        evidence_id="ev_001",
        source_group="releases",
        source_type="release",
        url="https://github.com/encode/httpx/releases/tag/0.28.0",
        snippet="Release 0.28.0",
        excerpt="",
    )
    ev1_richer = EvidenceRecord(
        evidence_id="ev_001",
        source_group="releases",
        source_type="release",
        url="https://github.com/encode/httpx/releases/tag/0.28.0",
        snippet="Release 0.28.0",
        excerpt="Removed proxies argument.",
    )
    ev2 = EvidenceRecord(
        evidence_id="ev_002",
        source_group="prs",
        source_type="pr",
        url="https://github.com/encode/httpx/pull/3301",
        snippet="Drop proxies",
        excerpt="Removes proxies kwarg.",
    )

    merged = merge_evidence([ev1], [ev1_richer, ev2, ev2])
    assert [r.evidence_id for r in merged] == ["ev_001", "ev_002"]
    assert merged[0].excerpt == "Removed proxies argument."
    assert all(r.untrusted is True for r in merged)


def test_bounded_evidence_record_clips_large_text_and_initial_state_defaults() -> None:
    huge = "breaking_change_detail " * 600
    rec = EvidenceRecord.bounded(
        evidence_id="ev_big",
        source_group="changelog",
        source_type="changelog",
        url="https://github.com/org/pkg/blob/2.0.0/CHANGELOG.md",
        snippet="Big changelog",
        raw_text=huge,
        max_excerpt_tokens=150,
    )
    assert estimate_tokens_conservative(rec.excerpt) <= 155
    assert "[...truncated]" in rec.excerpt

    state = initial_agent_state("httpx", "0.27.0", "0.28.0")
    assert state["budgets"] == AgentBudgets(max_llm_requests=8)
    assert state["evidence"] == []
    assert state["steps_used"] == 0
    assert state["requests_used"] == 0
    assert state["stop_reason"] is None
