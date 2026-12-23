from collections.abc import Sequence
from typing import Any

import pytest
from langchain_core.callbacks.base import BaseCallbackHandler
from pydantic import BaseModel

from app.agent.classify import GroupClassificationOutput
from app.agent.evidence_store import EvidenceStore
from app.agent.gateway import ToolResult
from app.agent.graph import run_agent_graph
from app.agent.state import AgentBudgets
from app.agent.synthesize import SynthesisDraft
from app.config import Settings
from app.llm.base import ChatMessage, LLMResponse, LLMUsage
from app.mcp_server.data_source import EvidenceDataSource
from app.mcp_server.errors import MCPErrorPayload
from app.obs.tracing import (
    InMemoryTraceBackend,
    NullReportTracer,
    ReportTracer,
    create_tracer_from_settings,
    use_tracer,
)
from app.retrieval.models import Chunk, RetrievedChunk
from app.retrieval.reranker import Reranker, RerankingRetriever, RerankResult


class _FakeGateway:
    def __init__(self, *, fail_once_tools: set[str] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._fail_once = set(fail_once_tools or ())

    async def call(self, tool_name: str, arguments: dict[str, Any]) -> ToolResult:
        self.calls.append((tool_name, dict(arguments)))
        if tool_name in self._fail_once:
            self._fail_once.remove(tool_name)
            return ToolResult(
                tool_name=tool_name,
                ok=False,
                error=MCPErrorPayload(
                    code="upstream_error",
                    message="Transient error",
                    retryable=True,
                ),
            )
        if tool_name == "resolve_package":
            return ToolResult(
                tool_name=tool_name,
                ok=True,
                data={
                    "repo_full_name": "encode/httpx",
                    "repo_url": "https://github.com/encode/httpx",
                    "from_tag": "0.27.0",
                    "from_tag_confidence": "high",
                    "to_tag": "0.28.0",
                    "to_tag_confidence": "high",
                    "source_mode": "snapshot",
                    "evidence": [
                        {
                            "evidence_id": "pypi-1",
                            "source_type": "pypi_metadata",
                            "url": "https://pypi.org/project/httpx/0.28.0/",
                            "snippet": "httpx 0.28.0",
                            "untrusted": True,
                        }
                    ],
                },
            )
        if tool_name == "list_releases":
            return ToolResult(
                tool_name=tool_name,
                ok=True,
                data={
                    "items": [
                        {
                            "evidence_id": "rel-1",
                            "source_type": "release",
                            "url": "https://github.com/encode/httpx/releases/tag/0.28.0",
                            "tag_name": "0.28.0",
                            "snippet": "Removed proxies.",
                            "body": "Removed proxies.",
                            "untrusted": True,
                        }
                    ],
                    "total_items": 1,
                },
            )
        if tool_name == "get_changelog_section":
            return ToolResult(
                tool_name=tool_name,
                ok=True,
                data={
                    "items": [
                        {
                            "evidence_id": "chg-1",
                            "source_type": "changelog",
                            "url": "https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md",
                            "heading": "0.28.0",
                            "snippet": "Removed proxies.",
                            "body": "Removed proxies.",
                            "untrusted": True,
                        }
                    ],
                    "total_items": 1,
                },
            )
        if tool_name == "compare_versions":
            return ToolResult(
                tool_name=tool_name,
                ok=True,
                data={
                    "files": [
                        {
                            "evidence_id": "cmp-1",
                            "source_type": "compare_file",
                            "url": "https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py",
                            "filename": "httpx/_client.py",
                            "status": "modified",
                            "snippet": "httpx/_client.py modified",
                            "untrusted": True,
                        }
                    ],
                    "total_items": 1,
                },
            )
        if tool_name == "get_upgrade_signals":
            return ToolResult(
                tool_name=tool_name,
                ok=True,
                data={
                    "items": [
                        {
                            "evidence_id": "sig-1",
                            "url": "https://github.com/encode/httpx/compare/0.27.0...0.28.0",
                            "finding_id": "SIG-API-001",
                            "category": "signature_changed",
                            "severity": "high",
                            "confidence": "high",
                            "affected_symbols": ["httpx.Client.__init__"],
                            "change_kind": "param_removed",
                            "parameter_name": "proxies",
                            "description": (
                                "Removed parameter `proxies` from `httpx.Client.__init__`."
                            ),
                            "snippet": "Removed parameter proxies.",
                        }
                    ],
                    "total_items": 1,
                    "public_symbols_count": 0,
                },
            )
        return ToolResult(tool_name=tool_name, ok=True, data={"items": [], "total_items": 0})


class _StubLLM:
    def chat(
        self,
        messages: Sequence[ChatMessage | dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]] | None = None,
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        if response_schema is GroupClassificationOutput:
            parsed: BaseModel = GroupClassificationOutput()
        elif response_schema is SynthesisDraft:
            parsed = SynthesisDraft(
                verdict="high",
                summary="High risk: Client proxies parameter removed.",
                recommended_steps=["Replace proxies with proxy."],
            )
        else:
            parsed = response_schema() if response_schema is not None else BaseModel()
        return LLMResponse(
            text=parsed.model_dump_json(),
            model="fake/model:free",
            usage=LLMUsage(prompt_tokens=100, completion_tokens=40),
            latency=0.05,
            requests_made=1,
            parsed=parsed,
        )


class _RecordingLangChainCallback(BaseCallbackHandler):
    def __init__(self) -> None:
        self.chain_starts: list[str] = []

    def on_chain_start(
        self,
        serialized: dict[str, Any] | None,
        inputs: dict[str, Any],
        **kwargs: Any,
    ) -> None:
        name = str(kwargs.get("name") or (serialized or {}).get("name") or "chain")
        self.chain_starts.append(name)


def test_tracer_disabled_by_default_and_when_missing_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "LANGFUSE_ENABLED",
        "LANGFUSE_HOST",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
    ):
        monkeypatch.delenv(key, raising=False)

    disabled = create_tracer_from_settings(Settings(_env_file=None))
    assert isinstance(disabled, NullReportTracer)
    assert disabled.enabled is False
    assert disabled.get_langchain_callbacks() == []

    # Even if LANGFUSE_ENABLED=true, missing keys stay safely disabled without raising.
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_HOST", "http://localhost:3000")
    missing_keys = create_tracer_from_settings(Settings(_env_file=None))
    assert isinstance(missing_keys, NullReportTracer)
    assert missing_keys.enabled is False

    # Keys set but LANGFUSE_ENABLED=false -> disabled.
    monkeypatch.setenv("LANGFUSE_ENABLED", "false")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    explicit_off = create_tracer_from_settings(Settings(_env_file=None))
    assert isinstance(explicit_off, NullReportTracer)
    assert explicit_off.enabled is False


@pytest.mark.asyncio
async def test_agent_graph_works_with_tracing_disabled_and_tracks_local_tool_stats() -> None:
    gateway = _FakeGateway(fail_once_tools={"list_releases"})
    final = await run_agent_graph(
        gateway,
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        llm=_StubLLM(),  # type: ignore[arg-type]
        signals_enabled=True,
        evidence_store=EvidenceStore(),
        budgets=AgentBudgets(max_llm_requests=8, max_replan_loops=0),
        tracer=NullReportTracer(),
    )
    report = final["report"]
    assert report is not None
    assert report.run_trace is not None
    assert report.run_trace["langfuse_trace_id"] is None
    assert report.run_trace["tool_calls_total"] >= 7
    assert report.run_trace["tool_errors_total"] == 1
    assert report.run_trace["steps_used"] >= 1


@pytest.mark.asyncio
async def test_agent_graph_emits_one_trace_and_step_spans_plus_callbacks() -> None:
    callback = _RecordingLangChainCallback()
    backend = InMemoryTraceBackend(callback_factory=lambda _tid, _sid: callback)
    tracer = ReportTracer(backend=backend)
    gateway = _FakeGateway(fail_once_tools={"search_prs"})

    final = await run_agent_graph(
        gateway,
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        llm=_StubLLM(),  # type: ignore[arg-type]
        signals_enabled=True,
        evidence_store=EvidenceStore(),
        budgets=AgentBudgets(max_llm_requests=8, max_replan_loops=0),
        tracer=tracer,
        thread_id="trace-test-thread",
    )

    report = final["report"]
    assert report is not None
    assert report.run_trace is not None
    assert backend.flushed == 1

    # Exactly one root trace per report; all child spans share that trace_id.
    root_records = [r for r in backend.records if r.as_type == "agent"]
    assert len(root_records) == 1
    trace_id = root_records[0].trace_id
    assert report.run_trace["langfuse_trace_id"] == trace_id
    assert all(r.trace_id == trace_id for r in backend.records)
    assert root_records[0].output["verdict"] == "high"
    assert root_records[0].output["tool_errors_total"] == 1

    # Required spans exist: planning, tool calls, signals.
    names = [r.name for r in backend.records]
    assert "planning" in names
    assert "signals" in names
    assert "tool:resolve_package" in names
    assert "tool:list_releases" in names
    assert "tool:get_changelog_section" in names
    assert "tool:compare_versions" in names
    assert "tool:search_prs" in names
    assert "tool:search_issues" in names
    assert "tool:get_upgrade_signals" in names

    # Failed tool attempt recorded with level=ERROR and error_code.
    pr_spans = [r for r in backend.records if r.name == "tool:search_prs"]
    assert len(pr_spans) == 2
    assert pr_spans[0].level == "ERROR"
    assert pr_spans[0].output["ok"] is False
    assert pr_spans[1].output["ok"] is True

    # Signals span carries deterministic finding counts (and details when capture_content=True).
    sig_span = next(r for r in backend.records if r.name == "signals")
    assert sig_span.output["signals_seen"] == 1
    assert sig_span.output["finding_count"] == 1

    # LangChain/LangGraph CallbackHandler received graph execution events.
    assert len(callback.chain_starts) > 0


def test_retrieval_and_reranking_spans_capture_chunks_scores_and_order() -> None:
    c1 = Chunk(
        chunk_id="chunk-a",
        package="httpx",
        version_window="0.27.0..0.28.0",
        source_type="changelog",
        source_id="src-a",
        url="https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md",
        normalized_url="https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md",
        title="0.28.0",
        content="Minor docs note.",
        chunk_index=0,
        token_count=3,
        chunker_version="fixed-300",
    )
    c2 = Chunk(
        chunk_id="chunk-b",
        package="httpx",
        version_window="0.27.0..0.28.0",
        source_type="pr",
        source_id="src-b",
        url="https://github.com/encode/httpx/pull/3379",
        normalized_url="https://github.com/encode/httpx/pull/3379",
        title="Remove proxies",
        content="Removed proxies argument from Client.",
        chunk_index=0,
        token_count=5,
        chunker_version="fixed-300",
    )

    class _BaseRetriever:
        def retrieve(
            self,
            query: str,
            *,
            top_k: int = 5,
            package: str | None = None,
            version_window: str | None = None,
            source_types: Sequence[str] | None = None,
        ) -> list[RetrievedChunk]:
            return [
                RetrievedChunk(chunk=c1, score=0.90),
                RetrievedChunk(chunk=c2, score=0.70),
            ][:top_k]

    class _ReverseReranker(Reranker):
        @property
        def model_name(self) -> str:
            return "fake-reranker"

        @property
        def max_length(self) -> int:
            return 512

        def rerank(
            self,
            query: str,
            candidates: Sequence[RetrievedChunk],
            *,
            top_k: int,
        ) -> RerankResult:
            flipped = [
                RetrievedChunk(chunk=c2, score=0.98),
                RetrievedChunk(chunk=c1, score=0.12),
            ][:top_k]
            return RerankResult(chunks=flipped, latency_ms=4.5, truncated_pairs=0)

    reranking_retriever = RerankingRetriever(
        base_retriever=_BaseRetriever(),
        reranker=_ReverseReranker(),
        candidate_top_n=10,
    )
    ds = EvidenceDataSource(
        mode="snapshot",
        retrieval_mode="hybrid",
        index_name="test-idx",
        retriever_override=reranking_retriever,
    )

    backend = InMemoryTraceBackend()
    tracer = ReportTracer(backend=backend)
    with tracer.report_trace(
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
    ):
        hits = ds.search_code_context(
            "Client proxies",
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            top_k=2,
        )

    assert [h.chunk.chunk_id for h in hits] == ["chunk-b", "chunk-a"]

    rerank_span = next(r for r in backend.records if r.name == "reranking")
    assert [x["chunk_id"] for x in rerank_span.input["before_order"]] == ["chunk-a", "chunk-b"]
    assert [x["chunk_id"] for x in rerank_span.output["after_order"]] == ["chunk-b", "chunk-a"]
    assert rerank_span.input["before_order"][0]["score"] == 0.9
    assert rerank_span.output["after_order"][0]["score"] == 0.98

    ret_span = next(r for r in backend.records if r.name == "retrieval")
    assert ret_span.input["mode"] == "hybrid"
    assert ret_span.input["index_name"] == "test-idx"
    assert [x["chunk_id"] for x in ret_span.output["chunks"]] == ["chunk-b", "chunk-a"]

    # Outside report_trace, use_tracer restores previous context cleanly.
    with use_tracer(NullReportTracer()) as null_t:
        assert null_t.enabled is False
