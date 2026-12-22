from collections.abc import Sequence
from typing import Any, Literal

from app.agent.budgets import classify_llm_failure
from app.agent.classify import (
    classify_evidence_batch,
    deduplicate_regressions,
    pack_evidence_batches,
    partition_bare_file_change_findings,
)
from app.agent.context import estimate_tokens_conservative
from app.agent.dedup import deduplicate_findings, normalize_symbol
from app.agent.evidence_store import EvidenceStore, StoredEvidence
from app.agent.gateway import ToolGateway
from app.agent.nodes import NodeFn, call_tool_with_retry, extract_evidence_from_tool
from app.agent.prompts import CLASSIFY_PROMPT_VERSION, load_agent_prompt
from app.agent.state import AgentBudgets, AgentState, EvidenceRecord, PlanSource
from app.llm.base import LLMClient
from app.llm.exceptions import LLMError
from app.report.schema import Finding


def build_followup_queries(
    findings: Sequence[Finding],
    *,
    max_symbols: int = 4,
    max_queries: int = 3,
) -> list[str]:
    """Deterministically build bounded follow-up queries from high/medium affected_symbols."""
    if max_symbols < 1 or max_queries < 1:
        return []

    ordered = [f for f in findings if f.severity == "high"] + [
        f for f in findings if f.severity == "medium"
    ]
    symbols: list[str] = []
    seen: set[str] = set()
    for finding in ordered:
        for raw_sym in finding.affected_symbols:
            norm = normalize_symbol(raw_sym)
            if not norm or norm in seen:
                continue
            seen.add(norm)
            symbols.append(raw_sym.strip().strip("`'\""))
            if len(symbols) >= max_symbols:
                break
        if len(symbols) >= max_symbols:
            break

    if not symbols:
        return []

    if len(symbols) <= max_queries:
        return symbols

    # Pack excess symbols into <= max_queries combined queries so nothing is dropped up to cap.
    queries = list(symbols[: max_queries - 1])
    queries.append(" ".join(symbols[max_queries - 1 :]))
    return queries[:max_queries]


def make_assess_node() -> NodeFn:
    """Decide deterministically whether to run one bounded symbol follow-up."""

    async def assess_node(state: AgentState) -> dict[str, Any]:
        budgets = state.get("budgets") or AgentBudgets()
        replan_count = state.get("replan_count", 0)
        requests_used = state.get("requests_used", 0)
        tokens_used = state.get("tokens_used", 0)
        steps_used = state.get("steps_used", 0)

        # Skip follow-up if replan cap reached or budget is too tight (reserve >=1 for synthesize).
        has_budget = (
            replan_count < budgets.max_replan_loops
            and requests_used + 2 <= budgets.max_llm_requests
            and tokens_used < budgets.max_tokens
            and steps_used + 3 <= budgets.max_steps
        )
        queries: list[str] = []
        if has_budget:
            queries = build_followup_queries(
                state.get("findings", []),
                max_symbols=budgets.max_followup_symbols,
                max_queries=budgets.max_followup_queries,
            )

        return {
            "followup_queries": queries,
            "steps_used": 1,
        }

    return assess_node


def route_after_assess(state: AgentState) -> Literal["followup", "synthesize"]:
    budgets = state.get("budgets") or AgentBudgets()
    if state.get("failure_reason"):
        return "synthesize"
    if state.get("replan_count", 0) >= budgets.max_replan_loops:
        return "synthesize"
    if state.get("followup_queries"):
        return "followup"
    return "synthesize"


def make_followup_node(
    gateway: ToolGateway,
    llm: LLMClient,
    evidence_store: EvidenceStore,
    *,
    temperature: float = 0.0,
) -> NodeFn:
    """Run targeted search_issues/search_prs/search_code_context and classify only NEW evidence."""

    async def followup_node(state: AgentState) -> dict[str, Any]:
        budgets = state.get("budgets") or AgentBudgets()
        queries = list(state.get("followup_queries", []))[: budgets.max_followup_queries]

        base_args: dict[str, Any] = {
            "package": state["package"],
            "from_version": state["from_version"],
            "to_version": state["to_version"],
        }
        if state.get("repo_override"):
            base_args["repo_override"] = state["repo_override"]

        new_records: list[EvidenceRecord] = []
        new_stored: list[StoredEvidence] = []

        followup_tools: tuple[tuple[PlanSource, str, dict[str, Any]], ...] = (
            ("issues", "search_issues", {"after_release_only": True, "limit": 8}),
            ("prs", "search_prs", {"limit": 8}),
            ("context", "search_code_context", {"limit": 6}),
        )

        for query in queries:
            for source, tool_name, extra in followup_tools:
                args = {**base_args, **extra, "query": query}
                if tool_name == "search_code_context":
                    args.pop("repo_override", None)
                result, _ = await call_tool_with_retry(gateway, tool_name, args)
                if not result.ok:
                    continue
                recs, stored_items = extract_evidence_from_tool(source, result.data)
                for rec, stored in zip(recs, stored_items, strict=True):
                    if evidence_store.put(stored):
                        new_stored.append(stored)
                        new_records.append(rec)

        findings = list(state.get("findings", []))
        large_file_changes = list(state.get("large_file_changes", []))
        regressions = list(state.get("regressions", []))
        new_requests = 0
        new_tokens = 0

        requests_used = state.get("requests_used", 0)
        tokens_used = state.get("tokens_used", 0)
        can_classify = (
            bool(new_stored)
            and requests_used + 2 <= budgets.max_llm_requests
            and tokens_used < budgets.max_tokens
        )

        stop_reason: str | None = None
        failure_reason: str | None = None

        if can_classify:
            system_prompt = load_agent_prompt(CLASSIFY_PROMPT_VERSION)
            prompt_overhead = estimate_tokens_conservative(system_prompt) + 180
            batch_budget = max(256, budgets.context_token_budget - prompt_overhead)
            batches, _ = pack_evidence_batches(
                new_stored,
                max_tokens=batch_budget,
                max_batches=1,
            )
            if batches:
                try:
                    extra_findings, extra_regs, reqs, toks = classify_evidence_batch(
                        llm,
                        batches[0],
                        package=state["package"],
                        from_version=state["from_version"],
                        to_version=state["to_version"],
                        group_label="followup",
                        evidence_store=evidence_store,
                        id_prefix="FUP",
                        start_index=len(findings) + 1,
                        temperature=temperature,
                    )
                except LLMError as exc:
                    stop_reason, msg, consumed = classify_llm_failure(exc)
                    failure_reason = f"followup: {msg}"
                    new_requests += consumed
                else:
                    new_requests += reqs
                    new_tokens += toks
                    filtered_extra, large_file_changes = partition_bare_file_change_findings(
                        extra_findings,
                        existing=large_file_changes,
                        evidence_store=evidence_store,
                    )
                    findings = deduplicate_findings([*findings, *filtered_extra])
                    regressions = deduplicate_regressions(
                        [*regressions, *extra_regs],
                        evidence_store=evidence_store,
                    )

        update: dict[str, Any] = {
            "evidence": new_records,
            "findings": findings,
            "large_file_changes": large_file_changes,
            "regressions": regressions,
            "followup_queries": [],
            "replan_count": state.get("replan_count", 0) + 1,
            "requests_used": new_requests,
            "tokens_used": new_tokens,
            "steps_used": 1,
        }
        if stop_reason is not None:
            update["stop_reason"] = stop_reason
        if failure_reason is not None:
            update["failure_reason"] = failure_reason
        return update

    return followup_node
