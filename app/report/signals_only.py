from __future__ import annotations

from collections.abc import Sequence

from app.guardrails.redaction import redact_report
from app.report.schema import (
    Coverage,
    Finding,
    LLMReportDraft,
    UpgradeReport,
    Verdict,
    enforce_coverage_rule,
)

SIGNALS_ONLY_NOT_ANALYZED_NOTE = (
    "Changelog, PR, and issue text were NOT analyzed "
    "(deterministic signals-only mode; no LLM synthesis ran)."
)


def build_signals_only_report(
    *,
    package: str,
    from_version: str,
    to_version: str,
    findings: Sequence[Finding],
    coverage: Coverage,
    summary_prefix: str | None = None,
    extra_not_found: Sequence[str] = (),
) -> UpgradeReport:
    """Build a deterministic signals-only report that never outputs 'low' and enforces coverage."""
    finding_list = list(findings)
    # Without LLM analysis of changelogs, PRs, and issues, zero or low-only findings cannot prove
    # an upgrade is safe; never output 'low'.
    if any(f.severity == "high" for f in finding_list):
        verdict: Verdict = "high"
    elif any(f.severity == "medium" for f in finding_list):
        verdict = "medium"
    else:
        verdict = "unknown"

    not_found: list[str] = [SIGNALS_ONLY_NOT_ANALYZED_NOTE]
    for item in extra_not_found:
        cleaned = item.strip()
        if cleaned and cleaned not in not_found:
            not_found.append(cleaned)

    prefix = (summary_prefix or "").strip()
    base_summary = (
        f"Deterministic signals found {len(finding_list)} finding(s) for "
        f"{package} {from_version} -> {to_version}. {SIGNALS_ONLY_NOT_ANALYZED_NOTE}"
    )
    summary = f"{prefix} {base_summary}".strip() if prefix else base_summary

    draft = LLMReportDraft(
        verdict=verdict,
        summary=summary,
        findings=finding_list,
        regressions=[],
        recommended_steps=[],
        not_found=not_found,
    )
    report = enforce_coverage_rule(
        draft,
        package=package,
        from_version=from_version,
        to_version=to_version,
        mode="signals-only",
        coverage=coverage,
    )
    return redact_report(report)
