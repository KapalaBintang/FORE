import time
from collections.abc import Callable
from typing import Literal

from app.agent.state import AgentBudgets, AgentState
from app.llm.exceptions import (
    LLMError,
    LLMUnavailable,
    QuotaExceeded,
    StructuredOutputError,
)
from app.mcp_server.errors import sanitize_error_message

ClockFn = Callable[[], float]


def classify_llm_failure(exc: LLMError) -> tuple[str, str, int]:
    """Map an LLMError to (stop_reason, sanitized_message, requests_consumed)."""
    message = sanitize_error_message(str(exc))
    if isinstance(exc, QuotaExceeded):
        return "quota_exceeded", message, 0
    if isinstance(exc, LLMUnavailable):
        return "llm_unavailable", message, 1
    if isinstance(exc, StructuredOutputError):
        return "structured_output_error", message, max(1, int(getattr(exc, "requests_made", 2)))
    return "llm_error", message, 1


def check_budget_stop_reason(
    state: AgentState,
    *,
    now: float | None = None,
) -> str | None:
    """Return a stop_reason if any configured budget is exhausted, else None."""
    budgets = state.get("budgets") or AgentBudgets()
    started_at = state.get("started_at", 0.0)
    current = now if now is not None else time.monotonic()

    if started_at > 0.0 and (current - started_at) >= budgets.max_wall_seconds:
        return "budget_time_exhausted"
    if state.get("requests_used", 0) >= budgets.max_llm_requests:
        return "budget_requests_exhausted"
    if state.get("tokens_used", 0) >= budgets.max_tokens:
        return "budget_tokens_exhausted"
    if state.get("steps_used", 0) >= budgets.max_steps:
        return "budget_steps_exhausted"
    return None


def make_route_after_gather(
    clock_fn: ClockFn = time.monotonic,
) -> Callable[[AgentState], Literal["classify", "synthesize"]]:
    def _route(state: AgentState) -> Literal["classify", "synthesize"]:
        if state.get("failure_reason"):
            return "synthesize"
        if check_budget_stop_reason(state, now=clock_fn()) is not None:
            return "synthesize"
        return "classify"

    return _route


def make_route_after_classify() -> Callable[
    [AgentState], Literal["assess_regressions", "finalize"]
]:
    def _route(state: AgentState) -> Literal["assess_regressions", "finalize"]:
        if state.get("failure_reason"):
            return "finalize"
        return "assess_regressions"

    return _route


def make_route_after_assess(
    clock_fn: ClockFn = time.monotonic,
) -> Callable[[AgentState], Literal["followup", "synthesize"]]:
    def _route(state: AgentState) -> Literal["followup", "synthesize"]:
        if state.get("failure_reason"):
            return "synthesize"
        budgets = state.get("budgets") or AgentBudgets()
        if state.get("replan_count", 0) >= budgets.max_replan_loops:
            return "synthesize"
        if not state.get("followup_queries"):
            return "synthesize"
        if check_budget_stop_reason(state, now=clock_fn()) is not None:
            return "synthesize"
        # Skip optional follow-up if fewer than 2 requests remain (need follow-up + synth).
        if state.get("requests_used", 0) + 2 > budgets.max_llm_requests:
            return "synthesize"
        return "followup"

    return _route


def make_route_after_followup() -> Callable[[AgentState], Literal["synthesize", "finalize"]]:
    def _route(state: AgentState) -> Literal["synthesize", "finalize"]:
        if state.get("failure_reason"):
            return "finalize"
        return "synthesize"

    return _route


def make_route_after_synthesize(
    clock_fn: ClockFn = time.monotonic,
) -> Callable[[AgentState], Literal["verify", "finalize"]]:
    def _route(state: AgentState) -> Literal["verify", "finalize"]:
        if state.get("failure_reason"):
            return "finalize"
        if state.get("revision_count", 0) >= 1:
            return "finalize"
        if not state.get("findings"):
            return "finalize"
        if check_budget_stop_reason(state, now=clock_fn()) is not None:
            return "finalize"
        return "verify"

    return _route


def make_route_after_verify(
    clock_fn: ClockFn = time.monotonic,
) -> Callable[[AgentState], Literal["synthesize", "finalize"]]:
    def _route(state: AgentState) -> Literal["synthesize", "finalize"]:
        if state.get("failure_reason"):
            return "finalize"
        if (
            state.get("unsupported_finding_ids")
            and state.get("revision_count", 0) == 1
            and check_budget_stop_reason(state, now=clock_fn()) is None
        ):
            return "synthesize"
        return "finalize"

    return _route
