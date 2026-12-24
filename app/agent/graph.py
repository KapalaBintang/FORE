import re
import time
from collections.abc import Callable
from typing import Any, Literal

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from pydantic import BaseModel, Field

from app.agent.budgets import (
    ClockFn,
    check_budget_stop_reason,
    make_route_after_assess,
    make_route_after_classify,
    make_route_after_followup,
    make_route_after_gather,
    make_route_after_synthesize,
    make_route_after_verify,
)
from app.agent.checkpointer import make_thread_id
from app.agent.classify import make_assess_regressions_node, make_classify_node
from app.agent.dedup import validate_grouped_deterministic_findings
from app.agent.evidence_store import EvidenceStore
from app.agent.followup import make_assess_node, make_followup_node
from app.agent.gateway import ToolGateway
from app.agent.nodes import (
    NodeFn,
    compute_state_coverage,
    dispatch_collect,
    make_collect_node,
    make_gather_node,
    make_plan_node,
    make_resolve_node,
    make_stub_finalize_node,
    route_after_resolve,
)
from app.agent.signals_node import make_signals_node
from app.agent.state import AgentBudgets, AgentState, initial_agent_state
from app.agent.synthesize import build_deterministic_report, make_synthesize_node
from app.agent.trace import NodeStreamEvent, build_run_trace, wrap_traced_node
from app.agent.verify import make_verify_node
from app.guardrails.redaction import redact_report
from app.llm.base import LLMClient
from app.obs.tracing import ReportTracer, get_current_tracer
from app.report.schema import SignalsStatus, VerificationStatus, compute_finding_counts
from app.signals.api_diff import ground_llm_findings, ground_recommended_steps

_SUPPORTED_FINDING_RE = re.compile(r"\bsupported\s+finding\(s\)", re.IGNORECASE)
_SUPPORTED_BREAKING_RE = re.compile(r"\bsupported\s+breaking\s+findings\b", re.IGNORECASE)


class AgentDryRunPlan(BaseModel):
    mode: Literal["agent"] = "agent"
    package: str
    from_version: str
    to_version: str
    data_source: str
    context_budget: int
    max_llm_requests: int
    max_tokens: int
    max_wall_seconds: float = 120.0
    planned_sources: list[str] = Field(default_factory=list)
    estimated_requests_by_node: dict[str, str] = Field(default_factory=dict)
    estimated_total_requests: str


def plan_agent_dry_run(
    package: str,
    from_version: str,
    to_version: str,
    *,
    data_source: str = "db",
    budgets: AgentBudgets | None = None,
) -> AgentDryRunPlan:
    """Return the deterministic agent plan and per-node LLM request estimate (zero LLM calls)."""
    resolved = budgets or AgentBudgets()
    typical_hi = min(resolved.max_llm_requests, 7)
    typical_lo = min(resolved.max_llm_requests, 3)
    return AgentDryRunPlan(
        package=package,
        from_version=from_version,
        to_version=to_version,
        data_source=data_source,
        context_budget=resolved.context_token_budget,
        max_llm_requests=resolved.max_llm_requests,
        max_tokens=resolved.max_tokens,
        max_wall_seconds=resolved.max_wall_seconds,
        planned_sources=["releases", "changelog", "compare", "prs", "issues"],
        estimated_requests_by_node={
            "resolve": "0",
            "plan": "0 (deterministic)",
            "collect": "0 (5 parallel tool calls with pagination)",
            "gather": "0",
            "classify": (
                f"1-4 (1 per populated group, max {resolved.max_batches_per_group} batches/group)"
            ),
            "assess_regressions": "0",
            "assess": "0",
            "followup": "0-1 (optional, new symbol evidence only)",
            "synthesize": "1 (findings only)",
            "verify": "0-1 (optional batched citation check)",
            "revision": "0-1 (optional, at most 1 if verification fails)",
            "finalize": "0",
        },
        estimated_total_requests=(
            f"{typical_lo}-{typical_hi} typical (hard cap: {resolved.max_llm_requests})"
        ),
    )


def make_finalize_node(clock_fn: ClockFn = time.monotonic) -> NodeFn:
    """Attach final stop_reason and ensure a valid UpgradeReport is always returned."""

    async def finalize_node(state: AgentState) -> dict[str, Any]:
        coverage = state.get("coverage") or compute_state_coverage(state)
        budget_reason = check_budget_stop_reason(state, now=clock_fn())
        stop_reason = state.get("stop_reason")
        if stop_reason is None:
            if budget_reason is not None:
                stop_reason = budget_reason
            elif state.get("unsupported_finding_ids"):
                stop_reason = "completed_with_unsupported_findings"
            else:
                stop_reason = "completed"

        report = state.get("report")
        if report is None:
            caveat_parts: list[str] = []
            resolved = state.get("resolved")
            if stop_reason == "resolve_failed":
                detail = (
                    resolved.error_message
                    if resolved and resolved.error_message
                    else "package resolution failed"
                )
                caveat_parts.append(f"Unable to resolve package metadata ({detail}).")
            elif stop_reason == "tag_mapping_failed":
                detail = (
                    "; ".join(resolved.notes) if resolved and resolved.notes else "unmapped tags"
                )
                caveat_parts.append(f"Tag mapping failed ({detail}).")
            elif state.get("failure_reason"):
                caveat_parts.append(f"Partial report due to error: {state['failure_reason']}.")
            elif budget_reason is not None:
                caveat_parts.append(f"Partial report: stopped early ({budget_reason}).")
            report = build_deterministic_report(
                state,
                caveat=" ".join(caveat_parts) or None,
                mode="agent",
            )
            # Incomplete classification must never claim verdict='low'.
            if state.get("failure_reason") and report.verdict == "low":
                report = report.model_copy(update={"verdict": "unknown"})

        checked_findings, consistency_violations = validate_grouped_deterministic_findings(
            report.findings
        )
        if consistency_violations:
            stop_reason = "consistency_error"

        started_at = state.get("started_at", 0.0)
        total_elapsed_ms = max(0.0, (clock_fn() - started_at) * 1000.0) if started_at > 0.0 else 0.0
        active_tracer = get_current_tracer()
        trace = build_run_trace(
            dict(state),
            stop_reason=stop_reason,
            total_elapsed_ms=total_elapsed_ms,
            thread_id=state.get("thread_id"),
            include_optional_llm_nodes=True,
            steps_used=int(state.get("steps_used", 0) or 0) + 1,
            tool_calls_total=active_tracer.stats.tool_calls_total,
            tool_errors_total=active_tracer.stats.tool_errors_total,
            hypothetical_cost_usd=active_tracer.stats.hypothetical_cost_usd_total,
            langfuse_trace_id=active_tracer.trace_id,
        )

        verify_entry = next((e for e in trace.nodes if e.node == "verify"), None)
        summary = report.summary
        if consistency_violations:
            err_banner = (
                "ERROR: Report build failed deterministic finding consistency check "
                f"({len(consistency_violations)} violation(s))."
            )
            if "consistency check" not in summary.lower():
                summary = f"{err_banner}\n{summary}".strip()
        if budget_reason is not None:
            if budget_reason not in summary:
                summary = f"{summary} Stop reason: {budget_reason}.".strip()
            if (
                trace.skipped_optional_nodes
                and "optional steps were skipped" not in summary.lower()
            ):
                skipped_names = ", ".join(trace.skipped_optional_nodes)
                summary = f"{summary} Optional steps were skipped: {skipped_names}.".strip()
        if verify_entry is not None and verify_entry.status == "ran":
            verification: VerificationStatus = "ran"
            verification_reason: str | None = None
        else:
            verification = "skipped"
            verification_reason = (
                verify_entry.reason
                if verify_entry is not None and verify_entry.reason
                else (budget_reason or stop_reason)
            )
            summary = _SUPPORTED_FINDING_RE.sub("finding(s)", summary)
            summary = _SUPPORTED_BREAKING_RE.sub("breaking findings", summary)
            unverified_count = sum(1 for f in report.findings if not f.unsupported)
            if "citation verification was skipped" not in summary.lower():
                if unverified_count > 0:
                    note = (
                        f"Citation verification was skipped ({verification_reason}); "
                        f"{unverified_count} finding(s) are unverified."
                    )
                else:
                    note = f"Citation verification was skipped ({verification_reason})."
                summary = f"{summary} {note}".strip()

        signals_unavailable_reason = state.get("signals_unavailable_reason")
        if signals_unavailable_reason:
            signals_status: SignalsStatus = "unavailable"
            warn_line = (
                f"WARNING: Deterministic signals were unavailable ({signals_unavailable_reason}); "
                "AST public API diff and PyPI metadata checks did not run."
            )
            if "deterministic signals were unavailable" not in summary.lower():
                summary = f"{warn_line}\n{summary}".strip()
        elif not state.get("signals_enabled", True):
            signals_status = "disabled"
        else:
            signals_status = "ok"

        public_syms = state.get("public_api_symbols", [])
        public_params = state.get("public_api_params", {})
        uncaptured_syms = state.get("uncaptured_api_symbols", [])

        grounded_findings = ground_llm_findings(
            checked_findings,
            package=state["package"],
            public_symbols=public_syms,
            symbol_params=public_params,
            uncaptured_symbols=uncaptured_syms,
        )
        grounded_steps, step_grounding = ground_recommended_steps(
            report.recommended_steps,
            package=state["package"],
            public_symbols=public_syms,
            symbol_params=public_params,
            uncaptured_symbols=uncaptured_syms,
        )
        tagged_findings = [
            f.model_copy(
                update={
                    "verification": (
                        "unsupported"
                        if f.unsupported
                        else ("supported" if verification == "ran" else "unverified")
                    )
                }
            )
            for f in grounded_findings
        ]
        # Order supported/unverified findings before unsupported ones (never delete them).
        ordered_findings = sorted(
            tagged_findings,
            key=lambda f: 1 if f.unsupported else 0,
        )
        not_found = list(report.not_found)
        for violation in consistency_violations:
            entry = f"consistency_error:{violation}"
            if entry not in not_found:
                not_found.append(entry)
        report = redact_report(
            report.model_copy(
                update={
                    "summary": summary,
                    "verification": verification,
                    "verification_reason": verification_reason,
                    "signals_status": signals_status,
                    "signals_unavailable_reason": signals_unavailable_reason,
                    "findings": ordered_findings,
                    "finding_counts": compute_finding_counts(ordered_findings),
                    "recommended_steps": grounded_steps,
                    "step_grounding": step_grounding,
                    "not_found": not_found,
                    "run_trace": trace.model_dump(mode="json"),
                }
            )
        )
        active_tracer.finish_report(
            verdict=report.verdict,
            stop_reason=stop_reason,
            findings_count=report.finding_counts.total,
            deterministic_findings=report.finding_counts.deterministic,
            llm_findings=report.finding_counts.llm,
            total_requests=trace.total_requests,
            total_tokens=trace.total_tokens,
            total_elapsed_ms=trace.total_elapsed_ms,
            metadata={
                "verification": report.verification,
                "signals_status": report.signals_status,
                "skipped_optional_nodes": trace.skipped_optional_nodes,
                "prompt_versions": trace.prompt_versions,
            },
        )

        return {
            "coverage": coverage,
            "stop_reason": stop_reason,
            "trace": trace,
            "report": report,
            "steps_used": 1,
        }

    return finalize_node


def build_agent_graph(
    gateway: ToolGateway,
    *,
    llm: LLMClient | None = None,
    evidence_store: EvidenceStore | None = None,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    clock_fn: ClockFn = time.monotonic,
    temperature: float = 0.0,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Build the explicit LangGraph StateGraph for evidence collection and reporting."""
    store = evidence_store if evidence_store is not None else EvidenceStore()
    builder: StateGraph[AgentState] = StateGraph(AgentState)

    builder.add_node(
        "resolve",
        wrap_traced_node(
            "resolve", make_resolve_node(gateway, evidence_store=store), clock_fn=clock_fn
        ),
    )
    builder.add_node("plan", wrap_traced_node("plan", make_plan_node(), clock_fn=clock_fn))
    builder.add_node(
        "collect",
        wrap_traced_node(
            "collect", make_collect_node(gateway, evidence_store=store), clock_fn=clock_fn
        ),
    )
    builder.add_node("gather", wrap_traced_node("gather", make_gather_node(), clock_fn=clock_fn))

    builder.add_edge(START, "resolve")
    builder.add_conditional_edges(
        "resolve",
        route_after_resolve,
        {"plan": "plan", "finalize": "finalize"},
    )
    builder.add_conditional_edges("plan", dispatch_collect, ["collect"])
    builder.add_edge("collect", "gather")

    if llm is None:
        builder.add_node(
            "finalize",
            wrap_traced_node("finalize", make_stub_finalize_node(), clock_fn=clock_fn),
        )
        builder.add_edge("gather", "finalize")
        builder.add_edge("finalize", END)
        return builder.compile(checkpointer=checkpointer)

    builder.add_node(
        "signals",
        wrap_traced_node("signals", make_signals_node(gateway, store), clock_fn=clock_fn),
    )
    builder.add_node(
        "classify",
        wrap_traced_node(
            "classify",
            make_classify_node(llm, store, temperature=temperature),
            clock_fn=clock_fn,
        ),
    )
    builder.add_node(
        "assess_regressions",
        wrap_traced_node(
            "assess_regressions",
            make_assess_regressions_node(store),
            clock_fn=clock_fn,
        ),
    )
    builder.add_node("assess", wrap_traced_node("assess", make_assess_node(), clock_fn=clock_fn))
    builder.add_node(
        "followup",
        wrap_traced_node(
            "followup",
            make_followup_node(gateway, llm, store, temperature=temperature),
            clock_fn=clock_fn,
        ),
    )
    builder.add_node(
        "synthesize",
        wrap_traced_node(
            "synthesize",
            make_synthesize_node(llm, temperature=temperature, clock_fn=clock_fn),
            clock_fn=clock_fn,
        ),
    )
    builder.add_node(
        "verify",
        wrap_traced_node(
            "verify",
            make_verify_node(llm, store, temperature=temperature),
            clock_fn=clock_fn,
        ),
    )
    builder.add_node("finalize", make_finalize_node(clock_fn))

    builder.add_edge("gather", "signals")
    builder.add_conditional_edges(
        "signals",
        make_route_after_gather(clock_fn),
        {"classify": "classify", "synthesize": "synthesize"},
    )
    builder.add_conditional_edges(
        "classify",
        make_route_after_classify(),
        {"assess_regressions": "assess_regressions", "finalize": "finalize"},
    )
    builder.add_edge("assess_regressions", "assess")
    builder.add_conditional_edges(
        "assess",
        make_route_after_assess(clock_fn),
        {"followup": "followup", "synthesize": "synthesize"},
    )
    builder.add_conditional_edges(
        "followup",
        make_route_after_followup(),
        {"synthesize": "synthesize", "finalize": "finalize"},
    )
    builder.add_conditional_edges(
        "synthesize",
        make_route_after_synthesize(clock_fn),
        {"verify": "verify", "finalize": "finalize"},
    )
    builder.add_conditional_edges(
        "verify",
        make_route_after_verify(clock_fn),
        {"synthesize": "synthesize", "finalize": "finalize"},
    )
    builder.add_edge("finalize", END)

    return builder.compile(checkpointer=checkpointer)


def build_run_config(
    *,
    recursion_limit: int,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    thread_id: str | None = None,
    callbacks: list[Any] | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    config: dict[str, Any] = {"recursion_limit": recursion_limit}
    if checkpointer is not None:
        config["configurable"] = {"thread_id": thread_id or make_thread_id("run", "0", "0")}
    if callbacks:
        config["callbacks"] = list(callbacks)
    if metadata:
        config["metadata"] = dict(metadata)
    return config


async def run_agent_graph(
    gateway: ToolGateway,
    *,
    package: str,
    from_version: str,
    to_version: str,
    llm: LLMClient | None = None,
    repo_override: str | None = None,
    signals_enabled: bool = True,
    budgets: AgentBudgets | None = None,
    evidence_store: EvidenceStore | None = None,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    thread_id: str | None = None,
    recursion_limit: int | None = None,
    clock_fn: ClockFn = time.monotonic,
    temperature: float = 0.0,
    on_node_event: Callable[[NodeStreamEvent], None] | None = None,
    tracer: ReportTracer | None = None,
) -> AgentState:
    resolved_budgets = budgets or AgentBudgets()
    limit = (
        recursion_limit if recursion_limit is not None else max(25, resolved_budgets.max_steps + 10)
    )
    compiled = build_agent_graph(
        gateway,
        llm=llm,
        evidence_store=evidence_store,
        checkpointer=checkpointer,
        clock_fn=clock_fn,
        temperature=temperature,
    )
    resolved_tid = thread_id or make_thread_id(package, from_version, to_version)
    started_at = clock_fn()
    init = initial_agent_state(
        package,
        from_version,
        to_version,
        repo_override=repo_override,
        signals_enabled=signals_enabled,
        budgets=resolved_budgets,
        started_at=started_at,
        thread_id=resolved_tid,
    )
    active_tracer = tracer if tracer is not None else get_current_tracer()
    mode_label = "agent+signals" if signals_enabled else "agent"

    with active_tracer.report_trace(
        package=package,
        from_version=from_version,
        to_version=to_version,
        mode=mode_label,
        thread_id=resolved_tid,
        metadata={
            "max_llm_requests": resolved_budgets.max_llm_requests,
            "max_tokens": resolved_budgets.max_tokens,
            "max_wall_seconds": resolved_budgets.max_wall_seconds,
            "signals_enabled": signals_enabled,
        },
    ):
        callbacks = active_tracer.get_langchain_callbacks()
        config = build_run_config(
            recursion_limit=limit,
            checkpointer=checkpointer,
            thread_id=resolved_tid,
            callbacks=callbacks or None,
        )

        if on_node_event is None:
            result = await compiled.ainvoke(init, config=config)
            return result  # type: ignore[return-value]

        cumulative_reqs = 0
        final_state: AgentState = init
        async for mode, chunk in compiled.astream(
            init,
            config=config,
            stream_mode=["updates", "values"],
        ):
            if mode == "values" and isinstance(chunk, dict):
                final_state = chunk  # type: ignore[assignment]
                cumulative_reqs = int(chunk.get("requests_used", cumulative_reqs) or 0)
            elif mode == "updates" and isinstance(chunk, dict):
                for node_name, delta in chunk.items():
                    if not isinstance(delta, dict):
                        continue
                    delta_reqs = int(delta.get("requests_used", 0) or 0)
                    cumulative_reqs += delta_reqs
                    traces = delta.get("node_traces") or []
                    if traces:
                        entry = traces[-1]
                        label = entry.node
                        status = entry.status
                    else:
                        label = node_name
                        status = "failed" if delta.get("failure_reason") else "ran"
                    event = NodeStreamEvent(
                        node=label,
                        status=status,
                        requests_used=cumulative_reqs,
                        elapsed_s=round(max(0.0, clock_fn() - started_at), 2),
                    )
                    on_node_event(event)

        return final_state
