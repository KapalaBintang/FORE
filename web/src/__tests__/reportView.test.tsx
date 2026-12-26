import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { ReportView } from "../components/ReportView";
import { formatReportMarkdown } from "../lib/markdown";
import type { UpgradeReport } from "../types/api";

function makeSampleReport(overrides: Partial<UpgradeReport> = {}): UpgradeReport {
  return {
    package: "httpx",
    from_version: "0.27.0",
    to_version: "0.28.0",
    mode: "agent+signals",
    verdict: "high",
    summary: "Breaking changes include removal of `proxies` argument in `httpx.Client`.",
    verification: "ran",
    signals_status: "ok",
    finding_counts: { deterministic: 1, llm: 2, total: 3 },
    findings: [
      {
        id: "f-low",
        category: "deprecation",
        severity: "low",
        description: "Minor deprecation notice.",
        affected_symbols: ["httpx.Client.old"],
        evidence: ["https://github.com/encode/httpx/releases/tag/0.28.0"],
        evidence_ids: ["ev-1"],
        supporting_evidence: [],
        supporting_evidence_ids: [],
        confidence: "medium",
        deterministic: false,
        unsupported: false,
      },
      {
        id: "f-high",
        category: "signature_changed",
        severity: "high",
        description: "Removed `proxies` keyword argument from `httpx.Client.__init__`.",
        affected_symbols: ["httpx.Client.__init__"],
        evidence: ["https://github.com/encode/httpx/pull/3305"],
        evidence_ids: ["ev-2"],
        supporting_evidence: ["https://github.com/encode/httpx/releases/tag/0.28.0"],
        supporting_evidence_ids: ["ev-1"],
        confidence: "high",
        deterministic: true,
        unsupported: false,
      },
      {
        id: "f-medium-unsupported",
        category: "behavior_changed",
        severity: "medium",
        description: "Unsupported claim should sort last.",
        affected_symbols: [],
        evidence: ["https://github.com/encode/httpx/issues/9999"],
        evidence_ids: ["ev-3"],
        supporting_evidence: [],
        supporting_evidence_ids: [],
        confidence: "low",
        deterministic: false,
        unsupported: true,
        verification: "unsupported",
      },
    ],
    large_file_changes: [],
    regressions: [
      {
        url: "https://github.com/encode/httpx/issues/3420",
        summary: "Proxy env regression in 0.28.0",
        status: "open",
      },
    ],
    recommended_steps: [
      "Replace proxies= with proxy= or mounts=.",
      "Run integration tests.",
    ],
    step_grounding: [],
    coverage: {
      sources_found: ["mapped_tags", "releases", "changelog", "compare"],
      sources_missing: ["prs"],
      is_low_coverage: false,
      truncated: false,
      truncation_notes: [],
    },
    not_found: ["No Windows-specific regressions found in scanned issues."],
    impact: {
      target: "in-memory",
      dependency: {
        package: "httpx",
        direct: true,
        specifier: "<0.28",
        extras: [],
        source_file: "requirements.txt",
        target_version_allowed: false,
        range_warning: "Target version 0.28.0 is outside specifier <0.28.",
      },
      affects_project: [
        {
          finding_id: "f-high",
          file_path: "app/client.py",
          line: 12,
          symbol: "httpx.Client",
          reason: "Calls Client(proxies=...)",
        },
      ],
      uses_affected_symbol: [],
      check_manually: [],
      no_usage_found: ["f-low"],
      limits_note: "Static AST analysis only.",
      coverage: {
        files_scanned: 1,
        files_skipped: 0,
        bytes_scanned: 120,
        capped: false,
        incomplete: false,
        incomplete_reasons: [],
        skipped_reasons: {},
      },
    },
    ...overrides,
  };
}

describe("ReportView", () => {
  it("renders findings sorted by severity with citations, coverage, impact split, and badge snippet", async () => {
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    render(
      <MemoryRouter>
        <ReportView report={makeSampleReport()} reportId="httpx-0.27.0-0.28.0" />
      </MemoryRouter>,
    );

    const findingsSection = screen
      .getByRole("heading", { name: /Findings \(3\)/i })
      .closest("section");
    expect(findingsSection).not.toBeNull();
    const findingIds = within(findingsSection as HTMLElement)
      .getAllByText(/^f-/)
      .map((el) => el.textContent);
    expect(findingIds).toEqual(["f-high", "f-low", "f-medium-unsupported"]);

    const citationLink = screen.getByRole("link", {
      name: "https://github.com/encode/httpx/pull/3305",
    });
    expect(citationLink).toHaveAttribute("rel", "noopener noreferrer");

    expect(screen.getByText(/Affects you \(1\)/i)).toBeInTheDocument();
    expect(screen.getByText(/No usage found \(1\)/i)).toBeInTheDocument();
    expect(screen.getByText("app/client.py:12")).toBeInTheDocument();
    expect(screen.getByText(/Sources found:/i)).toBeInTheDocument();
    expect(screen.getByText(/Not Found \/ Not Analyzed/i)).toBeInTheDocument();
    expect(screen.getByText(/Disclaimer:/i)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Copy as checklist/i }));
    expect(writeText).toHaveBeenCalledWith(
      "- [ ] Replace proxies= with proxy= or mounts=.\n- [ ] Run integration tests.",
    );

    await user.click(screen.getByRole("button", { name: /Badge Snippet/i }));
    expect(screen.getByText(/README Badge Snippet/i)).toBeInTheDocument();
  });

  it("explains unknown verdict calmly and discloses signals-only mode", () => {
    render(
      <MemoryRouter>
        <ReportView
          report={makeSampleReport({
            mode: "signals-only",
            verdict: "unknown",
            findings: [],
            finding_counts: { deterministic: 0, llm: 0, total: 0 },
            impact: null,
            coverage: {
              sources_found: [],
              sources_missing: ["mapped_tags", "releases", "changelog", "compare"],
              is_low_coverage: true,
              low_coverage_reason: "missing core sources: mapped_tags, releases, changelog, compare",
              truncated: false,
              truncation_notes: [],
            },
          })}
          reportId="urllib3-1.26.18-2.0.0"
        />
      </MemoryRouter>,
    );

    expect(
      screen.getByText(/Signals-only report: changelog, PR, and issue text were NOT analyzed/i),
    ).toBeInTheDocument();
    expect(screen.getByText(/Verdict is unknown \(not an error\)/i)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows regressions as Not analyzed and separates collected-but-unread sources in signals-only UI and Markdown", () => {
    const signalsReport = makeSampleReport({
      mode: "signals-only",
      verdict: "high",
      regressions: [],
      impact: null,
      coverage: {
        sources_found: ["mapped_tags", "releases", "changelog", "compare", "prs", "issues"],
        sources_missing: [],
        is_low_coverage: false,
        truncated: false,
        truncation_notes: [],
      },
    });

    render(
      <MemoryRouter>
        <ReportView report={signalsReport} reportId="httpx-0.27.0-0.28.0" />
      </MemoryRouter>,
    );

    const regressionsSection = screen
      .getByRole("heading", { name: /Post-Release Regressions/i })
      .closest("section");
    expect(regressionsSection).not.toBeNull();
    expect(within(regressionsSection as HTMLElement).getByText(/Not analyzed/i)).toBeInTheDocument();
    expect(
      within(regressionsSection as HTMLElement).queryByText(/No post-release regressions reported/i),
    ).toBeNull();

    const coverageSection = screen
      .getByRole("heading", { name: /Source Coverage/i })
      .closest("section");
    expect(coverageSection).not.toBeNull();
    expect(
      within(coverageSection as HTMLElement).getByText(/Sources analyzed/i),
    ).toBeInTheDocument();
    expect(
      within(coverageSection as HTMLElement).getByText(/Collected, not analyzed/i),
    ).toBeInTheDocument();
    expect(
      within(coverageSection as HTMLElement).queryByText(/Sources missing:/i),
    ).toBeNull();

    const md = formatReportMarkdown(signalsReport);
    expect(md).toContain("## Regressions\n- Not analyzed");
    expect(md).not.toContain("## Regressions\n- None reported.");
    expect(md).toContain("Collected, not analyzed");
    expect(md.toLowerCase()).not.toContain("sources missing:** none");
  });
});
