import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { ErrorBanner } from "../components/ErrorBanner";
import { VerdictBadge } from "../components/VerdictBadge";
import { fetchGallery } from "../lib/api";
import type { Verdict } from "../types/api";

export function GalleryPage() {
  const [search, setSearch] = useState("");
  const [verdictFilter, setVerdictFilter] = useState<"all" | Verdict>("all");

  const galleryQuery = useQuery({
    queryKey: ["gallery"],
    queryFn: fetchGallery,
    staleTime: 5 * 60 * 1000,
    retry: 1,
  });

  const filteredItems = useMemo(() => {
    const items = galleryQuery.data?.items ?? [];
    const q = search.trim().toLowerCase();
    return items.filter((item) => {
      if (verdictFilter !== "all" && item.verdict !== verdictFilter) {
        return false;
      }
      if (q) {
        const hay = `${item.package} ${item.from_version} ${item.to_version} ${item.summary}`.toLowerCase();
        if (!hay.includes(q)) {
          return false;
        }
      }
      return true;
    });
  }, [galleryQuery.data, search, verdictFilter]);

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-slate-100">
            Precomputed Upgrade Gallery
          </h1>
          <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">
            Browse popular Python library upgrades with zero LLM calls. Signals-only gallery
            entries analyze PyPI metadata and public AST diffs only — add your own key in Settings
            for full changelog, PR, and issue synthesis.
          </p>
        </div>
        <Link
          to="/"
          className="rounded-lg bg-sky-700 px-3.5 py-2 text-xs font-semibold text-white hover:bg-sky-800 dark:bg-sky-500 dark:text-slate-950"
        >
          Run custom check
        </Link>
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <label htmlFor="gallery-search" className="sr-only">
          Search gallery packages
        </label>
        <input
          id="gallery-search"
          type="search"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          placeholder="Search packages (e.g. httpx, flask, django)..."
          className="min-w-0 flex-1 rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
        />

        <label htmlFor="gallery-verdict-filter" className="sr-only">
          Filter by verdict
        </label>
        <select
          id="gallery-verdict-filter"
          value={verdictFilter}
          onChange={(e) => setVerdictFilter(e.target.value as "all" | Verdict)}
          className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
        >
          <option value="all">All verdicts</option>
          <option value="high">High</option>
          <option value="medium">Medium</option>
          <option value="low">Low</option>
          <option value="unknown">Unknown</option>
        </select>
      </div>

      {galleryQuery.isLoading && (
        <p role="status" className="text-sm text-slate-600 dark:text-slate-400">
          Loading precomputed gallery...
        </p>
      )}

      {galleryQuery.isError && (
        <ErrorBanner error={galleryQuery.error} onRetry={() => void galleryQuery.refetch()} />
      )}

      {!galleryQuery.isLoading && !galleryQuery.isError && filteredItems.length === 0 && (
        <p className="rounded-xl border border-slate-200 bg-white p-6 text-sm text-slate-600 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-400">
          No gallery reports match your filter.
        </p>
      )}

      {filteredItems.length > 0 && (
        <div className="grid gap-4 md:grid-cols-2">
          {filteredItems.map((item) => (
            <article
              key={item.slug}
              className="flex flex-col justify-between space-y-3 rounded-xl border border-slate-200 bg-white p-5 shadow-xs transition hover:border-sky-300 dark:border-slate-800 dark:bg-slate-900 dark:hover:border-sky-700"
            >
              <div className="space-y-2">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <h2 className="text-base font-semibold text-slate-900 dark:text-slate-100">
                    <Link
                      to={`/gallery/${encodeURIComponent(item.slug)}`}
                      className="hover:underline"
                    >
                      <code>{item.package}</code>{" "}
                      <span className="font-mono text-sm font-normal text-slate-600 dark:text-slate-400">
                        {item.from_version} -&gt; {item.to_version}
                      </span>
                    </Link>
                  </h2>
                  <VerdictBadge verdict={item.verdict} mode={item.mode} />
                </div>
                <p className="line-clamp-3 text-xs leading-relaxed text-slate-700 dark:text-slate-300">
                  {item.summary}
                </p>
              </div>

              <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 pt-3 text-xs text-slate-600 dark:border-slate-800 dark:text-slate-400">
                <span>
                  {item.finding_count} finding(s) · {item.generated_at.slice(0, 10)}
                </span>
                <Link
                  to={`/gallery/${encodeURIComponent(item.slug)}`}
                  className="font-semibold text-sky-700 hover:underline dark:text-sky-400"
                >
                  Inspect report -&gt;
                </Link>
              </div>
            </article>
          ))}
        </div>
      )}
    </div>
  );
}
