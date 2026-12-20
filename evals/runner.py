from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from app.agent.baseline_a import run_baseline_a
from app.agent.baseline_b import build_rag_query, run_baseline_b
from app.db.repository import IngestionStore
from app.ingestion.exceptions import IngestionError
from app.ingestion.models import IngestedCase
from app.llm.base import LLMClient
from app.llm.exceptions import QuotaExceeded
from app.retrieval.indexer import load_case_from_snapshot
from app.retrieval.vector import Retriever
from evals.report_metrics import (
    ReportCaseMetrics,
    ReportSummaryMetrics,
    aggregate_report_metrics,
    build_evidence_map,
    evaluate_report_case,
)
from evals.retrieval_metrics import (
    RetrievalCaseMetrics,
    RetrievalSummaryMetrics,
    aggregate_retrieval_metrics,
    compute_case_retrieval_metrics,
)
from evals.schema import EvalCase

DEFAULT_RESULTS_DIR = Path("evals/results")
CaseLoader = Callable[[EvalCase], IngestedCase]


class RetrievalEvalOutput(BaseModel):
    suite: Literal["retrieval"] = "retrieval"
    dataset: str
    run_at: datetime
    limit: int | None = None
    summary: RetrievalSummaryMetrics
    cases: list[RetrievalCaseMetrics] = Field(default_factory=list)


class ReportEvalOutput(BaseModel):
    suite: Literal["report"] = "report"
    mode: Literal["baseline-a", "baseline-b"]
    dataset: str
    run_at: datetime
    limit: int | None = None
    stopped_reason: str | None = None
    summary: ReportSummaryMetrics
    cases: list[ReportCaseMetrics] = Field(default_factory=list)


def make_default_case_loader(store: IngestionStore) -> CaseLoader:
    def _load(case: EvalCase) -> IngestedCase:
        if case.snapshot_path:
            return load_case_from_snapshot(Path(case.snapshot_path))
        loaded = store.load_case_data(case.package, case.version_window)
        if loaded is None:
            raise IngestionError(
                f"No ingested data or snapshot found for eval case {case.id!r} "
                f"({case.package} {case.version_window})."
            )
        return loaded

    return _load


def _default_result_path(prefix: str, now: datetime) -> Path:
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    return DEFAULT_RESULTS_DIR / f"{prefix}_{stamp}.json"


def run_retrieval_eval(
    cases: Sequence[EvalCase],
    retriever: Retriever,
    *,
    dataset_label: str,
    k: int = 5,
    limit: int | None = None,
    out_path: Path | None = None,
) -> tuple[RetrievalEvalOutput, Path]:
    selected = list(cases[:limit]) if limit is not None else list(cases)
    now = datetime.now(UTC)
    per_case: list[RetrievalCaseMetrics] = []

    for case in selected:
        query = build_rag_query(case.package, case.from_version, case.to_version)
        hits = retriever.retrieve(
            query,
            top_k=max(k, 20),
            package=case.package,
            version_window=case.version_window,
        )
        urls = [hit.chunk.url for hit in hits]
        per_case.append(compute_case_retrieval_metrics(case, urls, k=k))

    summary = aggregate_retrieval_metrics(per_case, k=k)
    output = RetrievalEvalOutput(
        dataset=dataset_label,
        run_at=now,
        limit=limit,
        summary=summary,
        cases=per_case,
    )
    target = out_path or _default_result_path("retrieval", now)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(output.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return output, target


def run_report_eval(
    cases: Sequence[EvalCase],
    *,
    dataset_label: str,
    case_loader: CaseLoader,
    llm: LLMClient,
    mode: Literal["baseline-a", "baseline-b"] = "baseline-b",
    retriever: Retriever | None = None,
    top_k: int = 12,
    context_token_budget: int = 6000,
    limit: int | None = None,
    out_path: Path | None = None,
) -> tuple[ReportEvalOutput, Path]:
    if mode == "baseline-b" and retriever is None:
        raise ValueError("baseline-b report evaluation requires a retriever")

    selected = list(cases[:limit]) if limit is not None else list(cases)
    now = datetime.now(UTC)
    per_case: list[ReportCaseMetrics] = []
    stopped_reason: str | None = None

    for case in selected:
        ingested = case_loader(case)
        try:
            if mode == "baseline-a":
                report = run_baseline_a(
                    ingested,
                    llm,
                    context_token_budget=context_token_budget,
                    temperature=0.0,
                )
            else:
                assert retriever is not None
                report = run_baseline_b(
                    ingested,
                    retriever,
                    llm,
                    top_k=top_k,
                    context_token_budget=context_token_budget,
                    temperature=0.0,
                )

            evidence_map = build_evidence_map(ingested)
            metrics = evaluate_report_case(
                case,
                report,
                evidence_map,
                llm,
                context_token_budget=context_token_budget,
            )
            per_case.append(metrics)
        except QuotaExceeded:
            stopped_reason = "quota_exceeded"
            break

    summary = aggregate_report_metrics(per_case)
    output = ReportEvalOutput(
        mode=mode,
        dataset=dataset_label,
        run_at=now,
        limit=limit,
        stopped_reason=stopped_reason,
        summary=summary,
        cases=per_case,
    )
    target = out_path or _default_result_path(f"report_{mode}", now)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(output.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return output, target


def _fmt_metric(value: float | None) -> str:
    return f"{value:.3f}" if value is not None else "n/a"


def format_retrieval_table(output: RetrievalEvalOutput) -> str:
    lines = [
        f"Retrieval eval ({output.dataset}) | k={output.summary.k}",
        f"{'CASE ID':<28}  {'CATEGORY':<14}  {'HIT@K':>6}  {'MRR':>6}  {'RANK':>5}",
        "-" * 68,
    ]
    for c in output.cases:
        rank_str = "-" if c.first_hit_rank is None else str(c.first_hit_rank)
        lines.append(
            f"{c.case_id:<28}  {c.category:<14}  "
            f"{_fmt_metric(c.hit_rate_at_k):>6}  "
            f"{_fmt_metric(c.mrr):>6}  "
            f"{rank_str:>5}"
        )
    lines.append("-" * 68)
    lines.append(
        f"Evaluated: {output.summary.evaluated_cases}/{output.summary.total_cases} "
        f"(skipped no-gold: {output.summary.skipped_no_gold_cases}) | "
        f"Mean Hit@{output.summary.k}: {_fmt_metric(output.summary.mean_hit_rate_at_k)} | "
        f"Mean MRR: {_fmt_metric(output.summary.mean_mrr)}"
    )
    return "\n".join(lines)


def format_report_table(output: ReportEvalOutput) -> str:
    lines = [
        f"Report eval ({output.mode}, {output.dataset})",
        (f"{'CASE ID':<24}  {'CAT':<13}  {'VERDICT':<15}  {'RECALL':>6}  {'PREC':>6}  {'CITE':>6}"),
        "-" * 80,
    ]
    for c in output.cases:
        verdict_col = f"{c.actual_verdict}/{c.expected_verdict}"
        lines.append(
            f"{c.case_id:<24}  {c.category:<13}  {verdict_col:<15}  "
            f"{_fmt_metric(c.finding_recall):>6}  "
            f"{_fmt_metric(c.finding_precision):>6}  "
            f"{_fmt_metric(c.citation_accuracy):>6}"
        )
    s = output.summary
    lines.append("-" * 80)
    lines.append(
        f"Cases: {s.total_cases} | "
        f"Recall: {_fmt_metric(s.mean_finding_recall)} | "
        f"Precision: {_fmt_metric(s.mean_finding_precision)} | "
        f"Hidden recall: {_fmt_metric(s.hidden_finding_recall)} | "
        f"Citation: {_fmt_metric(s.mean_citation_accuracy)} | "
        f"Verdict match: {_fmt_metric(s.verdict_match_rate)}"
    )
    lines.append(
        f"Controls: {s.control_pass_count}/{s.control_total} | "
        f"Coverage honesty: {s.coverage_honest_count}/{s.coverage_honest_total} | "
        f"Judge LLM calls: {s.total_judge_llm_calls}"
    )
    if output.stopped_reason:
        lines.append(f"Stopped early: {output.stopped_reason} (rerun to resume from cache)")
    return "\n".join(lines)
