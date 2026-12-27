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
        const hay =
          `${item.package} ${item.from_version} ${item.to_version} ${item.summary}`.toLowerCase();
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
          <p className="font-mono text-xs font-semibold uppercase tracking-widest text-[#E8651A]">
            Zero LLM Calls
          </p>
          <h1 className="mt-1 font-editorial text-4xl font-normal text-[#0A0A0A] dark:text-white">
            Precomputed Upgrade Gallery
          </h1>
          <p className="mt-1.5 max-w-2xl text-sm text-black/65 dark:text-white/65">
            Browse popular Python library upgrades with zero LLM calls. Signals-only gallery
            entries analyze PyPI metadata and public AST diffs only — add your own key in Settings
            for full changelog, PR, and issue synthesis.
          </p>
        </div>
        <Link
          to="/"
          className="rounded-full bg-[#0A0A0A] px-4 py-2 text-xs font-semibold text-white transition hover:bg-[#E8651A] dark:bg-white dark:text-[#0A0A0A] dark:hover:bg-[#E8651A] dark:hover:text-white"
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
          className="min-w-0 flex-1 rounded-full border border-black/15 bg-white px-4 py-2 text-sm text-[#0A0A0A] placeholder:text-black/40 dark:border-white/15 dark:bg-[#141414] dark:text-white dark:placeholder:text-white/40"
        />

        <label htmlFor="gallery-verdict-filter" className="sr-only">
          Filter by verdict
        </label>
        <select
          id="gallery-verdict-filter"
          value={verdictFilter}
          onChange={(e) => setVerdictFilter(e.target.value as "all" | Verdict)}
          className="rounded-full border border-black/15 bg-white px-4 py-2 text-sm text-[#0A0A0A] dark:border-white/15 dark:bg-[#141414] dark:text-white"
        >
          <option value="all">All verdicts</option>
          <option value="high">High</option>
          <option value="medium">Medium</option>
          <option value="low">Low</option>
          <option value="unknown">Unknown</option>
        </select>
      </div>

      {galleryQuery.isLoading && (
        <p role="status" className="text-sm text-black/60 dark:text-white/60">
          Loading precomputed gallery...
        </p>
      )}

      {galleryQuery.isError && (
        <ErrorBanner error={galleryQuery.error} onRetry={() => void galleryQuery.refetch()} />
      )}

      {!galleryQuery.isLoading && !galleryQuery.isError && filteredItems.length === 0 && (
        <p className="rounded-2xl border border-black/10 bg-white p-6 text-sm text-black/60 dark:border-white/12 dark:bg-[#141414] dark:text-white/60">
          No gallery reports match your filter.
        </p>
      )}

      {filteredItems.length > 0 && (
        <div className="grid gap-4 md:grid-cols-2">
          {filteredItems.map((item) => (
            <article
              key={item.slug}
              className="flex flex-col justify-between space-y-3 rounded-2xl border border-black/10 bg-white p-5 shadow-xs transition hover:border-[#E8651A] dark:border-white/12 dark:bg-[#141414] dark:hover:border-[#E8651A]"
            >
              <div className="space-y-2">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <h2 className="text-base font-semibold text-[#0A0A0A] dark:text-white">
                    <Link
                      to={`/gallery/${encodeURIComponent(item.slug)}`}
                      className="hover:text-[#E8651A]"
                    >
                      <code>{item.package}</code>{" "}
                      <span className="font-mono text-sm font-normal text-black/60 dark:text-white/60">
                        {item.from_version} -&gt; {item.to_version}
                      </span>
                    </Link>
                  </h2>
                  <VerdictBadge verdict={item.verdict} mode={item.mode} />
                </div>
                <p className="line-clamp-3 text-xs leading-relaxed text-black/70 dark:text-white/70">
                  {item.summary}
                </p>
              </div>

              <div className="flex flex-wrap items-center justify-between gap-2 border-t border-black/8 pt-3 text-xs text-black/60 dark:border-white/10 dark:text-white/60">
                <span>
                  {item.finding_count} finding(s) · {item.generated_at.slice(0, 10)}
                </span>
                <Link
                  to={`/gallery/${encodeURIComponent(item.slug)}`}
                  className="font-semibold text-[#E8651A] hover:underline"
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
