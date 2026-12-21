from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from app.agent.classify import ClassifiedFinding, GroupClassificationOutput
from app.agent.evidence_store import EvidenceStore
from app.agent.graph import plan_agent_dry_run, run_agent_graph
from app.agent.state import AgentBudgets
from app.agent.synthesize import SynthesisDraft
from app.agent.trace import AgentRunTrace, format_stream_line
from app.agent.verify import CitationCheckDecision, CitationVerifyBatchOutput
from app.db.chunk_store import InMemoryChunkStore
from app.ingestion.snapshot import export_snapshot
from app.llm.base import ChatMessage, LLMResponse, LLMUsage
from app.report.schema import Finding, LLMReportDraft
from app.retrieval.chunker import FixedSizeChunker
from app.retrieval.embedder import HashEmbedder
from app.retrieval.indexer import IndexService
from app.retrieval.vector import VectorRetriever
from evals.report_metrics import (
    BatchedCitationCheckResult,
    BatchedFindingMatchResult,
    CitationVerdict,
    GoldMatchDecision,
    ReportedFindingDecision,
)
from evals.runner import run_report_comparison
from evals.schema import EvalCase, GoldFinding, filter_cases_by_split
from tests.test_agent_graph import FakeToolGateway, _happy_responses
from tests.test_agent_session_b import _SchemaAwareFakeLLM
from tests.test_mcp_tools import make_fixture_case, populate_memory_store


@pytest.mark.asyncio
async def test_streaming_format_and_trace_record_per_node_requests_and_skipped_nodes() -> None:
    responses = _happy_responses()
    # Plant raw upstream text to ensure streaming lines NEVER leak upstream text.
    responses["list_releases"][0].data["items"][0]["body"] = "UPSTREAM_RAW_SECRET_PAYLOAD_XYZ"
    gw = FakeToolGateway(responses)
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
                        description="Removed proxies argument.",
                    )
                ]
            ),
            GroupClassificationOutput(),
            GroupClassificationOutput(),
            GroupClassificationOutput(),
        ],
        synthesize_responses=[
            SynthesisDraft(
                verdict="high",
                summary="High risk: proxies removed.",
                recommended_steps=["Replace proxies= with proxy=."],
            )
        ],
        verify_responses=[
            CitationVerifyBatchOutput(
                results=[
                    CitationCheckDecision(
                        finding_id="F-001",
                        supported=True,
                        reason="Confirmed in release notes.",
                    )
                ]
            )
        ],
    )

    streamed_lines: list[str] = []
    final = await run_agent_graph(
        gw,
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        llm=llm,
        evidence_store=store,
        # Disable followup so followup and revision are explicitly marked skipped in the trace!
        budgets=AgentBudgets(max_llm_requests=8, max_replan_loops=0),
        on_node_event=lambda ev: streamed_lines.append(format_stream_line(ev)),
    )

    assert len(streamed_lines) >= 10
    for line in streamed_lines:
        assert line.startswith("[agent] ")
        assert "status=" in line
        assert "llm_reqs=" in line
        assert "elapsed=" in line
        assert "UPSTREAM_RAW_SECRET_PAYLOAD_XYZ" not in line

    trace = final["trace"]
    assert isinstance(trace, AgentRunTrace)
    assert trace.stop_reason == "completed"
    assert trace.total_requests == 6  # 4 classify + 1 synthesize + 1 verify
    assert trace.requests_by_node == {"classify": 4, "synthesize": 1, "verify": 1}
    assert "followup" in trace.skipped_optional_nodes
    assert "revision" in trace.skipped_optional_nodes
    assert "verify" not in trace.skipped_optional_nodes

    skipped_map = {n.node: n for n in trace.nodes if n.status == "skipped"}
    assert skipped_map["followup"].reason == "replan_disabled"
    assert skipped_map["revision"].reason == "all_citations_supported"

    # Trace is persisted inside the UpgradeReport JSON payload.
    assert final["report"] is not None
    assert final["report"].run_trace is not None
    assert final["report"].run_trace["stop_reason"] == "completed"


def test_agent_dry_run_plan_and_split_filtering() -> None:
    plan = plan_agent_dry_run(
        "httpx",
        "0.27.0",
        "0.28.0",
        data_source="snapshot",
        budgets=AgentBudgets(max_llm_requests=6, context_token_budget=4000),
    )
    assert plan.planned_sources == ["releases", "changelog", "compare", "prs", "issues"]
    assert plan.max_llm_requests == 6
    assert plan.context_budget == 4000
    assert "classify" in plan.estimated_requests_by_node

    dev_case = EvalCase(
        id="DEV-01",
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        category="major",
        expected_verdict="high",
        split="dev",
    )
    test_case = EvalCase(
        id="TEST-01",
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        category="minor_control",
        expected_verdict="low",
        split="test",
    )
    assert [c.id for c in filter_cases_by_split([dev_case, test_case], "dev")] == ["DEV-01"]
    assert [c.id for c in filter_cases_by_split([dev_case, test_case], "test")] == ["TEST-01"]
    assert [c.id for c in filter_cases_by_split([dev_case, test_case], "all")] == [
        "DEV-01",
        "TEST-01",
    ]


class _ComparisonFakeLLM:
    """Fake LLM handling baseline drafts, agent schemas, and judge schemas deterministically."""

    def __init__(self, evidence_id: str) -> None:
        self._ev_id = evidence_id

    def chat(
        self,
        messages: Sequence[ChatMessage | dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]] | None = None,
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        del messages, tools, temperature
        parsed: BaseModel
        if response_schema is LLMReportDraft:
            parsed = LLMReportDraft(
                verdict="high",
                summary="Proxies argument removed.",
                findings=[
                    Finding(
                        id="F-001",
                        category="api_removed",
                        severity="high",
                        description="Removed proxies parameter.",
                        affected_symbols=["Client.proxies"],
                        evidence=["https://github.com/encode/httpx/releases/tag/0.28.0"],
                        evidence_ids=[self._ev_id],
                    )
                ],
                recommended_steps=["Replace proxies= with proxy=."],
            )
        elif response_schema is GroupClassificationOutput:
            parsed = GroupClassificationOutput(
                findings=[
                    ClassifiedFinding(
                        category="api_removed",
                        severity="high",
                        affected_symbols=["Client.proxies"],
                        evidence_ids=[self._ev_id],
                        confidence="high",
                        description="Removed proxies parameter.",
                    )
                ]
            )
        elif response_schema is SynthesisDraft:
            parsed = SynthesisDraft(
                verdict="high",
                summary="Proxies argument removed.",
                recommended_steps=["Replace proxies= with proxy=."],
            )
        elif response_schema is CitationVerifyBatchOutput:
            parsed = CitationVerifyBatchOutput(
                results=[
                    CitationCheckDecision(
                        finding_id="F-001",
                        supported=True,
                        reason="Confirmed in release notes.",
                    )
                ]
            )
        elif response_schema is BatchedFindingMatchResult:
            parsed = BatchedFindingMatchResult(
                gold_matches=[
                    GoldMatchDecision(
                        gold_index=0,
                        matched=True,
                        matched_finding_id="F-001",
                        justification="Matches removed proxies.",
                    )
                ],
                reported_matches=[
                    ReportedFindingDecision(
                        finding_id="F-001",
                        matched=True,
                        matched_gold_index=0,
                        justification="Matches gold 0.",
                    )
                ],
            )
        elif response_schema is BatchedCitationCheckResult:
            parsed = BatchedCitationCheckResult(
                results=[
                    CitationVerdict(
                        finding_id="F-001",
                        supported=True,
                        justification="Cited release notes confirm proxies removal.",
                    )
                ]
            )
        else:
            raise AssertionError(f"Unexpected schema {response_schema}")

        return LLMResponse(
            text=parsed.model_dump_json(),
            parsed=parsed,
            usage=LLMUsage(prompt_tokens=80, completion_tokens=30),
            model="fake/model:free",
            latency=0.01,
            requests_made=1,
        )


def test_eval_comparison_runs_baselines_and_agent_on_frozen_snapshot_with_split(
    tmp_path: Path,
) -> None:
    case_data = make_fixture_case()
    mem_store = populate_memory_store(case_data)
    snap_dir = tmp_path / "snapshots"
    snap_path = export_snapshot(mem_store, "httpx", "0.27.0", "0.28.0", snap_dir)

    chunk_store = InMemoryChunkStore()
    embedder = HashEmbedder(dimension=16)
    IndexService(
        chunker=FixedSizeChunker(chunk_size=120, chunk_overlap=20),
        embedder=embedder,
        chunk_store=chunk_store,
    ).index_cases([case_data], rebuild=True)
    retriever = VectorRetriever(embedder=embedder, store=chunk_store)

    from app.mcp_server.models import make_evidence_id

    rel_ev_id = make_evidence_id(
        "release",
        "https://github.com/encode/httpx/releases/tag/0.28.0",
        "0.27.0..0.28.0",
    )

    cases = [
        EvalCase(
            id="DEV-HIDDEN-01",
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            category="hidden",
            gold_findings=[
                GoldFinding(
                    description="Removed proxies argument",
                    category="api_removed",
                    gold_source_urls=["https://github.com/encode/httpx/releases/tag/0.28.0"],
                )
            ],
            expected_verdict="high",
            split="dev",
            snapshot_path=str(snap_path),
        ),
        EvalCase(
            id="TEST-SKIP-02",
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            category="minor_control",
            expected_verdict="low",
            split="test",
            snapshot_path=str(snap_path),
        ),
    ]

    report_md = tmp_path / "reports" / "comparison_dev.md"
    outputs, written_md = run_report_comparison(
        cases,
        dataset_label="synthetic_cases.jsonl",
        case_loader=lambda _c: case_data,
        llm=_ComparisonFakeLLM(rel_ev_id),
        retriever=retriever,
        chunk_store=chunk_store,
        snapshot_dir=snap_dir,
        split="dev",
        model_name="fake/model:free",
        results_dir=tmp_path / "results",
        report_out=report_md,
    )

    assert written_md == report_md
    assert [o.mode for o in outputs] == ["baseline-a", "baseline-b", "agent", "agent+signals"]
    # Split filter kept only the 1 dev case.
    assert all(o.summary.total_cases == 1 for o in outputs)
    agent_out = outputs[2]
    assert agent_out.summary.mean_finding_recall == 1.0
    assert agent_out.summary.hidden_finding_recall == 1.0
    assert agent_out.summary.mean_llm_requests is not None
    assert agent_out.summary.latency_p50_ms is not None

    md_text = report_md.read_text(encoding="utf-8")
    assert "# Baseline vs Agent Evaluation Comparison" in md_text
    assert "`baseline-a`" in md_text
    assert "`baseline-b`" in md_text
    assert "`agent`" in md_text
    assert "`agent+signals`" in md_text
    assert "`dev` (1 case(s))" in md_text
    assert "`fake/model:free`" in md_text
