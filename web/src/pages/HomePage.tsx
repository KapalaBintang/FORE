import { useMutation, useQuery } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";
import { ErrorBanner } from "../components/ErrorBanner";
import { ImpactScanForm, type SourceSnippet } from "../components/ImpactScanForm";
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

export function HomePage() {
  const navigate = useNavigate();
  const { hasApiKey, settings, getRequestHeaders } = useKeySettings();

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

  return (
    <div className="space-y-8">
      <section className="space-y-2">
        <h1 className="text-3xl font-bold tracking-tight text-slate-900 dark:text-slate-100">
          Check Python Package Upgrade Risk
        </h1>
        <p className="max-w-3xl text-sm text-slate-600 dark:text-slate-400">
          Analyze PyPI metadata, public AST diffs, GitHub releases, changelogs, merged PRs, and
          post-release issues to surface cited breaking changes before you bump a dependency.
        </p>
      </section>

      {!hasApiKey && (
        <div
          role="note"
          className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-300 bg-amber-50 p-4 text-sm text-amber-950 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-100"
        >
          <div className="max-w-2xl">
            <p className="font-semibold">Running without an LLM key (deterministic signals only)</p>
            <p className="mt-1 text-xs">
              You can still run checks right now — the server will compute deterministic PyPI
              metadata and AST public API diffs with zero LLM calls (changelog, PR, and issue text
              will not be analyzed). For full agentic reports, add your own key or browse the
              precomputed gallery.
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            <Link
              to="/settings"
              className="rounded-lg bg-amber-900 px-3 py-1.5 text-xs font-semibold text-white hover:bg-amber-800 dark:bg-amber-500 dark:text-slate-950 dark:hover:bg-amber-400"
            >
              Add API Key
            </Link>
            <Link
              to="/gallery"
              className="rounded-lg border border-amber-400 bg-white px-3 py-1.5 text-xs font-semibold text-amber-950 hover:bg-amber-100 dark:border-amber-700 dark:bg-slate-900 dark:text-amber-100"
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
          className="space-y-5 rounded-xl border border-slate-200 bg-white p-5 shadow-xs lg:col-span-2 dark:border-slate-800 dark:bg-slate-900"
        >
          <div className="grid gap-4 sm:grid-cols-3">
            <div>
              <label
                htmlFor="check-package"
                className="block text-sm font-medium text-slate-900 dark:text-slate-100"
              >
                Package (PyPI)
              </label>
              <input
                id="check-package"
                type="text"
                required
                value={pkg}
                onChange={(e) => setPkg(e.target.value)}
                placeholder="httpx"
                className="mt-1 block w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 placeholder:text-slate-400 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              />
            </div>

            <div>
              <label
                htmlFor="check-from"
                className="block text-sm font-medium text-slate-900 dark:text-slate-100"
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
                className="mt-1 block w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-sm text-slate-900 placeholder:text-slate-400 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              />
            </div>

            <div>
              <label
                htmlFor="check-to"
                className="block text-sm font-medium text-slate-900 dark:text-slate-100"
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
                className="mt-1 block w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-sm text-slate-900 placeholder:text-slate-400 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              />
            </div>
          </div>

          <div className="grid gap-4 sm:grid-cols-2">
            <div>
              <label
                htmlFor="check-repo"
                className="block text-sm font-medium text-slate-900 dark:text-slate-100"
              >
                GitHub repo override (optional)
              </label>
              <input
                id="check-repo"
                type="text"
                value={repo}
                onChange={(e) => setRepo(e.target.value)}
                placeholder="owner/repo (auto-detected from PyPI)"
                className="mt-1 block w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 placeholder:text-slate-400 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              />
            </div>

            <div className="flex items-end pb-2">
              <label className="inline-flex cursor-pointer items-center gap-2 text-xs text-slate-700 dark:text-slate-300">
                <input
                  type="checkbox"
                  checked={signalsEnabled}
                  onChange={(e) => setSignalsEnabled(e.target.checked)}
                  className="rounded border-slate-300"
                />
                Include deterministic PyPI metadata &amp; AST API signals
              </label>
            </div>
          </div>

          <div className="border-t border-slate-200 pt-4 dark:border-slate-800">
            <button
              type="button"
              onClick={() => setShowImpact((v) => !v)}
              aria-expanded={showImpact}
              className="text-sm font-medium text-sky-700 hover:text-sky-900 dark:text-sky-400 dark:hover:text-sky-200"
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
              className="rounded-lg border border-red-300 bg-red-50 px-3 py-2 text-xs font-medium text-red-900 dark:border-red-900 dark:bg-red-950/60 dark:text-red-200"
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
            <p className="text-xs text-slate-600 dark:text-slate-400">
              Mode:{" "}
              <strong className="text-slate-900 dark:text-slate-100">
                {hasApiKey
                  ? `Full BYOK agent (${settings.provider}${settings.model ? ` · ${settings.model}` : ""})`
                  : "Deterministic signals-only"}
              </strong>
            </p>
            <button
              type="submit"
              disabled={submitMutation.isPending}
              className="rounded-lg bg-sky-700 px-5 py-2.5 text-sm font-semibold text-white hover:bg-sky-800 disabled:opacity-60 dark:bg-sky-500 dark:text-slate-950 dark:hover:bg-sky-400"
            >
              {submitMutation.isPending ? "Submitting..." : "Run Upgrade Check"}
            </button>
          </div>
        </form>

        <aside
          aria-labelledby="examples-heading"
          className="space-y-3 rounded-xl border border-slate-200 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900"
        >
          <h2
            id="examples-heading"
            className="text-base font-semibold text-slate-900 dark:text-slate-100"
          >
            Example Cases
          </h2>
          <p className="text-xs text-slate-600 dark:text-slate-400">
            Pre-fill the form to run a live check, or jump straight to a precomputed gallery report.
          </p>
          <ul className="space-y-2.5">
            {EXAMPLE_CASES.map((ex) => (
              <li
                key={ex.slug}
                className="rounded-lg border border-slate-200 bg-slate-50 p-3 dark:border-slate-800 dark:bg-slate-950"
              >
                <div className="font-mono text-xs font-semibold text-slate-900 dark:text-slate-100">
                  {ex.package} {ex.from} -&gt; {ex.to}
                </div>
                <p className="mt-1 text-xs text-slate-600 dark:text-slate-400">{ex.blurb}</p>
                <div className="mt-2 flex flex-wrap gap-2">
                  <button
                    type="button"
                    onClick={() => fillExample(ex)}
                    className="rounded border border-slate-300 bg-white px-2 py-1 text-[11px] font-medium text-slate-800 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
                  >
                    Fill form
                  </button>
                  <Link
                    to={`/gallery/${encodeURIComponent(ex.slug)}`}
                    className="rounded border border-sky-300 bg-sky-50 px-2 py-1 text-[11px] font-medium text-sky-900 hover:bg-sky-100 dark:border-sky-800 dark:bg-sky-950/60 dark:text-sky-200"
                  >
                    View gallery report
                  </Link>
                </div>
              </li>
            ))}
          </ul>
        </aside>
      </div>
    </div>
  );
}
