import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.agent.prompts import (
    CLASSIFY_PROMPT_VERSION,
    SYNTHESIZE_PROMPT_VERSION,
    VERIFY_PROMPT_VERSION,
)

ClockFn = Callable[[], float]
NodeStatus = Literal["ran", "skipped", "failed"]


class NodeTraceEntry(BaseModel):
    node: str
    status: NodeStatus
    reason: str | None = None
    llm_requests: int = Field(default=0, ge=0)
    tokens: int = Field(default=0, ge=0)
    elapsed_ms: float = Field(default=0.0, ge=0.0)


class NodeStreamEvent(BaseModel):
    """Concise per-node progress event safe for CLI output (no secrets or raw text)."""

    node: str
    status: NodeStatus
    requests_used: int = Field(default=0, ge=0)
    elapsed_s: float = Field(default=0.0, ge=0.0)


def format_stream_line(event: NodeStreamEvent) -> str:
    return (
        f"[agent] {event.node:<18} | status={event.status:<7} | "
        f"llm_reqs={event.requests_used} | elapsed={event.elapsed_s:.2f}s"
    )


class AgentRunTrace(BaseModel):
    thread_id: str | None = None
    stop_reason: str
    steps_used: int = Field(default=0, ge=0)
    total_requests: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    total_elapsed_ms: float = Field(default=0.0, ge=0.0)
    tool_calls_total: int = Field(default=0, ge=0)
    tool_errors_total: int = Field(default=0, ge=0)
    hypothetical_cost_usd: float | None = Field(default=None, ge=0.0)
    langfuse_trace_id: str | None = None
    requests_by_node: dict[str, int] = Field(default_factory=dict)
    nodes: list[NodeTraceEntry] = Field(default_factory=list)
    skipped_optional_nodes: list[str] = Field(default_factory=list)
    truncation_notes: list[str] = Field(default_factory=list)
    prompt_versions: dict[str, str] = Field(default_factory=dict)


def wrap_traced_node(
    node_name: str,
    fn: Callable[[Any], Awaitable[dict[str, Any]]],
    *,
    clock_fn: ClockFn = time.monotonic,
) -> Callable[[Any], Awaitable[dict[str, Any]]]:
    """Wrap an async LangGraph node to record compact per-node trace entries."""

    async def _traced(state_or_payload: Any) -> dict[str, Any]:
        t0 = clock_fn()
        update = await fn(state_or_payload)
        elapsed_ms = round(max(0.0, (clock_fn() - t0) * 1000.0), 2)

        label = node_name
        if node_name == "synthesize" and isinstance(state_or_payload, dict):
            if state_or_payload.get("revision_count", 0) >= 1:
                label = "revision"
        elif node_name == "collect" and isinstance(state_or_payload, dict):
            task = state_or_payload.get("task")
            src = getattr(task, "source", None)
            if src:
                label = f"collect:{src}"

        status: NodeStatus = "ran"
        reason: str | None = None
        if update.get("failure_reason"):
            status = "failed"
            reason = str(update["failure_reason"])
        elif update.get("stop_reason") in ("resolve_failed", "tag_mapping_failed"):
            status = "failed"
            reason = str(update["stop_reason"])
        elif node_name == "collect":
            outcomes = update.get("source_outcomes") or []
            if outcomes and not outcomes[0].ok:
                status = "failed"
                reason = f"{outcomes[0].error_code or 'error'}: {outcomes[0].error_message or ''}"

        entry = NodeTraceEntry(
            node=label,
            status=status,
            reason=reason.strip() if reason else None,
            llm_requests=int(update.get("requests_used", 0) or 0),
            tokens=int(update.get("tokens_used", 0) or 0),
            elapsed_ms=elapsed_ms,
        )
        existing = list(update.get("node_traces", []))
        existing.append(entry)
        update["node_traces"] = existing
        return update

    return _traced


def _skip_reason_for_optional(
    optional_node: str,
    state: dict[str, Any],
    stop_reason: str,
    ran_nodes: set[str],
) -> str:
    if stop_reason in ("resolve_failed", "tag_mapping_failed"):
        return stop_reason
    if state.get("failure_reason"):
        return f"stopped_due_to_failure:{stop_reason}"
    if stop_reason.startswith("budget_"):
        return stop_reason

    budgets = state.get("budgets")
    if optional_node == "followup":
        if budgets is not None and budgets.max_replan_loops == 0:
            return "replan_disabled"
        if budgets is not None and state.get("requests_used", 0) + 2 > budgets.max_llm_requests:
            return "budget_reserved_for_synthesize"
        if not state.get("findings"):
            return "no_findings_for_followup"
        return "no_qualifying_high_or_medium_symbols"

    if optional_node == "verify":
        if "synthesize" not in ran_nodes:
            return "synthesize_not_run"
        if not state.get("findings"):
            return "no_findings_to_verify"
        return "budget_exhausted"

    if optional_node == "revision":
        if "verify" not in ran_nodes:
            return "verify_not_run"
        if not state.get("unsupported_finding_ids"):
            return "all_citations_supported"
        return "budget_exhausted"

    return "not_needed"


def build_run_trace(
    state: dict[str, Any],
    *,
    stop_reason: str,
    total_elapsed_ms: float,
    thread_id: str | None = None,
    include_optional_llm_nodes: bool = True,
    steps_used: int | None = None,
    tool_calls_total: int = 0,
    tool_errors_total: int = 0,
    hypothetical_cost_usd: float | None = None,
    langfuse_trace_id: str | None = None,
) -> AgentRunTrace:
    """Assemble the final compact AgentRunTrace with explicit skipped optional nodes."""
    entries: list[NodeTraceEntry] = list(state.get("node_traces", []))
    ran_nodes = {e.node for e in entries}
    skipped_optional: list[str] = []

    if include_optional_llm_nodes:
        for opt in ("followup", "verify", "revision"):
            if opt not in ran_nodes:
                reason = _skip_reason_for_optional(opt, state, stop_reason, ran_nodes)
                entries.append(
                    NodeTraceEntry(
                        node=opt,
                        status="skipped",
                        reason=reason,
                    )
                )
                skipped_optional.append(opt)

    requests_by_node: dict[str, int] = {}
    for entry in entries:
        if entry.llm_requests > 0:
            requests_by_node[entry.node] = requests_by_node.get(entry.node, 0) + entry.llm_requests

    coverage = state.get("coverage")
    truncation_notes: list[str] = []
    if coverage is not None:
        for note in coverage.truncation_notes:
            if note not in truncation_notes:
                truncation_notes.append(note)
    for note in state.get("unclassified_notes", []):
        if note not in truncation_notes:
            truncation_notes.append(note)

    prompt_versions: dict[str, str] = (
        {
            "classify": CLASSIFY_PROMPT_VERSION,
            "synthesize": SYNTHESIZE_PROMPT_VERSION,
            "verify": VERIFY_PROMPT_VERSION,
        }
        if include_optional_llm_nodes
        else {}
    )

    resolved_steps = (
        max(0, int(steps_used)) if steps_used is not None else int(state.get("steps_used", 0) or 0)
    )
    if resolved_steps == 0 and entries:
        resolved_steps = sum(1 for e in entries if e.status != "skipped")

    return AgentRunTrace(
        thread_id=thread_id,
        stop_reason=stop_reason,
        steps_used=resolved_steps,
        total_requests=int(state.get("requests_used", 0) or 0),
        total_tokens=int(state.get("tokens_used", 0) or 0),
        total_elapsed_ms=round(max(0.0, total_elapsed_ms), 2),
        tool_calls_total=max(0, int(tool_calls_total)),
        tool_errors_total=max(0, int(tool_errors_total)),
        hypothetical_cost_usd=(
            round(max(0.0, float(hypothetical_cost_usd)), 8)
            if hypothetical_cost_usd is not None
            else None
        ),
        langfuse_trace_id=langfuse_trace_id,
        requests_by_node=requests_by_node,
        nodes=entries,
        skipped_optional_nodes=skipped_optional,
        truncation_notes=truncation_notes,
        prompt_versions=prompt_versions,
    )
