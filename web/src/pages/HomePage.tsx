import { useMutation, useQuery } from "@tanstack/react-query";
import { useRef, useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";
import { ErrorBanner } from "../components/ErrorBanner";
import { ImpactScanForm, type SourceSnippet } from "../components/ImpactScanForm";
import { LandingHero } from "../components/LandingHero";
import { useKeySettings } from "../context/KeyContext";
import { createReportJob, fetchHealth } from "../lib/api";

interface ExampleCase {
  slug: string;
  package: string;
  from: string;
  to: string;
  blurb: string;
}

const EXAMPLE_CASES: ExampleCase[] = [
  {
    slug: "httpx-0.27.0-0.28.0",
    package: "httpx",
    from: "0.27.0",
    to: "0.28.0",
    blurb: "Removed proxies argument and deprecated client options",
  },
  {
    slug: "flask-2.3.3-3.0.0",
    package: "flask",
    from: "2.3.3",
    to: "3.0.0",
    blurb: "Major release removing deprecated decorators and helpers",
  },
  {
    slug: "requests-2.31.0-2.32.0",
    package: "requests",
    from: "2.31.0",
    to: "2.32.0",
    blurb: "TLS verification adapter refactor and regressions",
  },
  {
    slug: "rich-13.7.0-13.7.1",
    package: "rich",
    from: "13.7.0",
    to: "13.7.1",
    blurb: "Patch release control case",
  },
];

const THREE_MODES = [
  {
    num: "01",
    title: "Browser BYOK & Gallery",
    body: "Browse 16 precomputed reports or run deterministic signals with zero key. Add your own key in memory for full agentic synthesis.",
  },
  {
    num: "02",
    title: "Self-Host on Localhost",
    body: "Run API, built UI, and Postgres on 127.0.0.1 with one command. Keep keys in .env and point to local OpenAI-compatible models.",
  },
  {
    num: "03",
    title: "Agent Skill + MCP",
    body: "Connect 11 read-only MCP tools and SKILL.md directly to your own coding agent — zero LLM keys shared with any server.",
  },
];

export function HomePage() {
  const navigate = useNavigate();
  const { hasApiKey, settings, getRequestHeaders } = useKeySettings();
  const formSectionRef = useRef<HTMLElement | null>(null);
  const pkgInputRef = useRef<HTMLInputElement | null>(null);

  const [pkg, setPkg] = useState("");
  const [fromVersion, setFromVersion] = useState("");
  const [toVersion, setToVersion] = useState("");
  const [repo, setRepo] = useState("");
  const [signalsEnabled, setSignalsEnabled] = useState(true);
  const [showImpact, setShowImpact] = useState(false);
  const [requirementsText, setRequirementsText] = useState("");
  const [sourceSnippets, setSourceSnippets] = useState<SourceSnippet[]>([]);
  const [storeImpact, setStoreImpact] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);

  const healthQuery = useQuery({
    queryKey: ["health"],
    queryFn: fetchHealth,
    staleTime: 60_000,
    retry: 0,
  });

  const isSelfHost = healthQuery.data?.mode === "self-host";

  const submitMutation = useMutation({
    mutationFn: async () => {
      const sourceFiles: Record<string, string> = {};
      for (const snippet of sourceSnippets) {
        const name = snippet.filename.trim();
        if (name && snippet.content.trim()) {
          sourceFiles[name] = snippet.content;
        }
      }
      return createReportJob(
        {
          package: pkg.trim(),
          from_version: fromVersion.trim(),
          to_version: toVersion.trim(),
          repo: repo.trim() || null,
          requirements_text: requirementsText.trim() || null,
          source_files: Object.keys(sourceFiles).length > 0 ? sourceFiles : null,
          store_impact: storeImpact,
          signals_enabled: signalsEnabled,
        },
        getRequestHeaders({ selfHost: isSelfHost }),
      );
    },
    onSuccess: (created) => {
      navigate(`/report/${encodeURIComponent(created.id)}`, {
        state: {
          created,
          package: pkg.trim(),
          fromVersion: fromVersion.trim(),
          toVersion: toVersion.trim(),
        },
      });
    },
  });

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!pkg.trim() || !fromVersion.trim() || !toVersion.trim()) {
      setFormError("Please enter a PyPI package name, a from version, and a to version.");
      return;
    }
    setFormError(null);
    submitMutation.mutate();
  };

  const fillExample = (ex: ExampleCase) => {
    setPkg(ex.package);
    setFromVersion(ex.from);
    setToVersion(ex.to);
    setFormError(null);
  };

  const scrollToCheckForm = () => {
    formSectionRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
    pkgInputRef.current?.focus();
  };

  return (
    <div className="space-y-12">
      <LandingHero
        onStartCheck={scrollToCheckForm}
        galleryCount={healthQuery.data?.gallery_count ?? 16}
      />

      {/* Editorial 3-Mode Feature Row */}
      <section aria-label="Ways to run Upgrade Risk Analyst" className="grid gap-4 md:grid-cols-3">
        {THREE_MODES.map((item) => (
          <div
            key={item.num}
            className="rounded-2xl border border-black/10 bg-white p-5 shadow-xs dark:border-white/12 dark:bg-[#141414]"
          >
            <span className="font-mono text-xs font-bold text-[#E8651A]">{item.num}</span>
            <h2 className="mt-2 font-editorial text-xl font-normal text-[#0A0A0A] dark:text-white">
              {item.title}
            </h2>
            <p className="mt-1.5 text-xs leading-relaxed text-black/65 dark:text-white/65">
              {item.body}
            </p>
          </div>
        ))}
      </section>

      {/* Interactive Check Section */}
      <section
        id="check-form"
        ref={formSectionRef}
        aria-labelledby="check-form-heading"
        className="space-y-6 scroll-mt-24"
      >
        <div className="flex flex-wrap items-end justify-between gap-3">
          <div>
            <p className="font-mono text-xs font-semibold uppercase tracking-widest text-[#E8651A]">
              Live Analysis
            </p>
            <h2
              id="check-form-heading"
              className="mt-1 font-editorial text-3xl font-normal text-[#0A0A0A] sm:text-4xl dark:text-white"
            >
              Check a Python package upgrade
            </h2>
          </div>
          <p className="max-w-md text-xs text-black/60 dark:text-white/60">
            Enter a PyPI package and two versions, or pick an example case to run immediately.
          </p>
        </div>

        {!hasApiKey && (
          <div
            role="note"
            className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-[#E8651A]/45 bg-[#E8651A]/8 p-4 text-sm text-[#0A0A0A] dark:border-[#E8651A]/55 dark:bg-[#E8651A]/14 dark:text-white"
          >
            <div className="max-w-2xl">
              <p className="font-semibold">
                Running without an LLM key (deterministic signals only)
              </p>
              <p className="mt-1 text-xs text-black/75 dark:text-white/80">
                You can still run checks right now — the server will compute deterministic PyPI
                metadata and AST public API diffs with zero LLM calls (changelog, PR, and issue
                text will not be analyzed). For full agentic reports, add your own key or browse
                the precomputed gallery.
              </p>
            </div>
            <div className="flex flex-wrap gap-2">
              <Link
                to="/settings"
                className="rounded-full bg-[#0A0A0A] px-4 py-1.5 text-xs font-semibold text-white transition hover:bg-[#E8651A] dark:bg-white dark:text-[#0A0A0A] dark:hover:bg-[#E8651A] dark:hover:text-white"
              >
                Add API Key
              </Link>
              <Link
                to="/gallery"
                className="rounded-full border border-black/20 bg-white px-4 py-1.5 text-xs font-semibold text-[#0A0A0A] transition hover:border-[#E8651A] hover:text-[#E8651A] dark:border-white/20 dark:bg-[#141414] dark:text-white"
              >
                Browse Gallery
              </Link>
            </div>
          </div>
        )}

        <div className="grid gap-6 lg:grid-cols-3">
          <form
            onSubmit={handleSubmit}
            noValidate
            className="space-y-5 rounded-2xl border border-black/10 bg-white p-6 shadow-xs lg:col-span-2 dark:border-white/12 dark:bg-[#141414]"
          >
            <div className="grid gap-4 sm:grid-cols-3">
              <div>
                <label
                  htmlFor="check-package"
                  className="block text-sm font-medium text-[#0A0A0A] dark:text-white"
                >
                  Package (PyPI)
                </label>
                <input
                  ref={pkgInputRef}
                  id="check-package"
                  type="text"
                  required
                  value={pkg}
                  onChange={(e) => setPkg(e.target.value)}
                  placeholder="httpx"
                  className="mt-1 block w-full rounded-xl border border-black/15 bg-[#FAF9F6] px-3 py-2 text-sm text-[#0A0A0A] placeholder:text-black/35 dark:border-white/15 dark:bg-[#0D0D0D] dark:text-white dark:placeholder:text-white/35"
                />
              </div>

              <div>
                <label
                  htmlFor="check-from"
                  className="block text-sm font-medium text-[#0A0A0A] dark:text-white"
                >
                  From version
                </label>
                <input
                  id="check-from"
                  type="text"
                  required
                  value={fromVersion}
                  onChange={(e) => setFromVersion(e.target.value)}
                  placeholder="0.27.0"
                  className="mt-1 block w-full rounded-xl border border-black/15 bg-[#FAF9F6] px-3 py-2 font-mono text-sm text-[#0A0A0A] placeholder:text-black/35 dark:border-white/15 dark:bg-[#0D0D0D] dark:text-white dark:placeholder:text-white/35"
                />
              </div>

              <div>
                <label
                  htmlFor="check-to"
                  className="block text-sm font-medium text-[#0A0A0A] dark:text-white"
                >
                  To version
                </label>
                <input
                  id="check-to"
                  type="text"
                  required
                  value={toVersion}
                  onChange={(e) => setToVersion(e.target.value)}
                  placeholder="0.28.0"
                  className="mt-1 block w-full rounded-xl border border-black/15 bg-[#FAF9F6] px-3 py-2 font-mono text-sm text-[#0A0A0A] placeholder:text-black/35 dark:border-white/15 dark:bg-[#0D0D0D] dark:text-white dark:placeholder:text-white/35"
                />
              </div>
            </div>

            <div className="grid gap-4 sm:grid-cols-2">
              <div>
                <label
                  htmlFor="check-repo"
                  className="block text-sm font-medium text-[#0A0A0A] dark:text-white"
                >
                  GitHub repo override (optional)
                </label>
                <input
                  id="check-repo"
                  type="text"
                  value={repo}
                  onChange={(e) => setRepo(e.target.value)}
                  placeholder="owner/repo (auto-detected from PyPI)"
                  className="mt-1 block w-full rounded-xl border border-black/15 bg-[#FAF9F6] px-3 py-2 font-mono text-xs text-[#0A0A0A] placeholder:text-black/35 dark:border-white/15 dark:bg-[#0D0D0D] dark:text-white dark:placeholder:text-white/35"
                />
              </div>

              <div className="flex items-end pb-2">
                <label className="inline-flex cursor-pointer items-center gap-2 text-xs text-black/75 dark:text-white/75">
                  <input
                    type="checkbox"
                    checked={signalsEnabled}
                    onChange={(e) => setSignalsEnabled(e.target.checked)}
                    className="rounded border-black/30 accent-[#E8651A]"
                  />
                  Include deterministic PyPI metadata &amp; AST API signals
                </label>
              </div>
            </div>

            <div className="border-t border-black/8 pt-4 dark:border-white/10">
              <button
                type="button"
                onClick={() => setShowImpact((v) => !v)}
                aria-expanded={showImpact}
                className="text-sm font-medium text-[#E8651A] hover:text-[#C85210] dark:hover:text-[#FF8B42]"
              >
                {showImpact
                  ? "- Hide optional impact scan (requirements / Python source)"
                  : "+ Add optional impact scan (paste requirements.txt or Python source)"}
              </button>
              {showImpact && (
                <div className="mt-3">
                  <ImpactScanForm
                    requirementsText={requirementsText}
                    onRequirementsChange={setRequirementsText}
                    sourceSnippets={sourceSnippets}
                    onSourceSnippetsChange={setSourceSnippets}
                    storeImpact={storeImpact}
                    onStoreImpactChange={setStoreImpact}
                  />
                </div>
              )}
            </div>

            {formError && (
              <p
                role="alert"
                className="rounded-xl border border-[#E8651A] bg-[#E8651A]/10 px-3.5 py-2 text-xs font-medium text-[#0A0A0A] dark:text-white"
              >
                {formError}
              </p>
            )}

            {submitMutation.isError && (
              <ErrorBanner
                error={submitMutation.error}
                onRetry={() => submitMutation.mutate()}
              />
            )}

            <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
              <p className="text-xs text-black/60 dark:text-white/60">
                Mode:{" "}
                <strong className="text-[#0A0A0A] dark:text-white">
                  {hasApiKey
                    ? `Full BYOK agent (${settings.provider}${settings.model ? ` · ${settings.model}` : ""})`
                    : "Deterministic signals-only"}
                </strong>
              </p>
              <button
                type="submit"
                disabled={submitMutation.isPending}
                className="rounded-full bg-[#0A0A0A] px-6 py-2.5 text-sm font-semibold text-white transition hover:bg-[#E8651A] disabled:opacity-60 dark:bg-white dark:text-[#0A0A0A] dark:hover:bg-[#E8651A] dark:hover:text-white"
              >
                {submitMutation.isPending ? "Submitting..." : "Run Upgrade Check"}
              </button>
            </div>
          </form>

          <aside
            aria-labelledby="examples-heading"
            className="space-y-3 rounded-2xl border border-black/10 bg-white p-5 shadow-xs dark:border-white/12 dark:bg-[#141414]"
          >
            <h3
              id="examples-heading"
              className="font-editorial text-xl font-normal text-[#0A0A0A] dark:text-white"
            >
              Example Cases
            </h3>
            <p className="text-xs text-black/60 dark:text-white/60">
              Pre-fill the form to run a live check, or jump straight to a precomputed gallery
              report.
            </p>
            <ul className="space-y-2.5">
              {EXAMPLE_CASES.map((ex) => (
                <li
                  key={ex.slug}
                  className="rounded-xl border border-black/10 bg-[#FAF9F6] p-3 dark:border-white/12 dark:bg-[#0D0D0D]"
                >
                  <div className="font-mono text-xs font-semibold text-[#0A0A0A] dark:text-white">
                    {ex.package} {ex.from} -&gt; {ex.to}
                  </div>
                  <p className="mt-1 text-xs text-black/60 dark:text-white/60">{ex.blurb}</p>
                  <div className="mt-2.5 flex flex-wrap gap-2">
                    <button
                      type="button"
                      onClick={() => fillExample(ex)}
                      className="rounded-full border border-black/15 bg-white px-2.5 py-1 text-[11px] font-medium text-[#0A0A0A] transition hover:border-[#E8651A] hover:text-[#E8651A] dark:border-white/15 dark:bg-[#141414] dark:text-white"
                    >
                      Fill form
                    </button>
                    <Link
                      to={`/gallery/${encodeURIComponent(ex.slug)}`}
                      className="rounded-full bg-[#0A0A0A] px-2.5 py-1 text-[11px] font-medium text-white transition hover:bg-[#E8651A] dark:bg-white dark:text-[#0A0A0A] dark:hover:bg-[#E8651A] dark:hover:text-white"
                    >
                      View gallery report
                    </Link>
                  </div>
                </li>
              ))}
            </ul>
          </aside>
        </div>
      </section>
    </div>
  );
}
