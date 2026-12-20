from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel

from app.agent.baseline_a import plan_baseline_a, run_baseline_a
from app.ingestion.models import ChangelogSection, CompareResult, IngestedCase, Release, SyncState
from app.llm.base import ChatMessage, LLMResponse, LLMUsage
from app.report.schema import Finding, LLMReportDraft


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
            usage=LLMUsage(prompt_tokens=100, completion_tokens=40),
            model="fake/model:free",
            latency=0.05,
            cache_hit=False,
            parsed=self.draft,
        )


def _sample_case(*, long_release: bool = False, sparse: bool = False) -> IngestedCase:
    now = datetime(2026, 2, 1, tzinfo=UTC)
    return IngestedCase(
        sync_state=SyncState(
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            version_window="0.27.0..0.28.0",
            from_tag="0.27.0",
            to_tag="0.28.0",
            status="complete",
            synced_at=now,
        ),
        releases=(
            []
            if sparse
            else [
                Release(
                    package="httpx",
                    version_window="0.27.0..0.28.0",
                    tag_name="0.28.0",
                    body=("release_word " * 800) if long_release else "Dropped proxies argument.",
                    url="https://github.com/encode/httpx/releases/tag/0.28.0",
                )
            ]
        ),
        changelog_sections=(
            []
            if sparse
            else [
                ChangelogSection(
                    package="httpx",
                    version_window="0.27.0..0.28.0",
                    source_path="CHANGELOG.md",
                    heading="0.28.0",
                    version="0.28.0",
                    body="Removed deprecated proxies argument from Client.",
                    url="https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md",
                )
            ]
        ),
        compare_result=CompareResult(
            package="httpx",
            version_window="0.27.0..0.28.0",
            base_tag="0.27.0",
            head_tag="0.28.0",
            url="https://github.com/encode/httpx/compare/0.27.0...0.28.0",
        ),
    )


def test_baseline_a_makes_single_llm_call_and_returns_report() -> None:
    case = _sample_case()
    draft = LLMReportDraft(
        verdict="high",
        summary="Removed proxies argument.",
        findings=[
            Finding(
                id="F1",
                category="signature_changed",
                severity="high",
                description="Client no longer accepts proxies.",
                affected_symbols=["httpx.Client"],
                evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
                confidence="high",
            )
        ],
    )
    fake_llm = _FakeLLM(draft)
    report = run_baseline_a(case, fake_llm, context_token_budget=4000)

    assert len(fake_llm.calls) == 1
    assert report.mode == "baseline-a"
    assert report.verdict == "high"
    assert len(report.findings) == 1
    assert report.coverage.is_low_coverage is False


def test_baseline_a_caps_context_and_records_truncation() -> None:
    case = _sample_case(long_release=True)
    plan = plan_baseline_a(case, context_token_budget=500)

    assert plan.estimated_llm_requests == 1
    assert plan.truncated is True
    assert plan.truncation_notes
    assert "Removed deprecated proxies argument" in plan.messages[1].content

    fake_llm = _FakeLLM(LLMReportDraft(verdict="medium", summary="Truncated check."))
    report = run_baseline_a(case, fake_llm, context_token_budget=500)
    assert report.coverage.truncated is True
    assert report.coverage.truncation_notes


def test_baseline_a_forces_unknown_on_low_coverage_even_if_model_says_low() -> None:
    sparse_case = _sample_case(sparse=True)
    fake_llm = _FakeLLM(LLMReportDraft(verdict="low", summary="No issues found."))
    report = run_baseline_a(sparse_case, fake_llm)

    assert len(fake_llm.calls) == 1
    assert report.verdict == "unknown"
    assert report.coverage.is_low_coverage is True
