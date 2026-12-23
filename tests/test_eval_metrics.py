from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from app.llm.base import ChatMessage, LLMResponse, LLMUsage
from app.report.schema import Coverage, Finding, StepGrounding, UpgradeReport
from evals.report_metrics import (
    BatchedCitationCheckResult,
    BatchedFindingMatchResult,
    CitationVerdict,
    GoldMatchDecision,
    ReportedFindingDecision,
    aggregate_report_metrics,
    compute_case_groundedness,
    evaluate_report_case,
)
from evals.retrieval_metrics import aggregate_retrieval_metrics, compute_case_retrieval_metrics
from evals.schema import EvalCase, GoldFinding, load_eval_cases


class _ScriptedJudgeLLM:
    def __init__(self, responses: list[BaseModel]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[type[BaseModel] | None, float]] = []

    def chat(
        self,
        messages: Sequence[ChatMessage | dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]] | None = None,
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        _ = (messages, tools)
        self.calls.append((response_schema, temperature))
        parsed = self._responses.pop(0)
        return LLMResponse(
            text=parsed.model_dump_json(),
            usage=LLMUsage(prompt_tokens=80, completion_tokens=30),
            model="fake/judge:free",
            latency=0.02,
            cache_hit=False,
            parsed=parsed,
        )


def test_load_examples_jsonl_is_valid_and_clearly_marked_as_examples() -> None:
    cases = load_eval_cases(Path("evals/datasets/examples.jsonl"))
    assert len(cases) == 3
    for case in cases:
        assert case.id.startswith("EXAMPLE-")
        assert "ILLUSTRATIVE EXAMPLE ONLY" in case.notes


def test_retrieval_metrics_normalizes_urls_and_computes_hit_at_k_and_mrr() -> None:
    case_hit = EvalCase(
        id="c1",
        package="demo",
        from_version="1.0.0",
        to_version="2.0.0",
        category="major",
        gold_findings=[
            GoldFinding(
                description="Removed old_fn",
                category="api_removed",
                gold_source_urls=["https://github.com/org/demo/blob/v2.0.0/CHANGELOG.md"],
            )
        ],
        expected_verdict="high",
    )
    # Gold URL appears at rank 2 with uppercase host, trailing slash, and fragment.
    m1 = compute_case_retrieval_metrics(
        case_hit,
        [
            "https://github.com/org/demo/issues/1",
            "HTTPS://GitHub.COM/org/demo/blob/v2.0.0/CHANGELOG.md/#v200",
            "https://github.com/org/demo/pull/2",
        ],
        k=5,
    )
    assert m1.first_hit_rank == 2
    assert m1.hit_rate_at_k == 1.0
    assert m1.mrr == 0.5

    # Gold URL found at rank 4 with k=2 -> hit_rate@2 is 0.0, MRR is 0.25.
    m2 = compute_case_retrieval_metrics(
        case_hit,
        [
            "https://github.com/org/demo/issues/1",
            "https://github.com/org/demo/issues/2",
            "https://github.com/org/demo/issues/3",
            "https://github.com/org/demo/blob/v2.0.0/CHANGELOG.md/",
        ],
        k=2,
    )
    assert m2.hit_rate_at_k == 0.0
    assert m2.mrr == 0.25

    control = EvalCase(
        id="c-ctrl",
        package="demo",
        from_version="1.0.0",
        to_version="1.0.1",
        category="minor_control",
        gold_findings=[],
        expected_verdict="low",
    )
    m_ctrl = compute_case_retrieval_metrics(control, ["https://github.com/org/demo/issues/1"], k=2)
    assert m_ctrl.skipped_no_gold is True

    summary = aggregate_retrieval_metrics([m1, m2, m_ctrl], k=2)
    assert summary.total_cases == 3
    assert summary.evaluated_cases == 2
    assert summary.skipped_no_gold_cases == 1
    assert summary.mean_hit_rate_at_k == 0.5
    assert summary.mean_mrr == 0.375


def test_report_metrics_batched_judge_and_citation_accuracy() -> None:
    case = EvalCase(
        id="c-major",
        package="demo",
        from_version="1.0.0",
        to_version="2.0.0",
        category="hidden",
        gold_findings=[
            GoldFinding(
                description="Removed LegacyClient",
                category="api_removed",
                gold_source_urls=["https://github.com/org/demo/blob/v2.0.0/CHANGELOG.md"],
            ),
            GoldFinding(
                description="Changed default timeout to 5s",
                category="behavior_changed",
                gold_source_urls=["https://github.com/org/demo/pull/77"],
            ),
        ],
        expected_verdict="high",
    )
    report = UpgradeReport(
        package="demo",
        from_version="1.0.0",
        to_version="2.0.0",
        mode="baseline-b",
        verdict="high",
        summary="Breaking changes found.",
        findings=[
            Finding(
                id="F1",
                category="api_removed",
                severity="high",
                description="LegacyClient was removed.",
                evidence=["HTTPS://GitHub.com/org/demo/blob/v2.0.0/CHANGELOG.md/#sec"],
                confidence="high",
            ),
            Finding(
                id="F2",
                category="other",
                severity="low",
                description="Hallucinated change with fabricated URL.",
                evidence=["https://github.com/org/demo/pull/999999"],
                confidence="low",
            ),
            Finding(
                id="F3",
                category="behavior_changed",
                severity="medium",
                description="Default timeout changed to 5s.",
                evidence=["https://github.com/org/demo/pull/77/"],
                confidence="high",
            ),
        ],
        coverage=Coverage(sources_found=["mapped_tags", "releases", "changelog", "compare"]),
    )
    evidence_map = {
        "https://github.com/org/demo/blob/v2.0.0/CHANGELOG.md": "Removed LegacyClient.",
        "https://github.com/org/demo/pull/77": "Default timeout is now 5s.",
    }
    judge = _ScriptedJudgeLLM(
        [
            BatchedFindingMatchResult(
                gold_matches=[
                    GoldMatchDecision(
                        gold_index=0,
                        matched=True,
                        matched_finding_id="F1",
                        justification="Both describe LegacyClient removal.",
                    ),
                    GoldMatchDecision(
                        gold_index=1,
                        matched=True,
                        matched_finding_id="F3",
                        justification="Both describe default timeout change to 5s.",
                    ),
                ],
                reported_matches=[
                    ReportedFindingDecision(
                        finding_id="F1",
                        matched=True,
                        matched_gold_index=0,
                        justification="Matches gold 0.",
                    ),
                    ReportedFindingDecision(
                        finding_id="F2",
                        matched=False,
                        matched_gold_index=None,
                        justification="Not present in gold findings.",
                    ),
                    ReportedFindingDecision(
                        finding_id="F3",
                        matched=True,
                        matched_gold_index=1,
                        justification="Matches gold 1.",
                    ),
                ],
            ),
            BatchedCitationCheckResult(
                results=[
                    CitationVerdict(
                        finding_id="F1",
                        supported=True,
                        justification="Changelog explicitly states LegacyClient removed.",
                    ),
                    CitationVerdict(
                        finding_id="F3",
                        supported=True,
                        justification="PR #77 confirms timeout changed to 5s.",
                    ),
                ]
            ),
        ]
    )

    metrics = evaluate_report_case(case, report, evidence_map, judge)

    # Exactly 1 batched finding-match call + 1 batched citation-check call (both at temp 0.0).
    assert len(judge.calls) == 2
    assert judge.calls == [
        (BatchedFindingMatchResult, 0.0),
        (BatchedCitationCheckResult, 0.0),
    ]
    assert metrics.judge_llm_calls == 2
    assert metrics.finding_recall == 1.0
    assert metrics.finding_precision == round(2 / 3, 4)
    # F2 failed deterministically because its URL is absent from evidence_map -> 2/3 supported.
    assert metrics.supported_citations == 2
    assert metrics.citation_accuracy == round(2 / 3, 4)
    assert metrics.verdict_match is True


def test_report_metrics_control_and_low_coverage_use_zero_judge_calls() -> None:
    judge = _ScriptedJudgeLLM([])
    control_case = EvalCase(
        id="ctrl",
        package="demo",
        from_version="1.0.0",
        to_version="1.0.1",
        category="minor_control",
        gold_findings=[],
        expected_verdict="low",
    )
    control_report = UpgradeReport(
        package="demo",
        from_version="1.0.0",
        to_version="1.0.1",
        mode="baseline-b",
        verdict="low",
        summary="Bugfix release only.",
        findings=[],
        coverage=Coverage(sources_found=["mapped_tags", "releases", "changelog"]),
    )
    m_ctrl = evaluate_report_case(control_case, control_report, {}, judge)
    assert m_ctrl.judge_llm_calls == 0
    assert m_ctrl.control_pass is True
    assert m_ctrl.verdict_match is True

    sparse_case = EvalCase(
        id="sparse",
        package="demo",
        from_version="0.1.0",
        to_version="0.2.0",
        category="low_coverage",
        gold_findings=[],
        expected_verdict="unknown",
    )
    sparse_report = UpgradeReport(
        package="demo",
        from_version="0.1.0",
        to_version="0.2.0",
        mode="baseline-b",
        verdict="unknown",
        summary="Coverage is low.",
        findings=[],
        coverage=Coverage(
            sources_found=[],
            sources_missing=["mapped_tags", "releases", "changelog", "compare"],
            is_low_coverage=True,
        ),
    )
    m_sparse = evaluate_report_case(sparse_case, sparse_report, {}, judge)
    assert m_sparse.judge_llm_calls == 0
    assert m_sparse.coverage_honest is True

    summary = aggregate_report_metrics([m_ctrl, m_sparse])
    assert summary.control_pass_count == 1
    assert summary.control_total == 1
    assert summary.coverage_honest_count == 1
    assert summary.coverage_honest_total == 1
    assert summary.verdict_match_rate == 1.0
    assert summary.total_judge_llm_calls == 0


def test_groundedness_metric_combines_citation_support_and_symbol_grounding() -> None:
    report = UpgradeReport(
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        mode="agent+signals",
        verdict="high",
        summary="Upgrade changes found.",
        findings=[
            Finding(
                id="F1",
                category="signature_changed",
                severity="high",
                description="Removed proxies.",
                evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
                grounding="grounded",
            ),
            Finding(
                id="F2",
                category="api_removed",
                severity="high",
                description="Hallucinated httpx.SSLContext removed.",
                evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
                grounding="symbol_not_found",
            ),
            Finding(
                id="F3",
                category="behavior_changed",
                severity="medium",
                description="Internal helper changed.",
                evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
                grounding="cannot_check",
            ),
            Finding(
                id="F4",
                category="deprecation",
                severity="low",
                description="Unsupported claim.",
                evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
                grounding="grounded",
            ),
        ],
        step_grounding=[
            StepGrounding(index=0, step="Replace httpx.Client proxies", grounding="grounded"),
            StepGrounding(
                index=1,
                step="Use httpx.SSLContext",
                grounding="symbol_not_found",
                missing_symbols=["httpx.SSLContext"],
            ),
            StepGrounding(
                index=2,
                step="Check httpx._urlparse",
                grounding="cannot_check",
                cannot_check_symbols=["httpx._urlparse"],
            ),
        ],
        coverage=Coverage(sources_found=["mapped_tags", "releases", "changelog", "compare"]),
    )
    verdicts = [
        CitationVerdict(finding_id="F1", supported=True, justification="ok"),
        CitationVerdict(finding_id="F2", supported=True, justification="text mentions ssl"),
        CitationVerdict(finding_id="F3", supported=True, justification="ok"),
        CitationVerdict(finding_id="F4", supported=False, justification="not in source"),
    ]

    grounded_count, grounded_rate, missing_sym_count, step_rate = compute_case_groundedness(
        report, verdicts
    )
    # F1 (grounded + supported) and F3 (cannot_check + supported) are grounded;
    # F2 fails symbol grounding and F4 fails citation support -> 2/4 = 0.5.
    assert grounded_count == 2
    assert grounded_rate == 0.5
    assert missing_sym_count == 1
    # Steps: 1 grounded, 1 symbol_not_found, 1 cannot_check (excluded) -> 1/2 = 0.5.
    assert step_rate == 0.5

    case = EvalCase(
        id="c-grnd",
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        category="major",
        gold_findings=[
            GoldFinding(
                description="Removed proxies",
                category="signature_changed",
                gold_source_urls=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
            )
        ],
        expected_verdict="high",
    )
    judge = _ScriptedJudgeLLM(
        [
            BatchedFindingMatchResult(
                gold_matches=[
                    GoldMatchDecision(
                        gold_index=0, matched=True, matched_finding_id="F1", justification="match"
                    )
                ],
                reported_matches=[
                    ReportedFindingDecision(
                        finding_id="F1", matched=True, matched_gold_index=0, justification="match"
                    )
                ],
            ),
            BatchedCitationCheckResult(results=verdicts),
        ]
    )
    case_metrics = evaluate_report_case(
        case,
        report,
        {"https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md": "Removed proxies."},
        judge,
    ).model_copy(
        update={
            "total_tokens": 1000,
            "tool_calls": 10,
            "tool_errors": 1,
            "hypothetical_cost_usd": 0.0012,
        }
    )
    assert case_metrics.citation_accuracy == 0.75
    assert case_metrics.groundedness_rate == 0.5
    assert case_metrics.step_groundedness_rate == 0.5

    agg = aggregate_report_metrics([case_metrics])
    assert agg.mean_groundedness_rate == 0.5
    assert agg.mean_step_groundedness_rate == 0.5
    assert agg.mean_tokens == 1000.0
    assert agg.tool_error_rate == 0.1
    assert agg.total_hypothetical_cost_usd == 0.0012
