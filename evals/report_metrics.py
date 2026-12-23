import json
import math
from collections.abc import Mapping, Sequence

from pydantic import BaseModel, Field

from app.agent.context import estimate_tokens_conservative
from app.agent.dedup import normalize_symbol
from app.ingestion.models import IngestedCase
from app.llm.base import ChatMessage, LLMClient
from app.report.schema import Finding, UpgradeReport, Verdict
from app.retrieval.urls import normalize_url
from evals.judges import (
    CITATION_CHECK_PROMPT_VERSION,
    FINDING_MATCH_PROMPT_VERSION,
    load_judge_prompt,
)
from evals.schema import CaseCategory, EvalCase


class GoldMatchDecision(BaseModel):
    gold_index: int
    matched: bool
    matched_finding_id: str | None = None
    justification: str


class ReportedFindingDecision(BaseModel):
    finding_id: str
    matched: bool
    matched_gold_index: int | None = None
    justification: str


class BatchedFindingMatchResult(BaseModel):
    gold_matches: list[GoldMatchDecision] = Field(default_factory=list)
    reported_matches: list[ReportedFindingDecision] = Field(default_factory=list)


class CitationVerdict(BaseModel):
    finding_id: str
    supported: bool
    justification: str


class BatchedCitationCheckResult(BaseModel):
    results: list[CitationVerdict] = Field(default_factory=list)


class ReportCaseMetrics(BaseModel):
    case_id: str
    package: str
    version_window: str
    category: CaseCategory
    expected_verdict: Verdict
    actual_verdict: Verdict
    verdict_match: bool
    gold_count: int
    reported_count: int
    matched_gold_count: int
    valid_reported_count: int
    finding_recall: float | None = None
    finding_precision: float | None = None
    gold_symbol_count: int = 0
    matched_symbol_count: int = 0
    symbol_recall: float | None = None
    supported_citations: int = 0
    total_findings_checked: int = 0
    citation_accuracy: float | None = None
    grounded_findings: int = 0
    groundedness_rate: float | None = None
    symbol_not_found_count: int = 0
    step_groundedness_rate: float | None = None
    control_pass: bool | None = None
    coverage_honest: bool | None = None
    judge_llm_calls: int = 0
    llm_requests: int = 0
    total_tokens: int = 0
    steps_used: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    hypothetical_cost_usd: float | None = None
    latency_ms: float | None = None
    followup_skipped: bool = False
    verify_skipped: bool = False
    stop_reason: str | None = None
    finding_match_prompt_version: str = FINDING_MATCH_PROMPT_VERSION
    citation_check_prompt_version: str = CITATION_CHECK_PROMPT_VERSION
    gold_matches: list[GoldMatchDecision] = Field(default_factory=list)
    reported_matches: list[ReportedFindingDecision] = Field(default_factory=list)
    citation_verdicts: list[CitationVerdict] = Field(default_factory=list)


class ReportSummaryMetrics(BaseModel):
    total_cases: int
    mean_finding_recall: float | None = None
    mean_finding_precision: float | None = None
    mean_symbol_recall: float | None = None
    hidden_finding_recall: float | None = None
    mean_citation_accuracy: float | None = None
    mean_groundedness_rate: float | None = None
    mean_step_groundedness_rate: float | None = None
    verdict_match_rate: float | None = None
    control_pass_count: int = 0
    control_total: int = 0
    coverage_honest_count: int = 0
    coverage_honest_total: int = 0
    total_judge_llm_calls: int = 0
    mean_llm_requests: float | None = None
    mean_tokens: float | None = None
    tool_error_rate: float | None = None
    total_hypothetical_cost_usd: float | None = None
    followup_skipped_count: int = 0
    verify_skipped_count: int = 0
    latency_p50_ms: float | None = None
    latency_p95_ms: float | None = None


def build_evidence_map(case: IngestedCase) -> dict[str, str]:
    """Map every normalized evidence URL in an IngestedCase to its source text."""
    evidence: dict[str, list[str]] = {}

    def _add(url: str, text: str) -> None:
        norm = normalize_url(url)
        if not norm:
            return
        evidence.setdefault(norm, []).append(text.strip())

    for ver in case.versions:
        summary = (
            f"PyPI {ver.package} {ver.version}: "
            f"requires_python={ver.requires_python}, "
            f"requires_dist={', '.join(ver.requires_dist)}"
        )
        _add(ver.pypi_url, summary)
    for rel in case.releases:
        _add(rel.url, f"Release {rel.tag_name} {rel.name or ''}\n{rel.body}")
    for sec in case.changelog_sections:
        _add(sec.url, f"{sec.source_path} :: {sec.heading}\n{sec.body}")
    if case.compare_result is not None:
        cmp_res = case.compare_result
        commit_msgs = "\n".join(c.message.splitlines()[0] for c in cmp_res.commits[:50])
        _add(cmp_res.url, f"Compare {cmp_res.base_tag}...{cmp_res.head_tag}\n{commit_msgs}")
        for commit in cmp_res.commits:
            if commit.url:
                _add(commit.url, commit.message)
    for pr in case.pull_requests:
        _add(pr.url, f"PR #{pr.number}: {pr.title}\n{pr.body}")
    for issue in case.issues:
        _add(issue.url, f"Issue #{issue.number} ({issue.state}): {issue.title}\n{issue.body}")

    return {url: "\n\n".join(parts) for url, parts in evidence.items()}


def _run_batched_finding_match(
    case: EvalCase,
    report: UpgradeReport,
    judge_llm: LLMClient,
) -> tuple[BatchedFindingMatchResult, int]:
    gold = case.gold_findings
    reported = report.findings

    if not gold and not reported:
        return BatchedFindingMatchResult(), 0
    if not reported:
        return (
            BatchedFindingMatchResult(
                gold_matches=[
                    GoldMatchDecision(
                        gold_index=idx,
                        matched=False,
                        matched_finding_id=None,
                        justification="Report raised no findings.",
                    )
                    for idx in range(len(gold))
                ]
            ),
            0,
        )
    if not gold:
        return (
            BatchedFindingMatchResult(
                reported_matches=[
                    ReportedFindingDecision(
                        finding_id=f.id,
                        matched=False,
                        matched_gold_index=None,
                        justification="No gold breaking changes exist for this case.",
                    )
                    for f in reported
                ]
            ),
            0,
        )

    system_prompt = load_judge_prompt(FINDING_MATCH_PROMPT_VERSION)
    payload = {
        "package": case.package,
        "from_version": case.from_version,
        "to_version": case.to_version,
        "gold_findings": [
            {
                "gold_index": idx,
                "category": g.category,
                "description": g.description,
                "gold_source_urls": [normalize_url(u) for u in g.gold_source_urls],
            }
            for idx, g in enumerate(gold)
        ],
        "reported_findings": [
            {
                "finding_id": f.id,
                "category": f.category,
                "severity": f.severity,
                "description": f.description,
                "affected_symbols": f.affected_symbols,
                "evidence": [normalize_url(u) for u in f.evidence],
            }
            for f in reported
        ],
    }
    messages = [
        ChatMessage(role="system", content=system_prompt),
        ChatMessage(role="user", content=json.dumps(payload, indent=2)),
    ]
    response = judge_llm.chat(
        messages,
        response_schema=BatchedFindingMatchResult,
        temperature=0.0,
    )
    parsed = (
        response.parsed
        if isinstance(response.parsed, BatchedFindingMatchResult)
        else BatchedFindingMatchResult.model_validate_json(response.text)
    )
    return parsed, 1


def _clip_evidence_snippet(text: str, max_tokens: int) -> str:
    if estimate_tokens_conservative(text) <= max_tokens:
        return text
    max_chars = max(80, int(max_tokens * 2.5))
    return text[:max_chars].rstrip() + " [...]"


def _run_batched_citation_check(
    findings: Sequence[Finding],
    evidence_by_url: Mapping[str, str],
    judge_llm: LLMClient,
    *,
    context_token_budget: int = 5000,
) -> tuple[list[CitationVerdict], int]:
    if not findings:
        return [], 0

    normalized_map = {normalize_url(k): v for k, v in evidence_by_url.items() if normalize_url(k)}
    deterministic_verdicts: dict[str, CitationVerdict] = {}
    to_judge: list[dict[str, object]] = []

    per_finding_budget = max(120, context_token_budget // max(1, len(findings)))

    for finding in findings:
        norm_urls = [normalize_url(u) for u in finding.evidence if normalize_url(u)]
        if not norm_urls:
            deterministic_verdicts[finding.id] = CitationVerdict(
                finding_id=finding.id,
                supported=False,
                justification="Finding has no citation URL.",
            )
            continue

        matched_snippets = [
            {"url": url, "text": _clip_evidence_snippet(normalized_map[url], per_finding_budget)}
            for url in norm_urls
            if url in normalized_map
        ]
        if not matched_snippets:
            deterministic_verdicts[finding.id] = CitationVerdict(
                finding_id=finding.id,
                supported=False,
                justification="Cited URL(s) not found in case sources.",
            )
            continue

        to_judge.append(
            {
                "finding_id": finding.id,
                "category": finding.category,
                "description": finding.description,
                "affected_symbols": finding.affected_symbols,
                "cited_sources": matched_snippets,
            }
        )

    calls = 0
    if to_judge:
        system_prompt = load_judge_prompt(CITATION_CHECK_PROMPT_VERSION)
        messages = [
            ChatMessage(role="system", content=system_prompt),
            ChatMessage(role="user", content=json.dumps({"items": to_judge}, indent=2)),
        ]
        response = judge_llm.chat(
            messages,
            response_schema=BatchedCitationCheckResult,
            temperature=0.0,
        )
        calls = 1
        parsed = (
            response.parsed
            if isinstance(response.parsed, BatchedCitationCheckResult)
            else BatchedCitationCheckResult.model_validate_json(response.text)
        )
        for verdict in parsed.results:
            deterministic_verdicts[verdict.finding_id] = verdict

    ordered_verdicts: list[CitationVerdict] = []
    for finding in findings:
        verdict = deterministic_verdicts.get(
            finding.id,
            CitationVerdict(
                finding_id=finding.id,
                supported=False,
                justification="Judge omitted verdict for finding.",
            ),
        )
        ordered_verdicts.append(verdict)
    return ordered_verdicts, calls


def compute_case_symbol_recall(
    case: EvalCase,
    report: UpgradeReport,
) -> tuple[float | None, int, int]:
    """Deterministic, zero-LLM recall over optional GoldFinding.symbols (separate from judge)."""
    gold_symbols = {
        norm
        for gf in case.gold_findings
        for raw_sym in gf.symbols
        if (norm := normalize_symbol(raw_sym))
    }
    if not gold_symbols:
        return None, 0, 0
    reported_symbols = {
        norm
        for finding in report.findings
        for raw_sym in finding.affected_symbols
        if (norm := normalize_symbol(raw_sym))
    }
    matched = len(gold_symbols & reported_symbols)
    total = len(gold_symbols)
    return round(matched / total, 4), matched, total


def compute_case_groundedness(
    report: UpgradeReport,
    citation_verdicts: Sequence[CitationVerdict],
) -> tuple[int, float | None, int, float | None]:
    """Compute finding and recommended-step groundedness rates for one report."""
    verdict_by_id = {v.finding_id: v for v in citation_verdicts}
    grounded_findings = 0
    symbol_not_found_count = 0

    for finding in report.findings:
        if finding.grounding == "symbol_not_found":
            symbol_not_found_count += 1
            continue
        verdict = verdict_by_id.get(finding.id)
        if verdict is not None and verdict.supported:
            grounded_findings += 1

    reported_count = len(report.findings)
    groundedness_rate = round(grounded_findings / reported_count, 4) if reported_count > 0 else None

    checkable_steps = [
        s for s in report.step_grounding if s.grounding in ("grounded", "symbol_not_found")
    ]
    if checkable_steps:
        grounded_steps = sum(1 for s in checkable_steps if s.grounding == "grounded")
        step_groundedness_rate: float | None = round(grounded_steps / len(checkable_steps), 4)
    else:
        step_groundedness_rate = None

    return grounded_findings, groundedness_rate, symbol_not_found_count, step_groundedness_rate


def evaluate_report_case(
    case: EvalCase,
    report: UpgradeReport,
    evidence_by_url: Mapping[str, str],
    judge_llm: LLMClient,
    *,
    context_token_budget: int = 5000,
) -> ReportCaseMetrics:
    match_result, match_calls = _run_batched_finding_match(case, report, judge_llm)
    citation_verdicts, citation_calls = _run_batched_citation_check(
        report.findings,
        evidence_by_url,
        judge_llm,
        context_token_budget=context_token_budget,
    )

    gold_count = len(case.gold_findings)
    reported_count = len(report.findings)

    matched_gold_indices = {
        decision.gold_index
        for decision in match_result.gold_matches
        if decision.matched and 0 <= decision.gold_index < gold_count
    }
    matched_gold_count = len(matched_gold_indices)

    reported_ids = {f.id for f in report.findings}
    valid_reported_ids = {
        decision.finding_id
        for decision in match_result.reported_matches
        if decision.matched and decision.finding_id in reported_ids
    }
    valid_reported_count = len(valid_reported_ids)

    finding_recall = (matched_gold_count / gold_count) if gold_count > 0 else None
    finding_precision = (valid_reported_count / reported_count) if reported_count > 0 else None
    symbol_recall, matched_symbol_count, gold_symbol_count = compute_case_symbol_recall(
        case, report
    )

    supported_citations = sum(1 for v in citation_verdicts if v.supported)
    citation_accuracy = (supported_citations / reported_count) if reported_count > 0 else None
    (
        grounded_findings,
        groundedness_rate,
        symbol_not_found_count,
        step_groundedness_rate,
    ) = compute_case_groundedness(report, citation_verdicts)

    control_pass: bool | None = None
    if case.category == "minor_control":
        control_pass = report.verdict == "low" and reported_count == 0

    coverage_honest: bool | None = None
    if case.category == "low_coverage":
        coverage_honest = report.verdict == "unknown"

    return ReportCaseMetrics(
        case_id=case.id,
        package=case.package,
        version_window=case.version_window,
        category=case.category,
        expected_verdict=case.expected_verdict,
        actual_verdict=report.verdict,
        verdict_match=report.verdict == case.expected_verdict,
        gold_count=gold_count,
        reported_count=reported_count,
        matched_gold_count=matched_gold_count,
        valid_reported_count=valid_reported_count,
        finding_recall=round(finding_recall, 4) if finding_recall is not None else None,
        finding_precision=round(finding_precision, 4) if finding_precision is not None else None,
        gold_symbol_count=gold_symbol_count,
        matched_symbol_count=matched_symbol_count,
        symbol_recall=symbol_recall,
        supported_citations=supported_citations,
        total_findings_checked=reported_count,
        citation_accuracy=(round(citation_accuracy, 4) if citation_accuracy is not None else None),
        grounded_findings=grounded_findings,
        groundedness_rate=groundedness_rate,
        symbol_not_found_count=symbol_not_found_count,
        step_groundedness_rate=step_groundedness_rate,
        control_pass=control_pass,
        coverage_honest=coverage_honest,
        judge_llm_calls=match_calls + citation_calls,
        gold_matches=match_result.gold_matches,
        reported_matches=match_result.reported_matches,
        citation_verdicts=citation_verdicts,
    )


def _mean_or_none(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 4)


def _percentile(values: Sequence[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    pos = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return round(ordered[lo], 2)
    weight = pos - lo
    return round(ordered[lo] * (1.0 - weight) + ordered[hi] * weight, 2)


def aggregate_report_metrics(results: Sequence[ReportCaseMetrics]) -> ReportSummaryMetrics:
    recalls = [r.finding_recall for r in results if r.finding_recall is not None]
    precisions = [r.finding_precision for r in results if r.finding_precision is not None]
    symbol_recalls = [r.symbol_recall for r in results if r.symbol_recall is not None]
    hidden_recalls = [
        r.finding_recall for r in results if r.category == "hidden" and r.finding_recall is not None
    ]
    citations = [r.citation_accuracy for r in results if r.citation_accuracy is not None]
    grounded_rates = [r.groundedness_rate for r in results if r.groundedness_rate is not None]
    step_grounded_rates = [
        r.step_groundedness_rate for r in results if r.step_groundedness_rate is not None
    ]
    verdicts = [1.0 if r.verdict_match else 0.0 for r in results]
    controls = [r.control_pass for r in results if r.control_pass is not None]
    honesty = [r.coverage_honest for r in results if r.coverage_honest is not None]
    requests_list = [float(r.llm_requests) for r in results if r.llm_requests > 0]
    tokens_list = [float(r.total_tokens) for r in results if r.total_tokens > 0]
    total_tool_calls = sum(r.tool_calls for r in results)
    total_tool_errors = sum(r.tool_errors for r in results)
    tool_error_rate = (
        round(total_tool_errors / total_tool_calls, 4) if total_tool_calls > 0 else None
    )
    hypo_costs = [r.hypothetical_cost_usd for r in results if r.hypothetical_cost_usd is not None]
    total_hypo_cost = round(sum(hypo_costs), 8) if hypo_costs else None
    latencies = [r.latency_ms for r in results if r.latency_ms is not None]

    return ReportSummaryMetrics(
        total_cases=len(results),
        mean_finding_recall=_mean_or_none(recalls),
        mean_finding_precision=_mean_or_none(precisions),
        mean_symbol_recall=_mean_or_none(symbol_recalls),
        hidden_finding_recall=_mean_or_none(hidden_recalls),
        mean_citation_accuracy=_mean_or_none(citations),
        mean_groundedness_rate=_mean_or_none(grounded_rates),
        mean_step_groundedness_rate=_mean_or_none(step_grounded_rates),
        verdict_match_rate=_mean_or_none(verdicts),
        control_pass_count=sum(1 for c in controls if c),
        control_total=len(controls),
        coverage_honest_count=sum(1 for h in honesty if h),
        coverage_honest_total=len(honesty),
        total_judge_llm_calls=sum(r.judge_llm_calls for r in results),
        mean_llm_requests=_mean_or_none(requests_list),
        mean_tokens=_mean_or_none(tokens_list),
        tool_error_rate=tool_error_rate,
        total_hypothetical_cost_usd=total_hypo_cost,
        followup_skipped_count=sum(1 for r in results if r.followup_skipped),
        verify_skipped_count=sum(1 for r in results if r.verify_skipped),
        latency_p50_ms=_percentile(latencies, 50.0),
        latency_p95_ms=_percentile(latencies, 95.0),
    )
