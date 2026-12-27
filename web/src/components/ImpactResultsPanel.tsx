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
      badgeClass: "bg-[#E8651A] text-white border-[#E8651A]",
      hit,
    })),
    ...impact.uses_affected_symbol.map((hit) => ({
      tier: "Uses affected symbol" as const,
      badgeClass:
        "bg-[#E8651A]/15 text-[#0A0A0A] border-[#E8651A] dark:bg-[#E8651A]/25 dark:text-white",
      hit,
    })),
    ...impact.check_manually.map((hit) => ({
      tier: "Check manually" as const,
      badgeClass:
        "bg-black/6 text-[#0A0A0A] border-black/20 dark:bg-white/10 dark:text-white dark:border-white/20",
      hit,
    })),
  ];

  return (
    <section
      aria-labelledby="impact-results-heading"
      className="space-y-4 rounded-2xl border border-black/10 bg-white p-5 shadow-xs dark:border-white/12 dark:bg-[#141414]"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2
          id="impact-results-heading"
          className="text-lg font-semibold text-[#0A0A0A] dark:text-white"
        >
          Impact Scan Results
        </h2>
        <span className="text-xs text-black/60 dark:text-white/60">
          {impact.coverage.files_scanned} file(s) scanned
          {impact.coverage.files_skipped > 0
            ? ` · ${impact.coverage.files_skipped} skipped`
            : ""}
        </span>
      </div>

      {impact.dependency && (
        <div className="rounded-xl border border-black/10 bg-[#FAF9F6] px-3.5 py-2.5 text-xs dark:border-white/12 dark:bg-[#0D0D0D]">
          <div className="font-medium text-[#0A0A0A] dark:text-white">
            Dependency check:{" "}
            <code>
              {impact.dependency.package}
              {impact.dependency.specifier ?? ""}
            </code>
            {impact.dependency.source_file ? ` (${impact.dependency.source_file})` : ""}
          </div>
          {impact.dependency.range_warning && (
            <p className="mt-1 font-medium text-[#E8651A]">{impact.dependency.range_warning}</p>
          )}
        </div>
      )}

      <div className="grid gap-4 md:grid-cols-2">
        <div className="rounded-xl border border-[#E8651A]/40 bg-[#E8651A]/6 p-4 dark:border-[#E8651A]/50 dark:bg-[#E8651A]/10">
          <h3 className="text-sm font-semibold text-[#0A0A0A] dark:text-white">
            Affects you ({affectsYouHits.length})
          </h3>
          {affectsYouHits.length === 0 ? (
            <p className="mt-2 text-xs text-black/60 dark:text-white/60">
              No direct AST matches found in the submitted Python files.
            </p>
          ) : (
            <ul className="mt-2 space-y-2">
              {affectsYouHits.map((entry, idx) => (
                <li
                  key={`${entry.hit.finding_id}-${entry.hit.file_path}-${entry.hit.line}-${idx}`}
                  className="rounded-xl border border-black/10 bg-white p-2.5 text-xs dark:border-white/12 dark:bg-[#141414]"
                >
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span
                      className={`rounded-full border px-2 py-0.5 text-[11px] font-medium ${entry.badgeClass}`}
                    >
                      {entry.tier}
                    </span>
                    <code className="font-semibold text-[#0A0A0A] dark:text-white">
                      {entry.hit.file_path}:{entry.hit.line}
                    </code>
                    <code className="text-[#E8651A]">{entry.hit.symbol}</code>
                    <span className="text-black/50 dark:text-white/50">
                      ({entry.hit.finding_id})
                    </span>
                  </div>
                  <p className="mt-1 text-black/75 dark:text-white/75">{entry.hit.reason}</p>
                </li>
              ))}
            </ul>
          )}
        </div>

        <div className="rounded-xl border border-black/10 bg-[#FAF9F6] p-4 dark:border-white/12 dark:bg-[#0D0D0D]">
          <h3 className="text-sm font-semibold text-[#0A0A0A] dark:text-white">
            No usage found ({impact.no_usage_found.length})
          </h3>
          {impact.no_usage_found.length === 0 ? (
            <p className="mt-2 text-xs text-black/60 dark:text-white/60">
              No unmatched findings listed.
            </p>
          ) : (
            <ul className="mt-2 flex flex-wrap gap-1.5">
              {impact.no_usage_found.map((fid) => (
                <li
                  key={fid}
                  className="rounded-full border border-black/15 bg-white px-2.5 py-0.5 font-mono text-xs text-black/75 dark:border-white/15 dark:bg-[#141414] dark:text-white/80"
                >
                  {fid}
                </li>
              ))}
            </ul>
          )}
          {impact.no_usage_incomplete_note && (
            <p className="mt-2 text-xs font-medium text-[#E8651A]">
              {impact.no_usage_incomplete_note}
            </p>
          )}
        </div>
      </div>

      <p className="text-xs text-black/60 dark:text-white/60">{impact.limits_note}</p>
    </section>
  );
}
