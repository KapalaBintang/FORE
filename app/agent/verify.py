from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.agent.budgets import classify_llm_failure
from app.agent.context import estimate_messages_tokens, estimate_tokens_conservative
from app.agent.evidence_store import EvidenceStore
from app.agent.nodes import NodeFn, compute_state_coverage
from app.agent.prompts import VERIFY_PROMPT_VERSION, load_agent_prompt
from app.agent.state import AgentBudgets, AgentState
from app.agent.synthesize import derive_verdict_from_findings
from app.guardrails.untrusted import append_untrusted_data_instruction, wrap_untrusted_data
from app.llm.base import ChatMessage, LLMClient
from app.llm.exceptions import LLMError
from app.mcp_server.models import clip_text_to_tokens
from app.obs.tracing import get_current_tracer
from app.report.schema import Finding, compute_finding_counts


class CitationCheckDecision(BaseModel):
    finding_id: str
    supported: bool
    reason: str = ""


class CitationVerifyBatchOutput(BaseModel):
    results: list[CitationCheckDecision] = Field(default_factory=list)


MAX_VERIFY_EVIDENCE_ITEM_TOKENS = 1500

_VERIFY_SOURCE_PRIORITY: dict[str, int] = {
    "changelog": 0,
    "releases": 1,
    "pypi_metadata": 2,
    "prs": 3,
    "issues": 4,
    "compare": 5,
    "context": 6,
}


def _render_verification_prompt(
    findings: Sequence[Finding],
    *,
    evidence_store: EvidenceStore,
    max_tokens: int,
    max_item_tokens: int = MAX_VERIFY_EVIDENCE_ITEM_TOKENS,
) -> str:
    lines: list[str] = ["=== FINDINGS TO VERIFY ==="]
    for f in findings:
        syms = ", ".join(f.affected_symbols) or "none"
        lines.append(
            f"- {f.id} [{f.severity}/{f.category}] symbols={syms} "
            f"evidence_ids={f.evidence_ids}: {f.description}"
        )

    # Deduplicate cited evidence IDs across findings and prioritize changelog/releases first.
    unique_items = []
    seen_ids: set[str] = set()
    for f in findings:
        for ev_id in f.evidence_ids:
            if ev_id in seen_ids:
                continue
            seen_ids.add(ev_id)
            stored = evidence_store.get(ev_id)
            if stored is not None:
                unique_items.append(stored)

    unique_items.sort(key=lambda item: _VERIFY_SOURCE_PRIORITY.get(item.source_group, 7))

    findings_tokens = estimate_tokens_conservative("\n".join(lines))
    remaining_budget = max(400, max_tokens - findings_tokens - 40)

    evidence_lines: list[str] = []
    for idx, stored in enumerate(unique_items):
        items_left = len(unique_items) - idx
        raw_text = (stored.full_text or stored.snippet).strip()
        header = f"[evidence_id={stored.evidence_id}] ({stored.source_type}) {stored.url}"
        header_tokens = estimate_tokens_conservative(header) + 4
        # Give each unique cited item its full text up to max_item_tokens whenever total fits;
        # only clip when remaining unique items exceed the remaining prompt budget.
        raw_tokens = estimate_tokens_conservative(raw_text)
        fair_share = max(120, (remaining_budget - header_tokens * items_left) // max(1, items_left))
        item_cap = min(max_item_tokens, max(fair_share, remaining_budget - header_tokens))
        if raw_tokens <= min(max_item_tokens, max(0, remaining_budget - header_tokens)):
            body = raw_text
            used = header_tokens + raw_tokens
        else:
            clip_target = min(max_item_tokens, max(120, fair_share))
            if clip_target > item_cap > 0:
                clip_target = item_cap
            body, _ = clip_text_to_tokens(raw_text, max(80, clip_target))
            used = header_tokens + estimate_tokens_conservative(body)
        remaining_budget = max(0, remaining_budget - used)
        evidence_lines.append(f"{header}\n{body}\n")
    lines.append(
        "\n"
        + wrap_untrusted_data(
            "\n".join(evidence_lines).strip(),
            label="verify_evidence",
            source="github_pypi",
        )
    )
    return "\n".join(lines)


def make_verify_node(
    llm: LLMClient,
    evidence_store: EvidenceStore,
    *,
    temperature: float = 0.0,
) -> NodeFn:
    """Deterministically check evidence_id existence, then run ONE batched LLM citation check."""

    async def verify_node(state: AgentState) -> dict[str, Any]:
        budgets = state.get("budgets") or AgentBudgets()
        findings = list(state.get("findings", []))
        if not findings:
            return {
                "unsupported_finding_ids": [],
                "steps_used": 1,
            }

        # Step 1: Deterministic existence check for every cited evidence_id.
        checked: list[Finding] = []
        candidates_for_llm: list[Finding] = []
        unsupported_ids: list[str] = []

        for finding in findings:
            missing_ids = [
                ev_id for ev_id in finding.evidence_ids if not evidence_store.exists(ev_id)
            ]
            if not finding.evidence_ids or missing_ids:
                note = (
                    f"missing evidence_id(s): {', '.join(missing_ids)}"
                    if missing_ids
                    else "finding has no cited evidence_ids"
                )
                flagged = finding.model_copy(
                    update={
                        "unsupported": True,
                        "verification": "unsupported",
                        "verification_note": note,
                    }
                )
                checked.append(flagged)
                unsupported_ids.append(flagged.id)
            else:
                checked.append(finding)
                # Deterministic signal findings cite their own verified evidence; skip LLM check.
                if not finding.deterministic:
                    candidates_for_llm.append(finding)

        # Step 2: ONE batched LLM citation check for all findings with valid IDs (if budget allows).
        new_requests = 0
        new_tokens = 0
        stop_reason: str | None = None
        failure_reason: str | None = None
        requests_used = state.get("requests_used", 0)
        tokens_used = state.get("tokens_used", 0)

        if (
            candidates_for_llm
            and requests_used < budgets.max_llm_requests
            and tokens_used < budgets.max_tokens
        ):
            system_prompt = append_untrusted_data_instruction(
                load_agent_prompt(VERIFY_PROMPT_VERSION)
            )
            prompt_overhead = estimate_tokens_conservative(system_prompt) + 160
            content_budget = max(300, budgets.context_token_budget - prompt_overhead)
            user_prompt = _render_verification_prompt(
                candidates_for_llm,
                evidence_store=evidence_store,
                max_tokens=content_budget,
            )
            messages = [
                ChatMessage(role="system", content=system_prompt),
                ChatMessage(role="user", content=user_prompt),
            ]
            tracer = get_current_tracer()
            try:
                with tracer.generation_scope(
                    "llm:verify",
                    metadata={
                        "node": "verify",
                        "prompt_version": VERIFY_PROMPT_VERSION,
                        "findings_checked": len(candidates_for_llm),
                    },
                ) as scope:
                    response = llm.chat(
                        messages,
                        response_schema=CitationVerifyBatchOutput,
                        temperature=temperature,
                    )
                    if not scope.recorded:
                        tracer.record_generation(
                            model=response.model,
                            messages=[m.model_dump(exclude_none=True) for m in messages],
                            output_text=response.text,
                            prompt_tokens=response.usage.prompt_tokens,
                            completion_tokens=response.usage.completion_tokens,
                            requests_made=int(getattr(response, "requests_made", 1)),
                            latency_s=response.latency,
                            cache_hit=response.cache_hit,
                        )
                parsed = (
                    response.parsed
                    if isinstance(response.parsed, CitationVerifyBatchOutput)
                    else CitationVerifyBatchOutput.model_validate_json(response.text)
                )
            except LLMError as exc:
                stop_reason, msg, consumed = classify_llm_failure(exc)
                failure_reason = f"verify: {msg}"
                new_requests = consumed
            else:
                new_requests = max(1, int(getattr(response, "requests_made", 1)))
                new_tokens = response.usage.total_tokens or estimate_messages_tokens(messages)

                decisions_by_id = {d.finding_id: d for d in parsed.results}
                updated_checked: list[Finding] = []
                for finding in checked:
                    if finding.unsupported:
                        updated_checked.append(finding)
                        continue
                    decision = decisions_by_id.get(finding.id)
                    if decision is not None and not decision.supported:
                        flagged = finding.model_copy(
                            update={
                                "unsupported": True,
                                "verification": "unsupported",
                                "verification_note": decision.reason.strip()
                                or "citation does not support finding",
                            }
                        )
                        updated_checked.append(flagged)
                        if flagged.id not in unsupported_ids:
                            unsupported_ids.append(flagged.id)
                    else:
                        updated_checked.append(
                            finding.model_copy(update={"verification": "supported"})
                        )
                checked = updated_checked
        elif failure_reason is None:
            checked = [
                f if f.unsupported else f.model_copy(update={"verification": "supported"})
                for f in checked
            ]

        # Update report immediately so unsupported findings are flagged and excluded from verdict.
        report = state.get("report")
        if report is not None and unsupported_ids:
            coverage = state.get("coverage") or compute_state_coverage(state)
            recomputed_verdict = derive_verdict_from_findings(checked, coverage)
            not_found = list(report.not_found)
            for f in checked:
                if f.unsupported:
                    note = f"unsupported_finding:{f.id} ({f.verification_note or 'unverified'})"
                    if note not in not_found:
                        not_found.append(note)
            report = report.model_copy(
                update={
                    "verdict": recomputed_verdict,
                    "findings": checked,
                    "finding_counts": compute_finding_counts(checked),
                    "not_found": not_found,
                }
            )
        elif report is not None:
            report = report.model_copy(
                update={
                    "findings": checked,
                    "finding_counts": compute_finding_counts(checked),
                }
            )

        if report is not None and failure_reason is not None:
            not_found = list(report.not_found)
            note = f"verification_skipped:{stop_reason or 'llm_error'}"
            if note not in not_found:
                not_found.append(note)
            report = report.model_copy(
                update={
                    "summary": (
                        f"{report.summary} Note: citation verification did not complete "
                        f"({stop_reason})."
                    ).strip(),
                    "not_found": not_found,
                }
            )

        # Decide if we should trigger the single allowed revision round.
        revision_count = state.get("revision_count", 0)
        can_revise = (
            failure_reason is None
            and bool(unsupported_ids)
            and revision_count < 1
            and (requests_used + new_requests) < budgets.max_llm_requests
            and (tokens_used + new_tokens) < budgets.max_tokens
            and (state.get("steps_used", 0) + 2) <= budgets.max_steps
        )
        next_revision_count = revision_count + 1 if can_revise else revision_count

        update: dict[str, Any] = {
            "findings": checked,
            "unsupported_finding_ids": unsupported_ids,
            "revision_count": next_revision_count,
            "requests_used": new_requests,
            "tokens_used": new_tokens,
            "steps_used": 1,
        }
        if stop_reason is not None:
            update["stop_reason"] = stop_reason
        if failure_reason is not None:
            update["failure_reason"] = failure_reason
        if report is not None:
            update["report"] = report
        return update

    return verify_node


def route_after_verify(state: AgentState) -> Literal["synthesize", "finalize"]:
    if state.get("failure_reason"):
        return "finalize"
    if state.get("unsupported_finding_ids") and state.get("revision_count", 0) == 1:
        budgets = state.get("budgets") or AgentBudgets()
        if (
            state.get("requests_used", 0) < budgets.max_llm_requests
            and state.get("tokens_used", 0) < budgets.max_tokens
        ):
            return "synthesize"
    return "finalize"
