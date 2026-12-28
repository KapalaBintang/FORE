import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from langgraph.checkpoint.memory import InMemorySaver
from pydantic import BaseModel, Field

from app.agent.baseline_a import run_baseline_a
from app.agent.baseline_b import build_rag_query, run_baseline_b
from app.agent.checkpointer import run_async
from app.agent.gateway import InProcessToolGateway
from app.agent.graph import run_agent_graph
from app.agent.prompts import (
    CLASSIFY_PROMPT_VERSION,
    SYNTHESIZE_PROMPT_VERSION,
    VERIFY_PROMPT_VERSION,
)
from app.agent.skill_mode import SKILL_PROMPT_VERSION, run_skill_mode_agent
from app.agent.state import AgentBudgets
from app.db.chunk_store import ChunkStore
from app.db.repository import IngestionStore
from app.ingestion.exceptions import IngestionError
from app.ingestion.models import IngestedCase
from app.llm.base import LLMClient
from app.llm.exceptions import QuotaExceeded
from app.mcp_server.data_source import EvidenceDataSource
from app.mcp_server.server import MCPServerContext
from app.retrieval.indexer import load_case_from_snapshot
from app.retrieval.vector import Retriever
from evals.judges import CITATION_CHECK_PROMPT_VERSION, FINDING_MATCH_PROMPT_VERSION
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
from evals.schema import EvalCase, SplitFilter, filter_cases_by_split
from evals.test_guard import guard_and_record_test_split_run

DEFAULT_RESULTS_DIR = Path("evals/results")
DEFAULT_REPORTS_DIR = Path("evals/reports")
CaseLoader = Callable[[EvalCase], IngestedCase]
ReportMode = Literal["baseline-a", "baseline-b", "agent", "agent+signals", "skill"]


class RetrievalEvalOutput(BaseModel):
    suite: Literal["retrieval"] = "retrieval"
    dataset: str
    split: SplitFilter = "all"
    run_at: datetime
    limit: int | None = None
    summary: RetrievalSummaryMetrics
    cases: list[RetrievalCaseMetrics] = Field(default_factory=list)


class ReportEvalOutput(BaseModel):
    suite: Literal["report"] = "report"
    mode: ReportMode
    dataset: str
    split: SplitFilter = "all"
    model_name: str | None = None
    run_at: datetime
    limit: int | None = None
    max_tokens: int = 24_000
    max_wall_seconds: float = 120.0
    prompt_versions: dict[str, str] = Field(default_factory=dict)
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
    split: SplitFilter = "all",
    k: int = 5,
    limit: int | None = None,
    out_path: Path | None = None,
    allow_test_rerun: bool = False,
    test_ledger_path: Path | None = None,
) -> tuple[RetrievalEvalOutput, Path]:
    filtered = filter_cases_by_split(cases, split)
    selected = list(filtered[:limit]) if limit is not None else list(filtered)
    now = datetime.now(UTC)
    guard_and_record_test_split_run(
        split=split,
        suite="retrieval",
        mode=None,
        dataset_label=dataset_label,
        cases=cases,
        selected_cases=selected,
        model_name=getattr(getattr(retriever, "_embedder", None), "model_name", None),
        extra_config={"k": k, "limit": limit},
        allow_test_rerun=allow_test_rerun,
        ledger_path=test_ledger_path,
        now=now,
    )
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
        split=split,
        run_at=now,
        limit=limit,
        summary=summary,
        cases=per_case,
    )
    target = out_path or _default_result_path("retrieval", now)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(output.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return output, target


def _resolve_case_snapshot_dir(case: EvalCase, fallback_dir: Path | None) -> Path:
    if case.snapshot_path:
        snap = Path(case.snapshot_path)
        if not snap.is_file():
            raise FileNotFoundError(f"Frozen snapshot for eval case {case.id!r} not found: {snap}")
        return snap.parent
    if fallback_dir is not None and fallback_dir.is_dir():
        return fallback_dir
    raise FileNotFoundError(
        f"Eval case {case.id!r} requires a frozen snapshot (snapshot_path or --snapshot-dir); "
        "agent evaluation never uses live data."
    )


def run_report_eval(
    cases: Sequence[EvalCase],
    *,
    dataset_label: str,
    case_loader: CaseLoader,
    llm: LLMClient,
    mode: ReportMode = "baseline-b",
    retriever: Retriever | None = None,
    chunk_store: ChunkStore | None = None,
    snapshot_dir: Path | None = None,
    split: SplitFilter = "all",
    top_k: int = 12,
    context_token_budget: int = 6000,
    max_llm_requests: int = 8,
    max_tokens: int = 24_000,
    max_wall_seconds: float = 120.0,
    model_name: str | None = None,
    limit: int | None = None,
    out_path: Path | None = None,
    allow_test_rerun: bool = False,
    test_ledger_path: Path | None = None,
) -> tuple[ReportEvalOutput, Path]:
    if mode == "baseline-b" and retriever is None:
        raise ValueError("baseline-b report evaluation requires a retriever")

    filtered = filter_cases_by_split(cases, split)
    selected = list(filtered[:limit]) if limit is not None else list(filtered)
    now = datetime.now(UTC)
    prompt_versions: dict[str, str] = {
        "finding_match": FINDING_MATCH_PROMPT_VERSION,
        "citation_check": CITATION_CHECK_PROMPT_VERSION,
    }
    if mode in ("agent", "agent+signals"):
        prompt_versions.update(
            {
                "classify": CLASSIFY_PROMPT_VERSION,
                "synthesize": SYNTHESIZE_PROMPT_VERSION,
                "verify": VERIFY_PROMPT_VERSION,
            }
        )
    elif mode == "skill":
        prompt_versions["skill"] = SKILL_PROMPT_VERSION
    guard_and_record_test_split_run(
        split=split,
        suite="report",
        mode=mode,
        dataset_label=dataset_label,
        cases=cases,
        selected_cases=selected,
        model_name=model_name,
        prompt_versions=prompt_versions,
        extra_config={
            "top_k": top_k,
            "context_token_budget": context_token_budget,
            "max_llm_requests": max_llm_requests,
            "max_tokens": max_tokens,
            "max_wall_seconds": max_wall_seconds,
            "limit": limit,
        },
        allow_test_rerun=allow_test_rerun,
        ledger_path=test_ledger_path,
        now=now,
    )
    per_case: list[ReportCaseMetrics] = []
    stopped_reason: str | None = None

    for case in selected:
        ingested = case_loader(case)
        try:
            t0 = time.perf_counter()
            llm_requests = 1
            total_tokens = 0
            steps_used = 0
            tool_calls = 0
            tool_errors = 0
            hypothetical_cost_usd: float | None = None
            followup_skipped = False
            verify_skipped = False
            case_stop_reason: str | None = None

            if mode == "baseline-a":
                report = run_baseline_a(
                    ingested,
                    llm,
                    context_token_budget=context_token_budget,
                    temperature=0.0,
                )
            elif mode == "baseline-b":
                assert retriever is not None
                report = run_baseline_b(
                    ingested,
                    retriever,
                    llm,
                    top_k=top_k,
                    context_token_budget=context_token_budget,
                    temperature=0.0,
                )
            elif mode == "skill":
                case_snap_dir = _resolve_case_snapshot_dir(case, snapshot_dir)
                ds = EvidenceDataSource(
                    mode="snapshot",
                    allow_live_fallback=False,
                    snapshot_dir=case_snap_dir,
                    chunk_store=chunk_store,
                    retriever_override=retriever,
                )
                gateway = InProcessToolGateway(MCPServerContext(data_source=ds))
                skill_res = run_async(
                    run_skill_mode_agent(
                        gateway,
                        package=case.package,
                        from_version=case.from_version,
                        to_version=case.to_version,
                        llm=llm,
                        context_token_budget=context_token_budget,
                        temperature=0.0,
                    )
                )
                report = skill_res.report
                llm_requests = skill_res.llm_requests
                total_tokens = skill_res.total_tokens
                steps_used = skill_res.tool_calls + 1
                tool_calls = skill_res.tool_calls
                tool_errors = skill_res.tool_errors
            else:
                case_snap_dir = _resolve_case_snapshot_dir(case, snapshot_dir)
                ds = EvidenceDataSource(
                    mode="snapshot",
                    allow_live_fallback=False,
                    snapshot_dir=case_snap_dir,
                    chunk_store=chunk_store,
                    retriever_override=retriever,
                )
                gateway = InProcessToolGateway(MCPServerContext(data_source=ds))
                budgets = AgentBudgets(
                    max_llm_requests=max_llm_requests,
                    max_tokens=max_tokens,
                    max_wall_seconds=max_wall_seconds,
                    context_token_budget=context_token_budget,
                )
                final = run_async(
                    run_agent_graph(
                        gateway,
                        package=case.package,
                        from_version=case.from_version,
                        to_version=case.to_version,
                        llm=llm,
                        signals_enabled=(mode == "agent+signals"),
                        budgets=budgets,
                        checkpointer=InMemorySaver(),
                        thread_id=f"eval:{mode}:{case.id}",
                        temperature=0.0,
                    )
                )
                case_stop_reason = final.get("stop_reason")
                if case_stop_reason == "quota_exceeded":
                    stopped_reason = "quota_exceeded"
                    break
                report = final["report"]
                assert report is not None
                llm_requests = int(final.get("requests_used", 0) or 0)
                total_tokens = int(final.get("tokens_used", 0) or 0)
                steps_used = int(final.get("steps_used", 0) or 0)
                trace = final.get("trace")
                if trace is not None:
                    followup_skipped = "followup" in trace.skipped_optional_nodes
                    verify_skipped = "verify" in trace.skipped_optional_nodes
                    tool_calls = trace.tool_calls_total
                    tool_errors = trace.tool_errors_total
                    hypothetical_cost_usd = trace.hypothetical_cost_usd
                    if trace.steps_used > 0:
                        steps_used = trace.steps_used

            elapsed_ms = round(max(0.0, (time.perf_counter() - t0) * 1000.0), 2)
            evidence_map = build_evidence_map(ingested)
            metrics = evaluate_report_case(
                case,
                report,
                evidence_map,
                llm,
                context_token_budget=context_token_budget,
            )
            metrics = metrics.model_copy(
                update={
                    "llm_requests": llm_requests,
                    "total_tokens": total_tokens,
                    "steps_used": steps_used,
                    "tool_calls": tool_calls,
                    "tool_errors": tool_errors,
                    "hypothetical_cost_usd": hypothetical_cost_usd,
                    "latency_ms": elapsed_ms,
                    "followup_skipped": followup_skipped,
                    "verify_skipped": verify_skipped,
                    "stop_reason": case_stop_reason,
                }
            )
            per_case.append(metrics)
        except QuotaExceeded:
            stopped_reason = "quota_exceeded"
            break

    summary = aggregate_report_metrics(per_case)
    output = ReportEvalOutput(
        mode=mode,
        dataset=dataset_label,
        split=split,
        model_name=model_name,
        run_at=now,
        limit=limit,
        max_tokens=max_tokens,
        max_wall_seconds=max_wall_seconds,
        prompt_versions=prompt_versions,
        stopped_reason=stopped_reason,
        summary=summary,
        cases=per_case,
    )
    target = out_path or _default_result_path(f"report_{mode}", now)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(output.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return output, target


def format_report_comparison_markdown(
    outputs: Sequence[ReportEvalOutput],
    *,
    dataset_label: str,
    split: SplitFilter,
    model_name: str | None = None,
) -> str:
    now_str = (
        outputs[0].run_at.strftime("%Y-%m-%d %H:%M:%SZ")
        if outputs
        else datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%SZ")
    )
    case_count = outputs[0].summary.total_cases if outputs else 0
    model_display = model_name or (outputs[0].model_name if outputs else None) or "unknown"

    lines = [
        "# Baseline vs Agent Evaluation Comparison",
        "",
        f"- **Date (UTC):** {now_str}",
        f"- **Dataset:** `{dataset_label}`",
        f"- **Split:** `{split}` ({case_count} case(s))",
        f"- **Model:** `{model_display}`",
        (
            f"- **Judge prompts:** `{FINDING_MATCH_PROMPT_VERSION}`, "
            f"`{CITATION_CHECK_PROMPT_VERSION}`"
        ),
        "",
        (
            "| Mode | Recall | Sym Recall | Precision | Hidden Recall | Citation | Grounded | "
            "Verdict | Controls | Cov. Honesty | Reqs/Report | Followup Skipped | "
            "Verify Skipped | p50 (ms) | p95 (ms) |"
        ),
        (
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | "
            "---: | ---: | ---: | ---: |"
        ),
    ]

    for out in outputs:
        s = out.summary
        ctrl = f"{s.control_pass_count}/{s.control_total}"
        cov = f"{s.coverage_honest_count}/{s.coverage_honest_total}"
        reqs = f"{s.mean_llm_requests:.2f}" if s.mean_llm_requests is not None else "n/a"
        p50 = f"{s.latency_p50_ms:.1f}" if s.latency_p50_ms is not None else "-"
        p95 = f"{s.latency_p95_ms:.1f}" if s.latency_p95_ms is not None else "-"
        lines.append(
            f"| `{out.mode}` | {_fmt_metric(s.mean_finding_recall)} | "
            f"{_fmt_metric(s.mean_symbol_recall)} | "
            f"{_fmt_metric(s.mean_finding_precision)} | "
            f"{_fmt_metric(s.hidden_finding_recall)} | "
            f"{_fmt_metric(s.mean_citation_accuracy)} | "
            f"{_fmt_metric(s.mean_groundedness_rate)} | "
            f"{_fmt_metric(s.verdict_match_rate)} | "
            f"{ctrl} | {cov} | {reqs} | {s.followup_skipped_count} | "
            f"{s.verify_skipped_count} | {p50} | {p95} |"
        )
    lines.append("")
    return "\n".join(lines)


def run_report_comparison(
    cases: Sequence[EvalCase],
    *,
    dataset_label: str,
    case_loader: CaseLoader,
    llm: LLMClient,
    retriever: Retriever,
    chunk_store: ChunkStore | None = None,
    snapshot_dir: Path | None = None,
    split: SplitFilter = "all",
    top_k: int = 12,
    context_token_budget: int = 6000,
    max_llm_requests: int = 8,
    max_tokens: int = 24_000,
    max_wall_seconds: float = 120.0,
    model_name: str | None = None,
    limit: int | None = None,
    results_dir: Path = DEFAULT_RESULTS_DIR,
    report_out: Path | None = None,
    allow_test_rerun: bool = False,
    test_ledger_path: Path | None = None,
) -> tuple[list[ReportEvalOutput], Path]:
    """Run baseline-a, baseline-b, and agent on the exact same cases and write comparison table."""
    now = datetime.now(UTC)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    outputs: list[ReportEvalOutput] = []

    for mode in ("baseline-a", "baseline-b", "agent", "agent+signals"):
        mode_typed: ReportMode = mode
        out, _ = run_report_eval(
            cases,
            dataset_label=dataset_label,
            case_loader=case_loader,
            llm=llm,
            mode=mode_typed,
            retriever=retriever if mode_typed in ("baseline-b", "agent", "agent+signals") else None,
            chunk_store=chunk_store,
            snapshot_dir=snapshot_dir,
            split=split,
            top_k=top_k,
            context_token_budget=context_token_budget,
            max_llm_requests=max_llm_requests,
            max_tokens=max_tokens,
            max_wall_seconds=max_wall_seconds,
            model_name=model_name,
            limit=limit,
            out_path=results_dir / f"report_{mode_typed.replace('+', '_')}_{split}_{stamp}.json",
            allow_test_rerun=allow_test_rerun,
            test_ledger_path=test_ledger_path,
        )
        outputs.append(out)

    markdown = format_report_comparison_markdown(
        outputs,
        dataset_label=dataset_label,
        split=split,
        model_name=model_name,
    )
    target_md = report_out or (DEFAULT_REPORTS_DIR / f"agent_comparison_{split}.md")
    target_md.parent.mkdir(parents=True, exist_ok=True)
    target_md.write_text(markdown, encoding="utf-8")
    return outputs, target_md


def _fmt_metric(value: float | None) -> str:
    return f"{value:.3f}" if value is not None else "n/a"


def format_retrieval_table(output: RetrievalEvalOutput) -> str:
    lines = [
        f"Retrieval eval ({output.dataset}, split={output.split}) | k={output.summary.k}",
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
        (
            f"{'CASE ID':<24}  {'CAT':<13}  {'VERDICT':<15}  "
            f"{'RECALL':>6}  {'PREC':>6}  {'CITE':>6}  {'GRND':>6}"
        ),
        "-" * 88,
    ]
    for c in output.cases:
        verdict_col = f"{c.actual_verdict}/{c.expected_verdict}"
        lines.append(
            f"{c.case_id:<24}  {c.category:<13}  {verdict_col:<15}  "
            f"{_fmt_metric(c.finding_recall):>6}  "
            f"{_fmt_metric(c.finding_precision):>6}  "
            f"{_fmt_metric(c.citation_accuracy):>6}  "
            f"{_fmt_metric(c.groundedness_rate):>6}"
        )
    s = output.summary
    lines.append("-" * 88)
    lines.append(
        f"Cases: {s.total_cases} | "
        f"Recall: {_fmt_metric(s.mean_finding_recall)} | "
        f"Symbol recall: {_fmt_metric(s.mean_symbol_recall)} | "
        f"Precision: {_fmt_metric(s.mean_finding_precision)} | "
        f"Hidden recall: {_fmt_metric(s.hidden_finding_recall)} | "
        f"Citation: {_fmt_metric(s.mean_citation_accuracy)} | "
        f"Groundedness: {_fmt_metric(s.mean_groundedness_rate)} | "
        f"Verdict match: {_fmt_metric(s.verdict_match_rate)}"
    )
    lines.append(
        f"Controls: {s.control_pass_count}/{s.control_total} | "
        f"Coverage honesty: {s.coverage_honest_count}/{s.coverage_honest_total} | "
        f"Judge LLM calls: {s.total_judge_llm_calls}"
    )
    if s.mean_llm_requests is not None or s.latency_p50_ms is not None:
        reqs_s = f"{s.mean_llm_requests:.2f}" if s.mean_llm_requests is not None else "n/a"
        p50_s = f"{s.latency_p50_ms:.1f}ms" if s.latency_p50_ms is not None else "-"
        p95_s = f"{s.latency_p95_ms:.1f}ms" if s.latency_p95_ms is not None else "-"
        lines.append(
            f"Reqs/report: {reqs_s} | Followup skipped: {s.followup_skipped_count} | "
            f"Verify skipped: {s.verify_skipped_count} | Latency p50/p95: {p50_s}/{p95_s}"
        )
    if output.stopped_reason:
        lines.append(f"Stopped early: {output.stopped_reason} (rerun to resume from cache)")
    return "\n".join(lines)
