import { useState } from "react";
import { Link } from "react-router-dom";
import { resolveApiUrl } from "../lib/api";
import {
  formatReportMarkdown,
  formatStepsChecklist,
  SIGNALS_ONLY_REGRESSIONS_NOTE,
  sortFindings,
  splitSignalsOnlySources,
} from "../lib/markdown";
import type { Finding, UpgradeReport } from "../types/api";
import { ImpactResultsPanel } from "./ImpactResultsPanel";
import { SafeMarkdown, sanitizeExternalHref } from "./SafeMarkdown";
import { VerdictBadge } from "./VerdictBadge";

interface ReportViewProps {
  report: UpgradeReport;
  reportId: string;
  generatedAt?: string;
  permalinkUrl?: string;
  badgeUrl?: string;
  notice?: string | null;
}

const SEVERITY_BADGE: Record<Finding["severity"], string> = {
  high: "bg-red-100 text-red-900 border-red-300 dark:bg-red-950 dark:text-red-200 dark:border-red-800",
  medium:
    "bg-amber-100 text-amber-950 border-amber-300 dark:bg-amber-950 dark:text-amber-200 dark:border-amber-800",
  low: "bg-sky-100 text-sky-900 border-sky-300 dark:bg-sky-950 dark:text-sky-200 dark:border-sky-800",
};

async function copyToClipboard(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fallback below
  }
  return false;
}

export function ReportView({
  report,
  reportId,
  generatedAt,
  permalinkUrl,
  badgeUrl,
  notice,
}: ReportViewProps) {
  const [copyMessage, setCopyMessage] = useState<string | null>(null);
  const [showBadgePanel, setShowBadgePanel] = useState(false);

  const orderedFindings = sortFindings(report.findings);
  const resolvedPermalink = permalinkUrl ?? `/r/${encodeURIComponent(reportId)}`;
  const resolvedBadgePath = badgeUrl ?? `/badge/${encodeURIComponent(reportId)}.svg`;
  const origin = typeof window !== "undefined" ? window.location.origin : "";
  const absolutePermalink = resolvedPermalink.startsWith("http")
    ? resolvedPermalink
    : `${origin}${resolveApiUrl(resolvedPermalink)}`;
  const absoluteBadge = resolvedBadgePath.startsWith("http")
    ? resolvedBadgePath
    : `${origin}${resolveApiUrl(resolvedBadgePath)}`;
  const markdownBadgeSnippet = `[![upgrade risk](${absoluteBadge})](${absolutePermalink})`;
  const isSignalsOnly = report.mode === "signals-only";

  const flashCopy = (label: string) => {
    setCopyMessage(label);
    window.setTimeout(() => {
      setCopyMessage((curr) => (curr === label ? null : curr));
    }, 2500);
  };

  const handleCopyMarkdown = async () => {
    const ok = await copyToClipboard(formatReportMarkdown(report));
    flashCopy(ok ? "Copied report as Markdown." : "Clipboard unavailable in this browser.");
  };

  const handleCopyChecklist = async () => {
    const ok = await copyToClipboard(formatStepsChecklist(report.recommended_steps));
    flashCopy(ok ? "Copied recommended steps as checklist." : "Clipboard unavailable.");
  };

  const handleCopyPermalink = async () => {
    const ok = await copyToClipboard(absolutePermalink);
    flashCopy(ok ? "Copied permalink URL." : "Clipboard unavailable.");
  };

  const handleCopyBadge = async () => {
    const ok = await copyToClipboard(markdownBadgeSnippet);
    flashCopy(ok ? "Copied Markdown badge snippet." : "Clipboard unavailable.");
  };

  return (
    <article className="space-y-6">
      {isSignalsOnly && (
        <div
          role="note"
          className="rounded-xl border border-amber-300 bg-amber-50 p-4 text-sm text-amber-950 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-100"
        >
          <p className="font-semibold">
            Signals-only report: changelog, PR, and issue text were NOT analyzed.
          </p>
          <p className="mt-1 text-xs">
            {notice ||
              "This report used deterministic PyPI metadata and AST public API diffs only (zero LLM calls). Behavioral changes, deprecations, and regressions documented only in prose may be missed."}{" "}
            <Link to="/settings" className="font-semibold underline">
              Add your own API key in Settings
            </Link>{" "}
            for full agentic analysis.
          </p>
        </div>
      )}

      {report.verdict === "unknown" && (
        <div
          role="status"
          className="rounded-xl border border-slate-300 bg-slate-100 p-4 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
        >
          <p className="font-semibold">Verdict is unknown (not an error)</p>
          <p className="mt-1 text-xs text-slate-700 dark:text-slate-300">
            {report.coverage.low_coverage_reason
              ? `Source coverage was insufficient (${report.coverage.low_coverage_reason}), so the verdict is honestly reported as unknown instead of guessing low risk.`
              : isSignalsOnly
                ? "Deterministic signals alone cannot prove an upgrade is low risk without reading changelogs, PRs, and issues."
                : "Available evidence was not sufficient to assign a low, medium, or high verdict."}
          </p>
        </div>
      )}

      <header className="space-y-4 rounded-xl border border-slate-200 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-slate-100">
              <code>{report.package}</code>{" "}
              <span className="font-mono text-lg font-normal text-slate-600 dark:text-slate-400">
                {report.from_version} -&gt; {report.to_version}
              </span>
            </h1>
            <p className="mt-1 text-xs text-slate-600 dark:text-slate-400">
              Mode: <code>{report.mode}</code> · Verification: <code>{report.verification}</code> ·
              Signals: <code>{report.signals_status}</code>
              {generatedAt ? ` · Generated: ${generatedAt.slice(0, 10)}` : ""}
            </p>
          </div>
          <VerdictBadge verdict={report.verdict} mode={report.mode} size="md" />
        </div>

        <SafeMarkdown content={report.summary} />

        <div className="flex flex-wrap items-center gap-2 border-t border-slate-200 pt-4 dark:border-slate-800">
          <button
            type="button"
            onClick={() => void handleCopyMarkdown()}
            className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-800 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200 dark:hover:bg-slate-800"
          >
            Copy as Markdown
          </button>
          <button
            type="button"
            onClick={() => void handleCopyPermalink()}
            className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-800 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200 dark:hover:bg-slate-800"
          >
            Copy Permalink
          </button>
          <a
            href={resolveApiUrl(resolvedPermalink)}
            target="_blank"
            rel="noopener noreferrer"
            className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-800 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200 dark:hover:bg-slate-800"
          >
            Open HTML Permalink
          </a>
          <button
            type="button"
            onClick={() => setShowBadgePanel((v) => !v)}
            aria-expanded={showBadgePanel}
            className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-800 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200 dark:hover:bg-slate-800"
          >
            {showBadgePanel ? "Hide Badge Snippet" : "Badge Snippet"}
          </button>
          {copyMessage && (
            <span
              role="status"
              aria-live="polite"
              className="text-xs font-medium text-emerald-700 dark:text-emerald-300"
            >
              {copyMessage}
            </span>
          )}
        </div>

        {showBadgePanel && (
          <div className="space-y-2 rounded-lg border border-slate-200 bg-slate-50 p-3 text-xs dark:border-slate-800 dark:bg-slate-950">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="font-semibold text-slate-800 dark:text-slate-200">
                README Badge Snippet (Markdown)
              </span>
              <button
                type="button"
                onClick={() => void handleCopyBadge()}
                className="rounded border border-slate-300 bg-white px-2 py-0.5 font-medium text-slate-800 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200"
              >
                Copy snippet
              </button>
            </div>
            <pre className="overflow-x-auto rounded bg-white p-2 font-mono text-[11px] text-slate-900 dark:bg-slate-900 dark:text-slate-100">
              {markdownBadgeSnippet}
            </pre>
            <p className="text-[11px] text-slate-600 dark:text-slate-400">
              Badge endpoint: <code>{resolvedBadgePath}</code>
            </p>
          </div>
        )}
      </header>

      {report.impact && <ImpactResultsPanel impact={report.impact} />}

      <section
        aria-labelledby="findings-heading"
        className="space-y-3 rounded-xl border border-slate-200 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2
            id="findings-heading"
            className="text-lg font-semibold text-slate-900 dark:text-slate-100"
          >
            Findings ({orderedFindings.length})
          </h2>
          <span className="text-xs text-slate-600 dark:text-slate-400">
            {report.finding_counts.deterministic} deterministic · {report.finding_counts.llm} LLM
          </span>
        </div>

        {orderedFindings.length === 0 ? (
          <p className="text-sm text-slate-600 dark:text-slate-400">No findings reported.</p>
        ) : (
          <ul className="space-y-3">
            {orderedFindings.map((finding) => {
              const isUnsupported = finding.unsupported || finding.verification === "unsupported";
              return (
                <li
                  key={finding.id}
                  className="space-y-2 rounded-lg border border-slate-200 bg-slate-50/70 p-4 dark:border-slate-800 dark:bg-slate-950/60"
                >
                  <div className="flex flex-wrap items-center gap-2 text-xs">
                    <span
                      className={`rounded border px-2 py-0.5 font-semibold uppercase ${
                        SEVERITY_BADGE[finding.severity]
                      }`}
                    >
                      {finding.severity}
                    </span>
                    <span className="rounded bg-slate-200 px-2 py-0.5 font-mono text-slate-800 dark:bg-slate-800 dark:text-slate-200">
                      {finding.category}
                    </span>
                    <span className="font-mono text-slate-500">{finding.id}</span>
                    <span className="rounded bg-slate-100 px-2 py-0.5 text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                      {finding.deterministic ? "Deterministic" : "LLM"}
                    </span>
                    <span className="text-slate-600 dark:text-slate-400">
                      confidence: {finding.confidence}
                    </span>
                    {isUnsupported && (
                      <span className="rounded border border-amber-400 bg-amber-100 px-2 py-0.5 font-semibold text-amber-950 dark:border-amber-700 dark:bg-amber-950 dark:text-amber-200">
                        verification=&quot;unsupported&quot;
                      </span>
                    )}
                    {finding.grounding && finding.grounding !== "grounded" && (
                      <span className="rounded border border-slate-300 bg-white px-2 py-0.5 text-slate-700 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300">
                        grounding: {finding.grounding}
                      </span>
                    )}
                  </div>

                  <SafeMarkdown content={finding.description} />

                  {finding.affected_symbols.length > 0 && (
                    <div className="flex flex-wrap items-center gap-1.5 text-xs">
                      <span className="font-medium text-slate-600 dark:text-slate-400">
                        Symbols:
                      </span>
                      {finding.affected_symbols.map((sym) => (
                        <code
                          key={sym}
                          className="rounded bg-slate-200/80 px-1.5 py-0.5 text-slate-900 dark:bg-slate-800 dark:text-slate-100"
                        >
                          {sym}
                        </code>
                      ))}
                    </div>
                  )}

                  {finding.evidence.length > 0 && (
                    <div className="space-y-1 text-xs">
                      <span className="font-medium text-slate-600 dark:text-slate-400">
                        Citations:
                      </span>
                      <ul className="list-disc space-y-0.5 pl-5">
                        {finding.evidence.map((rawUrl) => {
                          const safeUrl = sanitizeExternalHref(rawUrl);
                          return (
                            <li key={rawUrl} className="break-all">
                              {safeUrl ? (
                                <a
                                  href={safeUrl}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                  className="text-sky-700 underline hover:text-sky-900 dark:text-sky-400 dark:hover:text-sky-200"
                                >
                                  {safeUrl}
                                </a>
                              ) : (
                                <span className="text-slate-500">{rawUrl}</span>
                              )}
                            </li>
                          );
                        })}
                      </ul>
                    </div>
                  )}

                  {finding.supporting_evidence.length > 0 && (
                    <div className="space-y-1 text-xs">
                      <span className="font-medium text-slate-600 dark:text-slate-400">
                        Also cited:
                      </span>
                      <ul className="list-disc space-y-0.5 pl-5">
                        {finding.supporting_evidence.slice(0, 5).map((rawUrl) => {
                          const safeUrl = sanitizeExternalHref(rawUrl);
                          return (
                            <li key={rawUrl} className="break-all">
                              {safeUrl ? (
                                <a
                                  href={safeUrl}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                  className="text-sky-700 underline hover:text-sky-900 dark:text-sky-400 dark:hover:text-sky-200"
                                >
                                  {safeUrl}
                                </a>
                              ) : (
                                <span className="text-slate-500">{rawUrl}</span>
                              )}
                            </li>
                          );
                        })}
                      </ul>
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
        )}
      </section>

      {report.large_file_changes.length > 0 && (
        <section
          aria-labelledby="large-files-heading"
          className="space-y-2 rounded-xl border border-slate-200 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900"
        >
          <h2
            id="large-files-heading"
            className="text-lg font-semibold text-slate-900 dark:text-slate-100"
          >
            Files with Large Changes ({report.large_file_changes.length})
          </h2>
          <ul className="space-y-2 text-sm">
            {report.large_file_changes.map((item, idx) => (
              <li key={`${item.file_path}-${idx}`}>
                <code className="font-semibold">{item.file_path}</code>: {item.description}
              </li>
            ))}
          </ul>
        </section>
      )}

      <div className="grid gap-6 lg:grid-cols-2">
        <section
          aria-labelledby="regressions-heading"
          className="space-y-3 rounded-xl border border-slate-200 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900"
        >
          <h2
            id="regressions-heading"
            className="text-lg font-semibold text-slate-900 dark:text-slate-100"
          >
            {isSignalsOnly && report.regressions.length === 0
              ? "Post-Release Regressions"
              : `Post-Release Regressions (${report.regressions.length})`}
          </h2>
          {isSignalsOnly && report.regressions.length === 0 ? (
            <p className="text-sm text-slate-600 dark:text-slate-400">
              {SIGNALS_ONLY_REGRESSIONS_NOTE}
            </p>
          ) : report.regressions.length === 0 ? (
            <p className="text-sm text-slate-600 dark:text-slate-400">
              No post-release regressions reported.
            </p>
          ) : (
            <ul className="space-y-2.5 text-sm">
              {report.regressions.map((reg, idx) => {
                const safeUrl = sanitizeExternalHref(reg.url);
                return (
                  <li
                    key={`${reg.url}-${idx}`}
                    className="rounded-lg border border-slate-200 bg-slate-50 p-3 dark:border-slate-800 dark:bg-slate-950"
                  >
                    <div className="flex flex-wrap items-center gap-2 text-xs">
                      <span className="rounded bg-slate-200 px-1.5 py-0.5 font-mono uppercase text-slate-800 dark:bg-slate-800 dark:text-slate-200">
                        {reg.status}
                      </span>
                      {safeUrl && (
                        <a
                          href={safeUrl}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="break-all text-sky-700 underline dark:text-sky-400"
                        >
                          {safeUrl}
                        </a>
                      )}
                    </div>
                    <p className="mt-1 text-xs text-slate-800 dark:text-slate-200">{reg.summary}</p>
                  </li>
                );
              })}
            </ul>
          )}
        </section>

        <section
          aria-labelledby="steps-heading"
          className="space-y-3 rounded-xl border border-slate-200 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2
              id="steps-heading"
              className="text-lg font-semibold text-slate-900 dark:text-slate-100"
            >
              Recommended Steps
            </h2>
            <button
              type="button"
              onClick={() => void handleCopyChecklist()}
              className="rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-800 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200 dark:hover:bg-slate-800"
            >
              Copy as checklist
            </button>
          </div>
          {report.recommended_steps.length === 0 ? (
            <p className="text-sm text-slate-600 dark:text-slate-400">
              Review cited upstream sources before upgrading.
            </p>
          ) : (
            <ol className="list-decimal space-y-2 pl-5 text-sm text-slate-800 dark:text-slate-200">
              {report.recommended_steps.map((step, idx) => (
                <li key={`${idx}-${step.slice(0, 24)}`}>{step}</li>
              ))}
            </ol>
          )}
        </section>
      </div>

      <div className="grid gap-6 lg:grid-cols-2">
        <section
          aria-labelledby="coverage-heading"
          className="space-y-3 rounded-xl border border-slate-200 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900"
        >
          <h2
            id="coverage-heading"
            className="text-lg font-semibold text-slate-900 dark:text-slate-100"
          >
            Source Coverage
          </h2>
          <div className="space-y-2 text-xs">
            {isSignalsOnly ? (
              (() => {
                const { analyzed, collectedUnread, notCollected } = splitSignalsOnlySources(
                  report.coverage,
                );
                return (
                  <>
                    <div>
                      <span className="font-semibold text-slate-700 dark:text-slate-300">
                        Sources analyzed (deterministic):
                      </span>
                      <div className="mt-1 flex flex-wrap gap-1.5">
                        {analyzed.map((src) => (
                          <span
                            key={src}
                            className="rounded-full border border-emerald-300 bg-emerald-50 px-2.5 py-0.5 font-mono text-emerald-900 dark:border-emerald-800 dark:bg-emerald-950/70 dark:text-emerald-200"
                          >
                            {src}
                          </span>
                        ))}
                      </div>
                    </div>

                    {collectedUnread.length > 0 && (
                      <div>
                        <span className="font-semibold text-slate-700 dark:text-slate-300">
                          Collected, not analyzed (unread):
                        </span>
                        <div className="mt-1 flex flex-wrap gap-1.5">
                          {collectedUnread.map((src) => (
                            <span
                              key={src}
                              className="rounded-full border border-amber-300 bg-amber-50 px-2.5 py-0.5 font-mono text-amber-950 dark:border-amber-800 dark:bg-amber-950/60 dark:text-amber-200"
                            >
                              {src}
                            </span>
                          ))}
                        </div>
                      </div>
                    )}

                    {notCollected.length > 0 && (
                      <div>
                        <span className="font-semibold text-slate-700 dark:text-slate-300">
                          Sources not collected:
                        </span>
                        <div className="mt-1 flex flex-wrap gap-1.5">
                          {notCollected.map((src) => (
                            <span
                              key={src}
                              className="rounded-full border border-slate-300 bg-slate-100 px-2.5 py-0.5 font-mono text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300"
                            >
                              {src}
                            </span>
                          ))}
                        </div>
                      </div>
                    )}
                  </>
                );
              })()
            ) : (
              <>
                <div>
                  <span className="font-semibold text-slate-700 dark:text-slate-300">
                    Sources found:
                  </span>
                  <div className="mt-1 flex flex-wrap gap-1.5">
                    {report.coverage.sources_found.length === 0 ? (
                      <span className="text-slate-500">none</span>
                    ) : (
                      report.coverage.sources_found.map((src) => (
                        <span
                          key={src}
                          className="rounded-full border border-emerald-300 bg-emerald-50 px-2.5 py-0.5 font-mono text-emerald-900 dark:border-emerald-800 dark:bg-emerald-950/70 dark:text-emerald-200"
                        >
                          {src}
                        </span>
                      ))
                    )}
                  </div>
                </div>

                <div>
                  <span className="font-semibold text-slate-700 dark:text-slate-300">
                    Sources missing:
                  </span>
                  <div className="mt-1 flex flex-wrap gap-1.5">
                    {report.coverage.sources_missing.length === 0 ? (
                      <span className="text-slate-500">none</span>
                    ) : (
                      report.coverage.sources_missing.map((src) => (
                        <span
                          key={src}
                          className="rounded-full border border-slate-300 bg-slate-100 px-2.5 py-0.5 font-mono text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300"
                        >
                          {src}
                        </span>
                      ))
                    )}
                  </div>
                </div>
              </>
            )}

            {report.coverage.is_low_coverage && report.coverage.low_coverage_reason && (
              <p className="rounded-md bg-slate-100 p-2 text-slate-800 dark:bg-slate-800 dark:text-slate-200">
                <strong>Low coverage reason:</strong> {report.coverage.low_coverage_reason}
              </p>
            )}

            {report.coverage.truncation_notes.length > 0 && (
              <div>
                <span className="font-semibold text-slate-700 dark:text-slate-300">
                  Truncation notes:
                </span>
                <ul className="mt-1 list-disc space-y-0.5 pl-5 text-slate-600 dark:text-slate-400">
                  {report.coverage.truncation_notes.map((note) => (
                    <li key={note}>{note}</li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        </section>

        <section
          aria-labelledby="not-found-heading"
          className="space-y-3 rounded-xl border border-slate-200 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900"
        >
          <h2
            id="not-found-heading"
            className="text-lg font-semibold text-slate-900 dark:text-slate-100"
          >
            Not Found / Not Analyzed
          </h2>
          {report.not_found.length === 0 ? (
            <p className="text-sm text-slate-600 dark:text-slate-400">None noted.</p>
          ) : (
            <ul className="list-disc space-y-1.5 pl-5 text-sm text-slate-800 dark:text-slate-200">
              {report.not_found.map((item) => (
                <li key={item}>{item}</li>
              ))}
            </ul>
          )}
        </section>
      </div>

      <footer className="rounded-xl border border-slate-200 bg-slate-100/80 p-4 text-xs text-slate-700 dark:border-slate-800 dark:bg-slate-900/70 dark:text-slate-300">
        <strong>Disclaimer:</strong> Automated upgrade risk analysis is an aid, not a guarantee.
        Static AST inspection cannot detect dynamic imports, runtime monkey-patching, or
        undocumented behavioral regressions. Always verify cited upstream links and run your test
        suite before upgrading in production.
      </footer>
    </article>
  );
}
