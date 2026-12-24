import time
from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel, Field

from app.agent.budgets import ClockFn, check_budget_stop_reason, classify_llm_failure
from app.agent.context import estimate_messages_tokens
from app.agent.nodes import NodeFn, compute_state_coverage
from app.agent.prompts import SYNTHESIZE_PROMPT_VERSION, load_agent_prompt
from app.agent.state import AgentState
from app.guardrails.untrusted import append_untrusted_data_instruction, wrap_untrusted_data
from app.llm.base import ChatMessage, LLMClient
from app.llm.exceptions import LLMError
from app.obs.tracing import get_current_tracer
from app.report.schema import (
    Coverage,
    Finding,
    LLMReportDraft,
    Regression,
    UpgradeReport,
    Verdict,
    enforce_coverage_rule,
)


class SynthesisDraft(BaseModel):
    verdict: Verdict
    summary: str
    recommended_steps: list[str] = Field(default_factory=list)
    not_found: list[str] = Field(default_factory=list)


def derive_verdict_from_findings(
    findings: Sequence[Finding],
    coverage: Coverage,
) -> Verdict:
    """Deterministically derive verdict from supported findings and coverage."""
    if coverage.is_low_coverage:
        return "unknown"
    supported = [f for f in findings if not f.unsupported]
    if any(f.severity == "high" for f in supported):
        return "high"
    if any(f.severity == "medium" for f in supported):
        return "medium"
    if not supported:
        return "low"
    return "low"


def _render_findings_only_prompt(
    *,
    package: str,
    from_version: str,
    to_version: str,
    supported_findings: Sequence[Finding],
    unsupported_findings: Sequence[Finding],
    regressions: Sequence[Regression],
    coverage: Coverage,
    public_symbols: Sequence[str] = (),
    public_params: dict[str, list[str]] | None = None,
) -> str:
    lines = [
        f"Package: {package}",
        f"Upgrade: {from_version} -> {to_version}",
        f"Coverage low: {coverage.is_low_coverage}",
        f"Sources found: {', '.join(coverage.sources_found) or 'none'}",
        f"Sources missing: {', '.join(coverage.sources_missing) or 'none'}",
    ]
    if coverage.low_coverage_reason:
        lines.append(f"Low coverage reason: {coverage.low_coverage_reason}")
    if coverage.truncation_notes:
        lines.append("Truncation notes: " + "; ".join(coverage.truncation_notes))

    untrusted_lines: list[str] = ["=== VERIFIED FINDINGS ==="]
    if not supported_findings:
        untrusted_lines.append("(None)")
    else:
        for f in supported_findings:
            syms = ", ".join(f.affected_symbols) or "none"
            ids = ", ".join(f.evidence_ids) or "none"
            untrusted_lines.append(
                f"- [{f.severity.upper()}] {f.id} ({f.category}, confidence={f.confidence}, "
                f"symbols={syms}, evidence_ids={ids}): {f.description}"
            )

    if unsupported_findings:
        untrusted_lines.append("\n=== FLAGGED UNSUPPORTED FINDINGS (EXCLUDED FROM VERDICT) ===")
        for f in unsupported_findings:
            reason = f.verification_note or "citation check failed"
            untrusted_lines.append(f"- {f.id}: {f.description} [excluded: {reason}]")

    untrusted_lines.append("\n=== POST-RELEASE REGRESSIONS ===")
    if not regressions:
        untrusted_lines.append("(None)")
    else:
        for reg in regressions:
            untrusted_lines.append(f"- [status={reg.status}] {reg.summary} ({reg.url})")

    lines.append(
        "\n"
        + wrap_untrusted_data(
            "\n".join(untrusted_lines),
            label="classified_findings_and_regressions",
            source="github_pypi",
        )
    )

    if public_symbols:
        # Include a compact, relevant subset of known public symbols/parameters to ground steps.
        mentioned = {s.lower() for f in supported_findings for s in f.affected_symbols}
        relevant: list[str] = []
        params_map = public_params or {}
        for sym in public_symbols:
            if (
                sym.lower() in mentioned
                or any(
                    sym.lower().startswith(m.split(".")[0] + ".") and m.startswith(sym.lower())
                    for m in mentioned
                )
                or sym in params_map
            ):
                p_list = params_map.get(sym, [])
                entry = f"{sym}({', '.join(p_list)})" if p_list else sym
                if entry not in relevant:
                    relevant.append(entry)
            if len(relevant) >= 40:
                break
        if relevant:
            lines.append("\n=== PROVIDED PUBLIC SYMBOLS/PARAMETERS ===")
            for entry in relevant:
                lines.append(f"- {entry}")

    return "\n".join(lines)


def _apply_signals_cap_caveat(summary: str, coverage: Coverage) -> str:
    cap_notes = [
        note
        for note in coverage.truncation_notes
        if note.startswith(("Deterministic signals capped:", "Deterministic signals incomplete:"))
    ]
    if not cap_notes:
        return summary
    clean = summary.strip()
    for note in cap_notes:
        if note not in clean:
            clean = f"{clean} {note}".strip() if clean else note
    return clean


def build_deterministic_report(
    state: AgentState,
    *,
    caveat: str | None = None,
    mode: str = "agent",
    verification_ran: bool = False,
    verification_reason: str | None = None,
) -> UpgradeReport:
    """Build a deterministic report from findings + coverage without calling the LLM."""
    coverage = state.get("coverage") or compute_state_coverage(state)
    findings = list(state.get("findings", []))
    regressions = list(state.get("regressions", []))
    supported = [f for f in findings if not f.unsupported]
    unsupported = [f for f in findings if f.unsupported]

    verdict = derive_verdict_from_findings(findings, coverage)
    parts: list[str] = []
    if caveat:
        parts.append(caveat.strip())
    if supported:
        if verification_ran:
            parts.append(
                f"Identified {len(supported)} supported finding(s) for "
                f"{state['package']} {state['from_version']} -> {state['to_version']}."
            )
        else:
            parts.append(
                f"Identified {len(supported)} finding(s) for "
                f"{state['package']} {state['from_version']} -> {state['to_version']}."
            )
    else:
        if verification_ran:
            parts.append(
                f"No supported breaking findings identified for "
                f"{state['package']} {state['from_version']} -> {state['to_version']}."
            )
        else:
            parts.append(
                f"No breaking findings identified for "
                f"{state['package']} {state['from_version']} -> {state['to_version']}."
            )
    if unsupported:
        parts.append(
            f"{len(unsupported)} finding(s) failed citation verification and were excluded "
            "from the verdict."
        )
    if not verification_ran and verification_reason:
        if supported:
            parts.append(
                f"Citation verification was skipped ({verification_reason}); "
                f"{len(supported)} finding(s) are unverified."
            )
        else:
            parts.append(f"Citation verification was skipped ({verification_reason}).")

    not_found = list(coverage.sources_missing)
    for f in unsupported:
        note = f"unsupported_finding:{f.id} ({f.verification_note or 'unverified citation'})"
        if note not in not_found:
            not_found.append(note)

    draft = LLMReportDraft(
        verdict=verdict,
        summary=_apply_signals_cap_caveat(" ".join(parts).strip(), coverage),
        findings=findings,
        regressions=regressions,
        recommended_steps=(
            [f"Review {f.id} ({f.category}): {f.description}" for f in supported[:5]]
            or ["Review cited release notes and run your test suite before upgrading."]
        ),
        not_found=not_found,
    )
    return enforce_coverage_rule(
        draft,
        package=state["package"],
        from_version=state["from_version"],
        to_version=state["to_version"],
        mode=mode,
        coverage=coverage,
        large_file_changes=list(state.get("large_file_changes", [])),
    )


def make_synthesize_node(
    llm: LLMClient,
    *,
    temperature: float = 0.0,
    clock_fn: ClockFn = time.monotonic,
) -> NodeFn:
    """Write summary, verdict, and recommended steps from findings only, enforcing coverage."""

    async def synthesize_node(state: AgentState) -> dict[str, Any]:
        coverage = state.get("coverage") or compute_state_coverage(state)
        findings = list(state.get("findings", []))
        regressions = list(state.get("regressions", []))
        supported = [f for f in findings if not f.unsupported]
        unsupported = [f for f in findings if f.unsupported]

        # If any budget is exhausted, synthesize deterministically with a caveat.
        budget_reason = check_budget_stop_reason(state, now=clock_fn())
        if budget_reason is not None:
            caveat = (
                "Synthesized deterministically with partial budget because the LLM budget was "
                f"exhausted before synthesis ({budget_reason})."
            )
            report = build_deterministic_report(state, caveat=caveat, mode="agent")
            return {
                "report": report,
                "steps_used": 1,
            }

        system_prompt = append_untrusted_data_instruction(
            load_agent_prompt(SYNTHESIZE_PROMPT_VERSION)
        )
        user_prompt = _render_findings_only_prompt(
            package=state["package"],
            from_version=state["from_version"],
            to_version=state["to_version"],
            supported_findings=supported,
            unsupported_findings=unsupported,
            regressions=regressions,
            coverage=coverage,
            public_symbols=state.get("public_api_symbols", []),
            public_params=state.get("public_api_params", {}),
        )
        messages = [
            ChatMessage(role="system", content=system_prompt),
            ChatMessage(role="user", content=user_prompt),
        ]
        is_revision = state.get("revision_count", 0) >= 1
        gen_name = "llm:revision" if is_revision else "llm:synthesize"
        tracer = get_current_tracer()
        try:
            with tracer.generation_scope(
                gen_name,
                metadata={
                    "node": "revision" if is_revision else "synthesize",
                    "prompt_version": SYNTHESIZE_PROMPT_VERSION,
                    "is_final_report_prompt": True,
                },
            ) as scope:
                response = llm.chat(
                    messages,
                    response_schema=SynthesisDraft,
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
                if isinstance(response.parsed, SynthesisDraft)
                else SynthesisDraft.model_validate_json(response.text)
            )
        except LLMError as exc:
            stop_reason, msg, consumed = classify_llm_failure(exc)
            caveat = f"Partial report: synthesis failed ({stop_reason}: {msg})."
            report = build_deterministic_report(state, caveat=caveat, mode="agent")
            return {
                "report": report,
                "stop_reason": stop_reason,
                "failure_reason": f"synthesize: {msg}",
                "requests_used": consumed,
                "steps_used": 1,
            }
        reqs = max(1, int(getattr(response, "requests_made", 1)))
        toks = response.usage.total_tokens or estimate_messages_tokens(messages)

        # Never allow verdict "low" when supported high/medium findings exist.
        proposed_verdict = parsed.verdict
        derived = derive_verdict_from_findings(findings, coverage)
        if proposed_verdict == "low" and derived in ("medium", "high"):
            proposed_verdict = derived

        not_found = list(parsed.not_found)
        for missing in coverage.sources_missing:
            if missing not in not_found:
                not_found.append(missing)
        for f in unsupported:
            note = f"unsupported_finding:{f.id} ({f.verification_note or 'unverified citation'})"
            if note not in not_found:
                not_found.append(note)

        draft = LLMReportDraft(
            verdict=proposed_verdict,
            summary=_apply_signals_cap_caveat(parsed.summary, coverage),
            findings=findings,
            regressions=regressions,
            recommended_steps=parsed.recommended_steps,
            not_found=not_found,
        )
        report = enforce_coverage_rule(
            draft,
            package=state["package"],
            from_version=state["from_version"],
            to_version=state["to_version"],
            mode="agent",
            coverage=coverage,
            large_file_changes=list(state.get("large_file_changes", [])),
        )
        return {
            "report": report,
            "requests_used": reqs,
            "tokens_used": toks,
            "steps_used": 1,
        }

    return synthesize_node
