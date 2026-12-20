from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel

from app.agent.baseline_b import plan_baseline_b, run_baseline_b
from app.db.chunk_store import InMemoryChunkStore
from app.ingestion.models import (
    ChangelogSection,
    CompareResult,
    IngestedCase,
    Issue,
    PullRequest,
    Release,
    SyncState,
)
from app.llm.base import ChatMessage, LLMResponse, LLMUsage
from app.report.schema import Finding, LLMReportDraft
from app.retrieval.chunker import FixedSizeChunker
from app.retrieval.embedder import HashEmbedder
from app.retrieval.indexer import IndexService
from app.retrieval.vector import VectorRetriever


class _FakeLLM:
    def __init__(self, draft: LLMReportDraft) -> None:
        self.draft = draft
        self.calls: list[list[ChatMessage | dict[str, Any]]] = []

    def chat(
        self,
        messages: Sequence[ChatMessage | dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]] | None = None,
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        _ = (tools, response_schema, temperature)
        self.calls.append(list(messages))
        return LLMResponse(
            text=self.draft.model_dump_json(),
            usage=LLMUsage(prompt_tokens=150, completion_tokens=50),
            model="fake/model:free",
            latency=0.05,
            cache_hit=False,
            parsed=self.draft,
        )


def _build_case_and_retriever(*, sparse: bool = False) -> tuple[IngestedCase, VectorRetriever]:
    now = datetime(2026, 2, 1, tzinfo=UTC)
    window = "1.0.0..2.0.0"
    case = IngestedCase(
        sync_state=SyncState(
            package="demo",
            from_version="1.0.0",
            to_version="2.0.0",
            version_window=window,
            from_tag="v1.0.0",
            to_tag="v2.0.0",
            status="complete",
            synced_at=now,
        ),
        releases=(
            []
            if sparse
            else [
                Release(
                    package="demo",
                    version_window=window,
                    tag_name="v2.0.0",
                    body="Release notes summary.",
                    url="https://github.com/org/demo/releases/tag/v2.0.0",
                    published_at=now,
                )
            ]
        ),
        changelog_sections=(
            []
            if sparse
            else [
                ChangelogSection(
                    package="demo",
                    version_window=window,
                    source_path="CHANGELOG.md",
                    heading="2.0.0",
                    version="2.0.0",
                    body="Dropped deprecated sync_call() API.",
                    url="https://github.com/org/demo/blob/v2.0.0/CHANGELOG.md",
                )
            ]
        ),
        compare_result=CompareResult(
            package="demo",
            version_window=window,
            base_tag="v1.0.0",
            head_tag="v2.0.0",
            url="https://github.com/org/demo/compare/v1.0.0...v2.0.0",
        ),
        pull_requests=[
            PullRequest(
                package="demo",
                version_window=window,
                number=77,
                title="Change default timeout to 5s",
                body="Hidden breaking behavior change in PR.",
                url="https://github.com/org/demo/pull/77",
                merged_at=now,
            )
        ],
        issues=[
            Issue(
                package="demo",
                version_window=window,
                number=88,
                title="TimeoutError after upgrading to 2.0.0",
                body="Post-release regression due to timeout change.",
                url="https://github.com/org/demo/issues/88",
                state="open",
                created_at=now,
            )
        ],
    )

    chunk_store = InMemoryChunkStore()
    embedder = HashEmbedder(model_name="test/hash-16", dimension=16)
    IndexService(
        chunker=FixedSizeChunker(chunk_size=300, chunk_overlap=50),
        embedder=embedder,
        chunk_store=chunk_store,
    ).index_cases([case])
    retriever = VectorRetriever(embedder=embedder, store=chunk_store)
    return case, retriever


def test_baseline_b_retrieves_all_sources_and_makes_single_llm_call() -> None:
    case, retriever = _build_case_and_retriever()
    draft = LLMReportDraft(
        verdict="high",
        summary="Removed sync_call and changed default timeout.",
        findings=[
            Finding(
                id="F1",
                category="behavior_changed",
                severity="medium",
                description="Default timeout changed to 5s.",
                evidence=["https://github.com/org/demo/pull/77"],
                confidence="high",
            )
        ],
    )
    fake_llm = _FakeLLM(draft)

    report = run_baseline_b(case, retriever, fake_llm, top_k=10, context_token_budget=6000)

    assert len(fake_llm.calls) == 1
    user_msg = fake_llm.calls[0][1]
    assert isinstance(user_msg, ChatMessage)
    assert "https://github.com/org/demo/pull/77" in user_msg.content
    assert "https://github.com/org/demo/blob/v2.0.0/CHANGELOG.md" in user_msg.content
    assert report.mode == "baseline-b"
    assert report.verdict == "high"


def test_baseline_b_dry_run_and_low_coverage_rule() -> None:
    sparse_case, retriever = _build_case_and_retriever(sparse=True)
    plan = plan_baseline_b(sparse_case, retriever, top_k=5, context_token_budget=4000)
    assert plan.estimated_llm_requests == 1
    assert plan.prompt_tokens_estimate > 0

    fake_llm = _FakeLLM(LLMReportDraft(verdict="low", summary="Looks safe."))
    report = run_baseline_b(sparse_case, retriever, fake_llm)
    assert report.verdict == "unknown"
    assert report.coverage.is_low_coverage is True
