from app.guardrails.redaction import redact_output_text
from app.report.schema import UpgradeReport
from app.report.signals_only import (
    SIGNALS_ONLY_REGRESSIONS_NOTE,
    split_signals_only_sources,
)

_SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}
_MAX_RENDERED_SUPPORTING_EVIDENCE = 5


def render_report_markdown(report: UpgradeReport) -> str:
    title = (
        f"# Upgrade Risk Report: `{report.package}` "
        f"`{report.from_version}` -> `{report.to_version}`"
    )
    verif_detail = f" ({report.verification_reason})" if report.verification_reason else ""
    lines: list[str] = [
        title,
        "",
        f"**Verdict:** `{report.verdict}` (mode: `{report.mode}`)",
        f"**Verification:** `{report.verification}`{verif_detail}",
    ]
    if report.signals_status == "unavailable":
        sig_reason = report.signals_unavailable_reason or "error"
        lines.append(
            f"**Deterministic signals:** `unavailable` ({sig_reason}) — "
            "AST public API diff and PyPI metadata checks did not run."
        )
    lines.extend(
        [
            "",
            report.summary,
            "",
            "## Findings",
        ]
    )

    if not report.findings:
        lines.append("- None reported.")
    else:
        ordered = sorted(
            report.findings,
            key=lambda f: (
                1 if (f.unsupported or f.verification == "unsupported") else 0,
                _SEVERITY_RANK.get(f.severity, 3),
                f.id,
            ),
        )
        for finding in ordered:
            symbols = (
                f" | symbols: {', '.join(f'`{s}`' for s in finding.affected_symbols)}"
                if finding.affected_symbols
                else ""
            )
            is_unsupported = finding.unsupported or finding.verification == "unsupported"
            verif_inline = ' | verification="unsupported"' if is_unsupported else ""
            lines.append(
                f"- **[{finding.severity.upper()}] {finding.category}** (`{finding.id}`, "
                f"confidence: {finding.confidence}{verif_inline}{symbols}): {finding.description}"
            )
            if is_unsupported:
                reason = finding.verification_note or "citation check failed"
                lines.append(f'  - Verification (`verification="unsupported"`): {reason}')
            if finding.consistency_error:
                lines.append(f"  - Consistency error: {finding.consistency_error}")
            if finding.evidence:
                links = ", ".join(finding.evidence)
                lines.append(f"  - Evidence: {links}")
            if finding.supporting_evidence:
                shown = finding.supporting_evidence[:_MAX_RENDERED_SUPPORTING_EVIDENCE]
                extra = len(finding.supporting_evidence) - len(shown)
                suffix = f" (+{extra} more)" if extra > 0 else ""
                lines.append(f"  - Also cited: {', '.join(shown)}{suffix}")
            if finding.grounding == "symbol_not_found":
                note = (
                    finding.grounding_note
                    or "Affected symbol was not found in the from/to public API AST."
                )
                lines.append(f"  - Grounding (`symbol_not_found`): {note}")
            elif finding.grounding == "cannot_check":
                note = (
                    finding.grounding_note
                    or "Symbol could not be checked (defining module absent from snapshot)."
                )
                lines.append(f"  - Grounding (`cannot_check`): {note}")

    if report.large_file_changes:
        lines.extend(["", "## Files with large changes (no specific change identified)"])
        for item in report.large_file_changes:
            ev_part = f" ({', '.join(item.evidence)})" if item.evidence else ""
            lines.append(f"- `{item.file_path}`: {item.description}{ev_part}")

    lines.extend(["", "## Regressions"])
    if report.mode == "signals-only" and not report.regressions:
        lines.append(f"- {SIGNALS_ONLY_REGRESSIONS_NOTE}")
    elif not report.regressions:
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
    if report.mode == "signals-only":
        analyzed, collected_unread, not_collected = split_signals_only_sources(report.coverage)
        lines.append(f"- **Sources analyzed (deterministic):** {', '.join(analyzed)}")
        if collected_unread:
            lines.append(f"- **Collected, not analyzed (unread):** {', '.join(collected_unread)}")
        if not_collected:
            lines.append(f"- **Sources not collected:** {', '.join(not_collected)}")
    else:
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

    if report.impact is not None:
        imp = report.impact
        lines.extend(["", "## Project impact", f"- **Target:** `{imp.target}`"])
        if imp.dependency is not None:
            dep = imp.dependency
            if dep.direct:
                spec_part = f" (`{dep.specifier}`)" if dep.specifier else ""
                pin_part = f", pinned `{dep.pinned_version}`" if dep.pinned_version else ""
                src_part = f" in `{dep.source_file}`" if dep.source_file else ""
                lines.append(
                    f"- **Dependency:** direct dependency `{dep.package}`{spec_part}"
                    f"{pin_part}{src_part}"
                )
                if dep.range_warning:
                    lines.append(f"- **Range warning:** {dep.range_warning}")
            else:
                src_part = f" in `{dep.source_file}`" if dep.source_file else ""
                lines.append(
                    f"- **Dependency:** `{dep.package}` not listed as a direct dependency{src_part}"
                )

        lines.extend(["", "### Affects your project"])
        if not imp.affects_project:
            lines.append("- No calls passing affected keyword arguments were found.")
        else:
            for hit in imp.affects_project:
                lines.append(
                    f"- `{hit.finding_id}` — `{hit.file_path}:{hit.line}` "
                    f"(`{hit.symbol}`): {hit.reason}"
                )

        if imp.uses_affected_symbol:
            lines.extend(["", "### Uses an affected symbol (finding is not argument-specific)"])
            for hit in imp.uses_affected_symbol:
                lines.append(
                    f"- `{hit.finding_id}` — `{hit.file_path}:{hit.line}` "
                    f"(`{hit.symbol}`): {hit.reason}"
                )

        if imp.check_manually:
            lines.extend(["", "### Check manually"])
            for hit in imp.check_manually:
                lines.append(
                    f"- `{hit.finding_id}` — `{hit.file_path}:{hit.line}` "
                    f"(`{hit.symbol}`): {hit.reason}"
                )

        lines.extend(["", "### Found in the release, no usage found"])
        if imp.no_usage_incomplete_note:
            lines.append(f"- **Incomplete scan:** {imp.no_usage_incomplete_note}")
        if not imp.no_usage_found:
            lines.append("- None.")
        else:
            lines.append("- " + ", ".join(f"`{fid}`" for fid in imp.no_usage_found))

        cov = imp.coverage
        cap_text = f"yes ({cov.cap_reason})" if cov.capped else "no"
        inc_text = (
            f", incomplete: yes ({'; '.join(cov.incomplete_reasons)})" if cov.incomplete else ""
        )
        lines.extend(
            [
                "",
                f"- **Scan coverage:** {cov.files_scanned} file(s) scanned, "
                f"{cov.files_skipped} skipped, capped: {cap_text}{inc_text}.",
                f"- **Limits:** {imp.limits_note}",
            ]
        )

    lines.extend(
        [
            "",
            "_Report generated from public sources and may be incomplete. "
            "Check cited sources before acting._",
        ]
    )
    return redact_output_text("\n".join(lines))
