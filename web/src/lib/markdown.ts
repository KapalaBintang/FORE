import type { Coverage, Finding, UpgradeReport } from "../types/api";

const SEVERITY_RANK: Record<string, number> = {
  high: 0,
  medium: 1,
  low: 2,
};

export const SIGNALS_ONLY_REGRESSIONS_NOTE =
  "Not analyzed (signals-only mode does not read post-release issues).";

const SIGNALS_ONLY_UNREAD_SOURCES = new Set(["releases", "changelog", "prs", "issues"]);

export function splitSignalsOnlySources(coverage: Coverage): {
  analyzed: string[];
  collectedUnread: string[];
  notCollected: string[];
} {
  return {
    analyzed: [
      "pypi_metadata",
      ...coverage.sources_found.filter((src) => !SIGNALS_ONLY_UNREAD_SOURCES.has(src)),
    ],
    collectedUnread: coverage.sources_found.filter((src) => SIGNALS_ONLY_UNREAD_SOURCES.has(src)),
    notCollected: [...coverage.sources_missing],
  };
}

export function sortFindings(findings: Finding[]): Finding[] {
  return [...findings].sort((a, b) => {
    const aUnsupported = a.unsupported || a.verification === "unsupported" ? 1 : 0;
    const bUnsupported = b.unsupported || b.verification === "unsupported" ? 1 : 0;
    if (aUnsupported !== bUnsupported) {
      return aUnsupported - bUnsupported;
    }
    const sevDiff = (SEVERITY_RANK[a.severity] ?? 3) - (SEVERITY_RANK[b.severity] ?? 3);
    if (sevDiff !== 0) {
      return sevDiff;
    }
    return a.id.localeCompare(b.id);
  });
}

export function formatStepsChecklist(steps: string[]): string {
  if (steps.length === 0) {
    return "- [ ] Review cited sources before upgrading.";
  }
  return steps.map((step) => `- [ ] ${step}`).join("\n");
}

export function formatReportMarkdown(report: UpgradeReport): string {
  const lines: string[] = [
    `# Upgrade Risk Report: \`${report.package}\` \`${report.from_version}\` -> \`${report.to_version}\``,
    "",
    `**Verdict:** \`${report.verdict}\` (mode: \`${report.mode}\`)`,
    `**Verification:** \`${report.verification}\`${
      report.verification_reason ? ` (${report.verification_reason})` : ""
    }`,
  ];

  if (report.signals_status === "unavailable") {
    lines.push(
      `**Deterministic signals:** \`unavailable\` (${
        report.signals_unavailable_reason || "error"
      }) — AST public API diff and PyPI metadata checks did not run.`,
    );
  }

  lines.push("", report.summary, "", "## Findings");

  const ordered = sortFindings(report.findings);
  if (ordered.length === 0) {
    lines.push("- None reported.");
  } else {
    for (const f of ordered) {
      const symbols =
        f.affected_symbols.length > 0
          ? ` | symbols: ${f.affected_symbols.map((s) => `\`${s}\``).join(", ")}`
          : "";
      const isUnsupported = f.unsupported || f.verification === "unsupported";
      const verifInline = isUnsupported ? ' | verification="unsupported"' : "";
      lines.push(
        `- **[${f.severity.toUpperCase()}] ${f.category}** (\`${f.id}\`, confidence: ${f.confidence}${verifInline}${symbols}): ${f.description}`,
      );
      if (f.evidence.length > 0) {
        lines.push(`  - Evidence: ${f.evidence.join(", ")}`);
      }
      if (f.supporting_evidence.length > 0) {
        lines.push(`  - Also cited: ${f.supporting_evidence.slice(0, 5).join(", ")}`);
      }
    }
  }

  lines.push("", "## Regressions");
  if (report.mode === "signals-only" && report.regressions.length === 0) {
    lines.push(`- ${SIGNALS_ONLY_REGRESSIONS_NOTE}`);
  } else if (report.regressions.length === 0) {
    lines.push("- None reported.");
  } else {
    for (const reg of report.regressions) {
      lines.push(`- [${reg.status}] ${reg.summary} (${reg.url})`);
    }
  }

  lines.push("", "## Recommended steps", formatStepsChecklist(report.recommended_steps));

  lines.push("", "## Coverage");
  if (report.mode === "signals-only") {
    const { analyzed, collectedUnread, notCollected } = splitSignalsOnlySources(report.coverage);
    lines.push(`- **Sources analyzed (deterministic):** ${analyzed.join(", ")}`);
    if (collectedUnread.length > 0) {
      lines.push(`- **Collected, not analyzed (unread):** ${collectedUnread.join(", ")}`);
    }
    if (notCollected.length > 0) {
      lines.push(`- **Sources not collected:** ${notCollected.join(", ")}`);
    }
  } else {
    lines.push(`- **Sources found:** ${report.coverage.sources_found.join(", ") || "none"}`);
    lines.push(`- **Sources missing:** ${report.coverage.sources_missing.join(", ") || "none"}`);
  }
  if (report.coverage.is_low_coverage && report.coverage.low_coverage_reason) {
    lines.push(`- **Low coverage reason:** ${report.coverage.low_coverage_reason}`);
  }
  if (report.coverage.truncation_notes.length > 0) {
    lines.push("- **Truncation notes:**");
    for (const note of report.coverage.truncation_notes) {
      lines.push(`  - ${note}`);
    }
  }

  lines.push("", "## Not found");
  if (report.not_found.length === 0) {
    lines.push("- None noted.");
  } else {
    for (const item of report.not_found) {
      lines.push(`- ${item}`);
    }
  }

  lines.push(
    "",
    "---",
    "*Automated upgrade risk analysis — always review the cited upstream sources and run your test suite before upgrading.*",
  );
  return lines.join("\n");
}
