import logging
from collections.abc import Sequence
from typing import Any

import pytest
from pydantic import BaseModel

from app.agent.classify import (
    ClassifiedFinding,
    ClassifiedRegression,
    GroupClassificationOutput,
    make_assess_regressions_node,
    make_classify_node,
)
from app.agent.dedup import deduplicate_findings
from app.agent.evidence_store import EvidenceStore, StoredEvidence
from app.agent.state import AgentBudgets, initial_agent_state
from app.llm.base import ChatMessage, LLMResponse, LLMUsage
from app.report.schema import Coverage, Finding


class ScriptedLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[list[ChatMessage]] = []

    def chat(
        self,
        messages: Sequence[ChatMessage | dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]] | None = None,
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        del tools, response_schema, temperature
        normalized = [
            m if isinstance(m, ChatMessage) else ChatMessage.model_validate(m) for m in messages
        ]
        self.calls.append(normalized)
        return self._responses.pop(0)


def _llm_resp(
    payload: GroupClassificationOutput,
    *,
    tokens: int = 120,
    requests_made: int = 1,
) -> LLMResponse:
    return LLMResponse(
        text=payload.model_dump_json(),
        parsed=payload,
        usage=LLMUsage(prompt_tokens=tokens, completion_tokens=30),
        model="fake/model:free",
        latency=0.01,
        requests_made=requests_made,
    )


@pytest.mark.asyncio
async def test_classify_batches_large_group_drops_unknown_ids_and_counts_repair_retries(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = EvidenceStore()
    # Add 3 large changelog items so under a tight budget they split into batches and overflow cap=1
    for i in range(1, 4):
        store.put(
            StoredEvidence(
                evidence_id=f"ev_cl_{i}",
                source_group="changelog",
                source_type="changelog",
                url=f"https://github.com/org/pkg/blob/2.0/CHANGELOG.md#s{i}",
                title=f"Section {i}",
                snippet=f"Section {i}",
                full_text=f"Breaking change {i} details. " * 90,
            )
        )
    # Add one post-release issue and one pre-release issue
    store.put(
        StoredEvidence(
            evidence_id="ev_iss_post",
            source_group="issues",
            source_type="issue",
            url="https://github.com/org/pkg/issues/10",
            title="Issue #10",
            snippet="Crash after 2.0",
            full_text="TypeError after upgrading to 2.0.",
            metadata={"state": "open", "after_release": True},
        )
    )
    store.put(
        StoredEvidence(
            evidence_id="ev_iss_pre",
            source_group="issues",
            source_type="issue",
            url="https://github.com/org/pkg/issues/2",
            title="Issue #2",
            snippet="Old issue",
            full_text="Old pre-release issue.",
            metadata={"state": "closed", "after_release": False},
        )
    )

    llm = ScriptedLLM(
        [
            # Batch 1 of notes (simulate a repair retry -> requests_made=2!)
            _llm_resp(
                GroupClassificationOutput(
                    findings=[
                        ClassifiedFinding(
                            category="api_removed",
                            severity="high",
                            affected_symbols=["Client.proxies"],
                            evidence_ids=["ev_cl_1", "ev_hallucinated"],
                            confidence="high",
                            description="Removed proxies parameter.",
                        ),
                        ClassifiedFinding(
                            category="other",
                            severity="low",
                            affected_symbols=["phantom"],
                            evidence_ids=["ev_completely_unknown"],
                            confidence="low",
                            description="Hallucinated finding.",
                        ),
                    ]
                ),
                requests_made=2,
            ),
            # Issues group
            _llm_resp(
                GroupClassificationOutput(
                    findings=[],
                    regressions=[
                        ClassifiedRegression(
                            evidence_id="ev_iss_post",
                            summary="TypeError on upgrade to 2.0",
                            status="open",
                        ),
                        ClassifiedRegression(
                            evidence_id="ev_iss_pre",
                            summary="Should be rejected because pre-release",
                            status="closed",
                        ),
                        ClassifiedRegression(
                            evidence_id="ev_does_not_exist",
                            summary="Should be rejected because unknown id",
                            status="open",
                        ),
                    ],
                ),
                requests_made=1,
            ),
        ]
    )

    state = initial_agent_state(
        "pkg",
        "1.0.0",
        "2.0.0",
        budgets=AgentBudgets(
            max_llm_requests=8,
            max_batches_per_group=1,
            context_token_budget=1100,
        ),
    )
    state["coverage"] = Coverage(sources_found=["mapped_tags", "changelog", "issues"])

    with caplog.at_level(logging.WARNING):
        out = await make_classify_node(llm, store)(state)

    # 2 requests for notes (including repair retry) + 1 for issues = 3
    assert out["requests_used"] == 3
    assert out["tokens_used"] == 300
    # Unknown finding dropped, hallucinated id stripped from valid finding
    assert len(out["findings"]) == 1
    assert out["findings"][0].evidence_ids == ["ev_cl_1"]
    assert any(
        "ev_completely_unknown" in rec.message or "no valid evidence_id" in rec.message
        for rec in caplog.records
    )
    # Overflow from notes batch cap recorded in coverage
    assert out["coverage"].truncated is True
    assert any("exceeded 1 batch(es)" in note for note in out["coverage"].truncation_notes)

    # Only post-release valid issue regression survives
    state["regressions"] = out["regressions"]
    reg_out = await make_assess_regressions_node(store)(state)
    assert len(reg_out["regressions"]) == 1
    assert reg_out["regressions"][0].evidence_id == "ev_iss_post"


def test_deduplicate_findings_merges_overlapping_symbols_and_keeps_higher_severity() -> None:
    f1 = Finding(
        id="NOT-001",
        category="api_removed",
        severity="medium",
        description="Removed proxies kwarg from Client.",
        affected_symbols=["`Client.proxies`"],
        evidence=["https://github.com/org/pkg/releases/tag/2.0"],
        evidence_ids=["ev_rel_1"],
        confidence="medium",
    )
    f2 = Finding(
        id="PRS-002",
        category="api_removed",
        severity="high",
        description="Removed proxies parameter on Client and AsyncClient.",
        affected_symbols=["client.proxies()", "AsyncClient.proxies"],
        evidence=["https://github.com/org/pkg/pull/3301"],
        evidence_ids=["ev_pr_3301"],
        confidence="high",
    )
    f3 = Finding(
        id="NOT-003",
        category="python_support_dropped",
        severity="high",
        description="Dropped Python 3.8 support.",
        affected_symbols=["python>=3.9"],
        evidence=["https://pypi.org/project/pkg/2.0"],
        evidence_ids=["ev_pypi_2"],
        confidence="high",
    )

    deduped = deduplicate_findings([f1, f2, f3])
    assert len(deduped) == 2
    assert [f.id for f in deduped] == ["F-001", "F-002"]

    api_removed = next(f for f in deduped if f.category == "api_removed")
    assert api_removed.severity == "high"
    assert api_removed.confidence == "high"
    assert api_removed.evidence_ids == ["ev_rel_1", "ev_pr_3301"]
    assert len(api_removed.evidence) == 2
    assert len(api_removed.affected_symbols) == 2
