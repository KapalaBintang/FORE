from app.report.schema import UpgradeReport

_SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}


def render_report_markdown(report: UpgradeReport) -> str:
    title = (
        f"# Upgrade Risk Report: `{report.package}` "
        f"`{report.from_version}` -> `{report.to_version}`"
    )
    lines: list[str] = [
        title,
        "",
        f"**Verdict:** `{report.verdict}` (mode: `{report.mode}`)",
        "",
        report.summary,
        "",
        "## Findings",
    ]

    if not report.findings:
        lines.append("- None reported.")
    else:
        ordered = sorted(
            report.findings,
            key=lambda f: (_SEVERITY_RANK.get(f.severity, 3), f.id),
        )
        for finding in ordered:
            symbols = (
                f" | symbols: {', '.join(f'`{s}`' for s in finding.affected_symbols)}"
                if finding.affected_symbols
                else ""
            )
            lines.append(
                f"- **[{finding.severity.upper()}] {finding.category}** (`{finding.id}`, "
                f"confidence: {finding.confidence}{symbols}): {finding.description}"
            )
            if finding.evidence:
                links = ", ".join(finding.evidence)
                lines.append(f"  - Evidence: {links}")

    lines.extend(["", "## Regressions"])
    if not report.regressions:
        lines.append("- None reported.")
    else:
        for reg in report.regressions:
            lines.append(f"- [{reg.status}] {reg.summary} ({reg.url})")

    lines.extend(["", "## Recommended steps"])
    if not report.recommended_steps:
        lines.append("- Review cited sources before upgrading.")
    else:
        for step in report.recommended_steps:
            lines.append(f"- [ ] {step}")

    lines.extend(["", "## Coverage"])
    found = ", ".join(report.coverage.sources_found) or "none"
    missing = ", ".join(report.coverage.sources_missing) or "none"
    lines.append(f"- **Sources found:** {found}")
    lines.append(f"- **Sources missing:** {missing}")
    if report.coverage.is_low_coverage and report.coverage.low_coverage_reason:
        lines.append(f"- **Low coverage reason:** {report.coverage.low_coverage_reason}")
    if report.coverage.truncation_notes:
        lines.append("- **Truncation notes:**")
        for note in report.coverage.truncation_notes:
            lines.append(f"  - {note}")

    lines.extend(["", "## Not found"])
    if not report.not_found:
        lines.append("- None noted.")
    else:
        for item in report.not_found:
            lines.append(f"- {item}")

    lines.extend(
        [
            "",
            "_Report generated from public sources and may be incomplete. "
            "Check cited sources before acting._",
        ]
    )
    return "\n".join(lines)
