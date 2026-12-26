import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Link } from "react-router-dom";
import { ModelPicker } from "../components/ModelPicker";
import { useKeySettings } from "../context/KeyContext";
import { fetchModels } from "../lib/api";
import { FALLBACK_PROVIDERS, type KeyStorageMode } from "../lib/keyStore";

export function SettingsPage() {
  const { settings, hasApiKey, hasGithubToken, updateSettings, setStorageMode, clearKeys } =
    useKeySettings();
  const [showApiKey, setShowApiKey] = useState(false);
  const [showGithubToken, setShowGithubToken] = useState(false);
  const [clearedBanner, setClearedBanner] = useState(false);

  const modelsQuery = useQuery({
    queryKey: ["models"],
    queryFn: fetchModels,
    staleTime: 5 * 60 * 1000,
    retry: 1,
  });

  const providers = modelsQuery.data?.providers?.length
    ? modelsQuery.data.providers
    : FALLBACK_PROVIDERS;
  const currentProvider = providers.find((p) => p.id === settings.provider) ?? providers[0];
  const isSelfHost = Boolean(modelsQuery.data?.self_host);

  const handleStorageModeChange = (mode: KeyStorageMode) => {
    setClearedBanner(false);
    setStorageMode(mode);
  };

  const handleClearKeys = () => {
    clearKeys();
    setClearedBanner(true);
  };

  return (
    <div className="mx-auto max-w-3xl space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-slate-100">
            Settings (Bring Your Own Key)
          </h1>
          <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">
            Configure your LLM provider key and optional GitHub token. Keys are sent only in HTTP
            request headers and never persisted unless you explicitly opt in below.
          </p>
        </div>
        <Link
          to="/trust"
          className="rounded-lg border border-slate-300 px-3 py-1.5 text-sm font-medium text-slate-800 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
        >
          How your key is handled
        </Link>
      </div>

      {clearedBanner && (
        <div
          role="status"
          className="rounded-lg border border-emerald-300 bg-emerald-50 px-4 py-3 text-sm text-emerald-900 dark:border-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-100"
        >
          All keys and tokens were cleared from memory, sessionStorage, and localStorage.
        </div>
      )}

      <section
        aria-labelledby="provider-section-heading"
        className="space-y-5 rounded-xl border border-slate-200 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900"
      >
        <h2
          id="provider-section-heading"
          className="text-lg font-semibold text-slate-900 dark:text-slate-100"
        >
          LLM Provider &amp; Credentials
        </h2>

        <div>
          <label
            htmlFor="settings-provider"
            className="block text-sm font-medium text-slate-900 dark:text-slate-100"
          >
            Provider (allowlist)
          </label>
          <select
            id="settings-provider"
            value={settings.provider}
            onChange={(e) => {
              setClearedBanner(false);
              updateSettings({ provider: e.target.value, model: "" });
            }}
            className="mt-1 block w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
          >
            {providers.map((p) => (
              <option key={p.id} value={p.id}>
                {p.label} ({p.id})
              </option>
            ))}
          </select>
          <p className="mt-1 text-xs text-slate-600 dark:text-slate-400">
            Endpoint: <code className="break-all">{currentProvider?.base_url}</code>
          </p>
        </div>

        <div>
          <label
            htmlFor="settings-api-key"
            className="block text-sm font-medium text-slate-900 dark:text-slate-100"
          >
            LLM API Key (optional)
          </label>
          <div className="mt-1 flex gap-2">
            <input
              id="settings-api-key"
              type={showApiKey ? "text" : "password"}
              autoComplete="off"
              spellCheck={false}
              value={settings.apiKey}
              onChange={(e) => {
                setClearedBanner(false);
                updateSettings({ apiKey: e.target.value });
              }}
              placeholder="sk-or-v1-... or provider API key"
              className="min-w-0 flex-1 rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-sm text-slate-900 placeholder:text-slate-400 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
            />
            <button
              type="button"
              onClick={() => setShowApiKey((v) => !v)}
              className="rounded-lg border border-slate-300 px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
            >
              {showApiKey ? "Hide" : "Show"}
            </button>
          </div>
          <p className="mt-1 text-xs text-slate-600 dark:text-slate-400">
            Leave blank to run deterministic PyPI metadata and AST API signals only (zero LLM calls).
          </p>
        </div>

        <ModelPicker
          provider={settings.provider}
          providerSpec={currentProvider}
          selectedModel={settings.model}
          onSelectModel={(modelId) => {
            setClearedBanner(false);
            updateSettings({ model: modelId });
          }}
          models={modelsQuery.data?.models ?? []}
          isLoading={modelsQuery.isLoading}
          errorMessage={modelsQuery.error ? modelsQuery.error.message : null}
          stale={modelsQuery.data?.stale}
          onRetry={() => void modelsQuery.refetch()}
        />

        {isSelfHost ? (
          <div>
            <label
              htmlFor="settings-base-url"
              className="block text-sm font-medium text-slate-900 dark:text-slate-100"
            >
              Custom OpenAI-compatible Base URL (self-host only)
            </label>
            <input
              id="settings-base-url"
              type="url"
              value={settings.baseUrl}
              onChange={(e) => updateSettings({ baseUrl: e.target.value })}
              placeholder="http://127.0.0.1:11434/v1"
              className="mt-1 block w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
            />
          </div>
        ) : (
          <p className="rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs text-slate-600 dark:border-slate-800 dark:bg-slate-950 dark:text-slate-400">
            Custom LLM base URLs are disabled in hosted mode to prevent SSRF. Deploy with{" "}
            <code>SELF_HOST=true</code> to use local or custom endpoints.
          </p>
        )}

        <div>
          <label
            htmlFor="settings-github-token"
            className="block text-sm font-medium text-slate-900 dark:text-slate-100"
          >
            GitHub Token (optional)
          </label>
          <div className="mt-1 flex gap-2">
            <input
              id="settings-github-token"
              type={showGithubToken ? "text" : "password"}
              autoComplete="off"
              spellCheck={false}
              value={settings.githubToken}
              onChange={(e) => {
                setClearedBanner(false);
                updateSettings({ githubToken: e.target.value });
              }}
              placeholder="github_pat_... (read-only public access)"
              className="min-w-0 flex-1 rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-sm text-slate-900 placeholder:text-slate-400 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
            />
            <button
              type="button"
              onClick={() => setShowGithubToken((v) => !v)}
              className="rounded-lg border border-slate-300 px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
            >
              {showGithubToken ? "Hide" : "Show"}
            </button>
          </div>
          <p className="mt-1 text-xs text-slate-600 dark:text-slate-400">
            Optional fine-grained read-only token for public repositories to raise GitHub API rate
            limits during live analysis. Sent only in the <code>X-GitHub-Token</code> header.
          </p>
        </div>
      </section>

      <section
        aria-labelledby="storage-section-heading"
        className="space-y-4 rounded-xl border border-slate-200 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900"
      >
        <h2
          id="storage-section-heading"
          className="text-lg font-semibold text-slate-900 dark:text-slate-100"
        >
          Browser Key Storage Rules
        </h2>

        <fieldset className="space-y-3">
          <legend className="sr-only">Choose how keys are stored in this browser</legend>

          <label className="flex cursor-pointer items-start gap-3 rounded-lg border border-slate-200 p-3 hover:bg-slate-50 dark:border-slate-800 dark:hover:bg-slate-800/60">
            <input
              type="radio"
              name="key-storage-mode"
              value="memory"
              checked={settings.storageMode === "memory"}
              onChange={() => handleStorageModeChange("memory")}
              className="mt-1"
            />
            <span>
              <span className="block text-sm font-medium text-slate-900 dark:text-slate-100">
                Memory only (default, safest)
              </span>
              <span className="block text-xs text-slate-600 dark:text-slate-400">
                Keys stay only in JavaScript tab memory and disappear immediately on reload or tab
                close. Nothing is written to browser storage.
              </span>
            </span>
          </label>

          <label className="flex cursor-pointer items-start gap-3 rounded-lg border border-slate-200 p-3 hover:bg-slate-50 dark:border-slate-800 dark:hover:bg-slate-800/60">
            <input
              type="radio"
              name="key-storage-mode"
              value="session"
              checked={settings.storageMode === "session"}
              onChange={() => handleStorageModeChange("session")}
              className="mt-1"
            />
            <span>
              <span className="block text-sm font-medium text-slate-900 dark:text-slate-100">
                This tab session (sessionStorage)
              </span>
              <span className="block text-xs text-slate-600 dark:text-slate-400">
                Survives page refreshes in this tab, and is cleared automatically when the tab
                closes.
              </span>
            </span>
          </label>

          <div className="rounded-lg border border-amber-300 bg-amber-50/70 p-3 dark:border-amber-800 dark:bg-amber-950/30">
            <label className="flex cursor-pointer items-start gap-3">
              <input
                type="checkbox"
                checked={settings.storageMode === "local"}
                onChange={(e) => handleStorageModeChange(e.target.checked ? "local" : "memory")}
                className="mt-1"
              />
              <span>
                <span className="block text-sm font-medium text-amber-950 dark:text-amber-100">
                  Remember on this device (localStorage opt-in)
                </span>
                <span className="mt-1 block text-xs text-amber-900 dark:text-amber-200">
                  Warning: storing API keys in <code>localStorage</code> persists them across
                  browser restarts and exposes them to anyone with access to this browser profile or
                  malicious browser extensions. Do not enable on shared devices.
                </span>
              </span>
            </label>
          </div>
        </fieldset>

        <div className="flex flex-wrap items-center justify-between gap-3 border-t border-slate-200 pt-4 dark:border-slate-800">
          <div className="text-xs text-slate-600 dark:text-slate-400">
            Status:{" "}
            <strong className="text-slate-900 dark:text-slate-100">
              {hasApiKey ? `LLM key set (${settings.storageMode})` : "No LLM key (signals-only)"}
            </strong>
            {hasGithubToken ? " · GitHub token set" : ""}
          </div>
          <button
            type="button"
            onClick={handleClearKeys}
            className="rounded-lg border border-red-300 bg-red-50 px-3.5 py-2 text-sm font-medium text-red-800 hover:bg-red-100 dark:border-red-800 dark:bg-red-950/60 dark:text-red-200 dark:hover:bg-red-900/60"
          >
            Clear key and tokens
          </button>
        </div>
      </section>
    </div>
  );
}
