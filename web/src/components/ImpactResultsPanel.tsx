import type { ImpactHit, ImpactResult } from "../types/api";

interface ImpactResultsPanelProps {
  impact: ImpactResult;
}

interface TaggedHit {
  tier: "Affects project" | "Uses affected symbol" | "Check manually";
  badgeClass: string;
  hit: ImpactHit;
}

export function ImpactResultsPanel({ impact }: ImpactResultsPanelProps) {
  const affectsYouHits: TaggedHit[] = [
    ...impact.affects_project.map((hit) => ({
      tier: "Affects project" as const,
      badgeClass:
        "bg-red-100 text-red-900 dark:bg-red-950 dark:text-red-200 border-red-300 dark:border-red-800",
      hit,
    })),
    ...impact.uses_affected_symbol.map((hit) => ({
      tier: "Uses affected symbol" as const,
      badgeClass:
        "bg-amber-100 text-amber-950 dark:bg-amber-950 dark:text-amber-200 border-amber-300 dark:border-amber-800",
      hit,
    })),
    ...impact.check_manually.map((hit) => ({
      tier: "Check manually" as const,
      badgeClass:
        "bg-sky-100 text-sky-900 dark:bg-sky-950 dark:text-sky-200 border-sky-300 dark:border-sky-800",
      hit,
    })),
  ];

  return (
    <section
      aria-labelledby="impact-results-heading"
      className="space-y-4 rounded-xl border border-slate-200 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2
          id="impact-results-heading"
          className="text-lg font-semibold text-slate-900 dark:text-slate-100"
        >
          Impact Scan Results
        </h2>
        <span className="text-xs text-slate-600 dark:text-slate-400">
          {impact.coverage.files_scanned} file(s) scanned
          {impact.coverage.files_skipped > 0
            ? ` · ${impact.coverage.files_skipped} skipped`
            : ""}
        </span>
      </div>

      {impact.dependency && (
        <div className="rounded-lg border border-slate-200 bg-slate-50 px-3.5 py-2.5 text-xs dark:border-slate-800 dark:bg-slate-950">
          <div className="font-medium text-slate-900 dark:text-slate-100">
            Dependency check:{" "}
            <code>
              {impact.dependency.package}
              {impact.dependency.specifier ?? ""}
            </code>
            {impact.dependency.source_file ? ` (${impact.dependency.source_file})` : ""}
          </div>
          {impact.dependency.range_warning && (
            <p className="mt-1 text-amber-800 dark:text-amber-300">
              {impact.dependency.range_warning}
            </p>
          )}
        </div>
      )}

      <div className="grid gap-4 md:grid-cols-2">
        <div className="rounded-lg border border-red-200 bg-red-50/40 p-4 dark:border-red-900/70 dark:bg-red-950/20">
          <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
            Affects you ({affectsYouHits.length})
          </h3>
          {affectsYouHits.length === 0 ? (
            <p className="mt-2 text-xs text-slate-600 dark:text-slate-400">
              No direct AST matches found in the submitted Python files.
            </p>
          ) : (
            <ul className="mt-2 space-y-2">
              {affectsYouHits.map((entry, idx) => (
                <li
                  key={`${entry.hit.finding_id}-${entry.hit.file_path}-${entry.hit.line}-${idx}`}
                  className="rounded-md border border-slate-200 bg-white p-2.5 text-xs dark:border-slate-800 dark:bg-slate-900"
                >
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span
                      className={`rounded border px-1.5 py-0.5 text-[11px] font-medium ${entry.badgeClass}`}
                    >
                      {entry.tier}
                    </span>
                    <code className="font-semibold text-slate-900 dark:text-slate-100">
                      {entry.hit.file_path}:{entry.hit.line}
                    </code>
                    <code className="text-sky-700 dark:text-sky-300">{entry.hit.symbol}</code>
                    <span className="text-slate-500">({entry.hit.finding_id})</span>
                  </div>
                  <p className="mt-1 text-slate-700 dark:text-slate-300">{entry.hit.reason}</p>
                </li>
              ))}
            </ul>
          )}
        </div>

        <div className="rounded-lg border border-slate-200 bg-slate-50/60 p-4 dark:border-slate-800 dark:bg-slate-950/40">
          <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
            No usage found ({impact.no_usage_found.length})
          </h3>
          {impact.no_usage_found.length === 0 ? (
            <p className="mt-2 text-xs text-slate-600 dark:text-slate-400">
              No unmatched findings listed.
            </p>
          ) : (
            <ul className="mt-2 flex flex-wrap gap-1.5">
              {impact.no_usage_found.map((fid) => (
                <li
                  key={fid}
                  className="rounded-md border border-slate-200 bg-white px-2 py-0.5 font-mono text-xs text-slate-700 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300"
                >
                  {fid}
                </li>
              ))}
            </ul>
          )}
          {impact.no_usage_incomplete_note && (
            <p className="mt-2 text-xs text-amber-800 dark:text-amber-300">
              {impact.no_usage_incomplete_note}
            </p>
          )}
        </div>
      </div>

      <p className="text-xs text-slate-600 dark:text-slate-400">{impact.limits_note}</p>
    </section>
  );
}
