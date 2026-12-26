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


class _RecordingJudgeLLM:
    """Fake judge LLM that records every message payload sent to it."""

    def __init__(self, *, support_all: bool = True) -> None:
        self.support_all = support_all
        self.payloads: list[dict[str, Any]] = []
        self.calls: list[tuple[type[BaseModel] | None, float]] = []

    def chat(
        self,
        messages: Sequence[ChatMessage | dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]] | None = None,
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        import json

        _ = tools
        self.calls.append((response_schema, temperature))
        user_msg = messages[-1]
        content = user_msg.content if isinstance(user_msg, ChatMessage) else user_msg["content"]
        payload = json.loads(content)
        self.payloads.append(payload)

        if response_schema is BatchedCitationCheckResult:
            parsed: BaseModel = BatchedCitationCheckResult(
                results=[
                    CitationVerdict(
                        finding_id=item["finding_id"],
                        supported=self.support_all,
                        justification="recorded",
                    )
                    for item in payload["items"]
                ]
            )
        else:
            parsed = BatchedFindingMatchResult()

        return LLMResponse(
            text=parsed.model_dump_json(),
            usage=LLMUsage(prompt_tokens=100, completion_tokens=40),
            model="fake/judge:free",
            latency=0.01,
            cache_hit=False,
            parsed=parsed,
        )


def test_build_evidence_map_includes_blob_urls_and_pypi_json_urls() -> None:
    from datetime import UTC, datetime

    from app.ingestion.models import (
        IngestedCase,
        PackageVersion,
        SnapshotFileContent,
        SyncState,
    )
    from evals.report_metrics import build_evidence_map

    now = datetime(2026, 3, 1, tzinfo=UTC)
    ingested = IngestedCase(
        sync_state=SyncState(
            package="demo",
            from_version="1.0.0",
            to_version="2.0.0",
            version_window="1.0.0..2.0.0",
            repo_owner="org",
            repo_name="demo",
            from_tag="1.0.0",
            to_tag="2.0.0",
            from_tag_confidence="high",
            to_tag_confidence="high",
            status="complete",
            synced_at=now,
        ),
        versions=[
            PackageVersion(
                package="demo",
                version="1.0.0",
                requires_python=">=3.7",
                requires_dist=["dep>=1.0"],
                pypi_url="https://pypi.org/project/demo/1.0.0/",
            ),
            PackageVersion(
                package="demo",
                version="2.0.0",
                requires_python=">=3.8",
                requires_dist=["dep>=2.0"],
                pypi_url="https://pypi.org/project/demo/2.0.0/",
            ),
        ],
        changed_file_contents=[
            SnapshotFileContent(
                path="demo/config.py",
                from_ref="1.0.0",
                to_ref="2.0.0",
                from_content="def make_ctx(cert=None, http2=False):\n    pass\n",
                to_content="def make_ctx(cert=None):\n    pass\n",
                from_url="https://github.com/org/demo/blob/1.0.0/demo/config.py",
                to_url="https://github.com/org/demo/blob/2.0.0/demo/config.py",
            )
        ],
    )

    ev_map = build_evidence_map(ingested)

    assert "https://pypi.org/pypi/demo/1.0.0/json" in ev_map
    assert ">=3.7" in ev_map["https://pypi.org/pypi/demo/1.0.0/json"]
    assert "https://pypi.org/pypi/demo/2.0.0/json" in ev_map
    assert ">=3.8" in ev_map["https://pypi.org/pypi/demo/2.0.0/json"]
    assert "https://github.com/org/demo/blob/1.0.0/demo/config.py" in ev_map
    assert "http2=False" in ev_map["https://github.com/org/demo/blob/1.0.0/demo/config.py"]
    assert "https://github.com/org/demo/blob/2.0.0/demo/config.py" in ev_map
    assert (
        "def make_ctx(cert=None):"
        in ev_map["https://github.com/org/demo/blob/2.0.0/demo/config.py"]
    )


def test_citation_judge_receives_relevant_code_and_changelog_passages_only_from_cited_urls() -> (
    None
):
    from evals.report_metrics import _run_batched_citation_check

    filler_code = "\n".join(
        f"def helper_{i}(alpha: int, beta: str = 'value_{i}') -> str:\n"
        f"    return f'{{alpha}}-{{beta}}-{i}'\n"
        for i in range(300)
    )
    from_code = (
        "# File: demo/_config.py (ref: 1.0.0)\n"
        + filler_code
        + "\ndef create_ssl_context(\n    cert=None,\n    verify=True,\n    http2=False,\n):\n"
        "    return (cert, verify, http2)\n"
        "\nclass Client:\n    def got_first_request(self) -> bool:\n        return False\n"
        "    def run(self) -> None:\n        pass\n"
    )
    to_code = (
        "# File: demo/_config.py (ref: 2.0.0)\n"
        + filler_code
        + "\ndef create_ssl_context(\n    verify=True,\n    cert=None,\n):\n"
        "    return (verify, cert)\n"
        "\nclass Client:\n    def run(self) -> None:\n        pass\n"
    )
    changelog = (
        "CHANGELOG.md :: 1.9.1\n\n"
        "CHANGELOG.md :: 2.0.0\n"
        "**Deprecations**\n"
        + "\n".join(
            f"- Unrelated deprecation item number {i} about ssl context configuration details."
            for i in range(180)
        )
        + "\n\n**Changed**\n"
        "- JSON request bodies now use a compact representation without whitespace.\n"
    )
    uncited_secret_source = "UNCITED_SOURCE_MARKER: should never be passed to judge."

    ev_map = {
        "https://github.com/org/demo/blob/1.0.0/demo/_config.py": from_code,
        "https://github.com/org/demo/blob/2.0.0/demo/_config.py": to_code,
        "https://github.com/org/demo/blob/2.0.0/CHANGELOG.md": changelog,
        "https://github.com/org/demo/pull/999": uncited_secret_source,
    }

    findings = [
        Finding(
            id="F-CODE",
            category="signature_changed",
            severity="high",
            description="Removed parameter `http2` from `demo.create_ssl_context`.",
            affected_symbols=["demo.create_ssl_context"],
            evidence=[
                "https://github.com/org/demo/blob/1.0.0/demo/_config.py",
                "https://github.com/org/demo/blob/2.0.0/demo/_config.py",
            ],
            deterministic=True,
        ),
        Finding(
            id="F-REMOVED",
            category="api_removed",
            severity="high",
            description="Removed public method `demo.Client.got_first_request`.",
            affected_symbols=["demo.Client.got_first_request"],
            evidence=[
                "https://github.com/org/demo/blob/1.0.0/demo/_config.py",
                "https://github.com/org/demo/blob/2.0.0/demo/_config.py",
            ],
            deterministic=True,
        ),
        Finding(
            id="F-CHANGELOG",
            category="behavior_changed",
            severity="medium",
            description="JSON request bodies now use a compact representation.",
            affected_symbols=[],
            evidence=["https://github.com/org/demo/blob/2.0.0/CHANGELOG.md"],
            deterministic=False,
        ),
    ]

    judge = _RecordingJudgeLLM()
    verdicts, calls = _run_batched_citation_check(findings, ev_map, judge)

    assert calls >= 1
    assert len(verdicts) == 3
    items_by_id = {
        item["finding_id"]: item for payload in judge.payloads for item in payload["items"]
    }

    # Code claim receives create_ssl_context from BOTH cited versions, not helper_0.
    code_sources = {s["url"]: s["text"] for s in items_by_id["F-CODE"]["cited_sources"]}
    assert set(code_sources) == {
        "https://github.com/org/demo/blob/1.0.0/demo/_config.py",
        "https://github.com/org/demo/blob/2.0.0/demo/_config.py",
    }
    assert (
        "create_ssl_context"
        in code_sources["https://github.com/org/demo/blob/1.0.0/demo/_config.py"]
    )
    assert "http2=False" in code_sources["https://github.com/org/demo/blob/1.0.0/demo/_config.py"]
    assert "helper_0" not in code_sources["https://github.com/org/demo/blob/1.0.0/demo/_config.py"]
    assert (
        "create_ssl_context"
        in code_sources["https://github.com/org/demo/blob/2.0.0/demo/_config.py"]
    )
    assert (
        "http2=False" not in code_sources["https://github.com/org/demo/blob/2.0.0/demo/_config.py"]
    )

    # Removed method claim receives definition in 1.0.0 and explicit absence note in 2.0.0.
    rem_sources = {s["url"]: s["text"] for s in items_by_id["F-REMOVED"]["cited_sources"]}
    assert (
        "def got_first_request"
        in rem_sources["https://github.com/org/demo/blob/1.0.0/demo/_config.py"]
    )
    assert (
        "not defined"
        in rem_sources["https://github.com/org/demo/blob/2.0.0/demo/_config.py"].lower()
    )

    # Changelog claim receives the compact JSON bullet under the 2.0.0 section (not 1.9.1).
    cl_sources = {s["url"]: s["text"] for s in items_by_id["F-CHANGELOG"]["cited_sources"]}
    assert set(cl_sources) == {"https://github.com/org/demo/blob/2.0.0/CHANGELOG.md"}
    assert (
        "compact representation"
        in cl_sources["https://github.com/org/demo/blob/2.0.0/CHANGELOG.md"]
    )
    assert (
        "CHANGELOG.md :: 2.0.0" in cl_sources["https://github.com/org/demo/blob/2.0.0/CHANGELOG.md"]
    )
    assert (
        "CHANGELOG.md :: 1.9.1"
        not in cl_sources["https://github.com/org/demo/blob/2.0.0/CHANGELOG.md"]
    )

    # Uncited source must never appear anywhere in judge payloads.
    for payload in judge.payloads:
        assert "UNCITED_SOURCE_MARKER" not in str(payload)
        assert "pull/999" not in str(payload)


def test_citation_judge_batches_many_findings_without_shrinking_budget_to_120_tokens() -> None:
    from evals.report_metrics import _run_batched_citation_check

    # 30 findings each citing a ~2200-char source; old formula shrunk to 120 tokens (~300 chars).
    ev_map: dict[str, str] = {}
    findings: list[Finding] = []
    for idx in range(30):
        url = f"https://github.com/org/demo/pull/{idx + 1}"
        body = (
            f"PR #{idx + 1}: Change symbol_{idx}\n"
            + ("Background context sentence explaining design details. " * 20)
            + f"\nKey breaking change: `symbol_{idx}` now raises ValueError on invalid input "
            + ("with detailed migration instructions and examples for callers. " * 12)
        )
        ev_map[url] = body
        findings.append(
            Finding(
                id=f"F-{idx + 1:03d}",
                category="behavior_changed",
                severity="medium",
                description=f"`symbol_{idx}` now raises ValueError on invalid input.",
                affected_symbols=[f"demo.symbol_{idx}"],
                evidence=[url],
            )
        )

    judge = _RecordingJudgeLLM()
    verdicts, calls = _run_batched_citation_check(
        findings,
        ev_map,
        judge,
        context_token_budget=5000,
    )

    assert len(verdicts) == 30
    assert all(v.supported for v in verdicts)
    # Must split across multiple batches instead of stuffing 30 findings at 120 tokens into 1 call.
    assert calls > 1
    seen_ids: list[str] = []
    for payload in judge.payloads:
        for item in payload["items"]:
            seen_ids.append(item["finding_id"])
            snip = item["cited_sources"][0]["text"]
            # Each snippet must preserve substantially more than the old 120-token (~300-char) cap.
            assert len(snip) > 600
    assert len(seen_ids) == 30


def test_citation_check_splits_batch_on_structured_output_error_and_excludes_unjudged() -> None:
    import json

    from app.llm.exceptions import StructuredOutputError
    from evals.report_metrics import BatchedCitationCheckResult

    class _FlakyBatchJudgeLLM:
        """Fails StructuredOutputError on batch size >= 2 and on finding F3 even alone."""

        def __init__(self) -> None:
            self.seen_batches: list[list[str]] = []
            self.seen_prompts: list[str] = []

        def chat(
            self,
            messages: Sequence[ChatMessage | dict[str, Any]],
            *,
            tools: Sequence[dict[str, Any]] | None = None,
            response_schema: type[BaseModel] | None = None,
            temperature: float = 0.0,
        ) -> LLMResponse:
            _ = (tools, temperature)
            user_msg = messages[-1]
            content = user_msg.content if isinstance(user_msg, ChatMessage) else user_msg["content"]
            payload = json.loads(content)

            if response_schema is BatchedFindingMatchResult:
                parsed: BaseModel = BatchedFindingMatchResult(
                    gold_matches=[
                        GoldMatchDecision(
                            gold_index=0,
                            matched=True,
                            matched_finding_id="F1",
                            justification="match",
                        )
                    ],
                    reported_matches=[
                        ReportedFindingDecision(
                            finding_id="F1",
                            matched=True,
                            matched_gold_index=0,
                            justification="match",
                        )
                    ],
                )
                return LLMResponse(
                    text=parsed.model_dump_json(),
                    usage=LLMUsage(prompt_tokens=50, completion_tokens=20),
                    model="fake/judge:free",
                    latency=0.01,
                    cache_hit=False,
                    parsed=parsed,
                )

            fids = [item["finding_id"] for item in payload["items"]]
            self.seen_batches.append(fids)
            self.seen_prompts.append(content)
            # Fail when batch has >2 items, OR when F3 is in the batch (including alone).
            if len(fids) > 2 or "F3" in fids:
                raise StructuredOutputError(
                    "Structured output validation failed after retry: Expecting value",
                    requests_made=2,
                )

            results = [
                CitationVerdict(
                    finding_id=fid,
                    supported=(fid != "F2"),
                    justification="ok" if fid != "F2" else "unsupported",
                )
                for fid in fids
            ]
            parsed_cit = BatchedCitationCheckResult(results=results)
            return LLMResponse(
                text=parsed_cit.model_dump_json(),
                usage=LLMUsage(prompt_tokens=60, completion_tokens=25),
                model="fake/judge:free",
                latency=0.01,
                cache_hit=False,
                parsed=parsed_cit,
            )

    case = EvalCase(
        id="c-split",
        package="demo",
        from_version="1.0.0",
        to_version="2.0.0",
        category="major",
        gold_findings=[
            GoldFinding(
                description="Change 1",
                category="api_removed",
                gold_source_urls=["https://github.com/org/demo/pull/1"],
            )
        ],
        expected_verdict="high",
    )
    ev_map = {
        f"https://github.com/org/demo/pull/{i}": f"PR #{i}: details for finding F{i}."
        for i in range(1, 5)
    }
    report = UpgradeReport(
        package="demo",
        from_version="1.0.0",
        to_version="2.0.0",
        mode="baseline-b",
        verdict="high",
        summary="Changes found.",
        findings=[
            Finding(
                id=f"F{i}",
                category="api_removed",
                severity="high",
                description=f"Finding F{i} description.",
                evidence=[f"https://github.com/org/demo/pull/{i}"],
                grounding="grounded",
            )
            for i in range(1, 5)
        ],
        coverage=Coverage(sources_found=["mapped_tags", "releases", "changelog", "compare"]),
    )

    judge = _FlakyBatchJudgeLLM()
    metrics = evaluate_report_case(case, report, ev_map, judge)

    # 4-item batch failed -> split into [F1, F2] (ok) and [F3, F4] (fails -> F3 unjudged, F4 ok).
    assert judge.seen_batches == [
        ["F1", "F2", "F3", "F4"],
        ["F1", "F2"],
        ["F3", "F4"],
        ["F3"],
        ["F4"],
    ]
    assert metrics.unjudged_citations == 1
    assert metrics.unjudged_finding_ids == ["F3"]
    # 3 judged findings: F1 (supported), F2 (unsupported), F4 (supported); F3 excluded!
    assert metrics.total_findings_checked == 3
    assert metrics.supported_citations == 2
    assert metrics.citation_accuracy == round(2 / 3, 4)
    assert metrics.grounded_findings == 2
    assert metrics.groundedness_rate == round(2 / 3, 4)

    agg = aggregate_report_metrics([metrics])
    assert agg.total_unjudged_citations == 1

    # CitationVerdict schema stays unchanged so successful batch prompts/cache keys stay identical.
    cit_schema_props = set(CitationVerdict.model_json_schema()["properties"])
    assert cit_schema_props == {"finding_id", "supported", "justification"}
