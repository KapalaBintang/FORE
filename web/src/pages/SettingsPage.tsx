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
          <p className="font-mono text-xs font-semibold uppercase tracking-widest text-[#E8651A]">
            Ephemeral BYOK
          </p>
          <h1 className="mt-1 font-editorial text-4xl font-normal text-[#0A0A0A] dark:text-white">
            Settings (Bring Your Own Key)
          </h1>
          <p className="mt-1 text-sm text-black/65 dark:text-white/65">
            Configure your LLM provider key and optional GitHub token. Keys are sent only in HTTP
            request headers and never persisted unless you explicitly opt in below.
          </p>
        </div>
        <Link
          to="/trust"
          className="rounded-full border border-black/15 bg-white px-4 py-1.5 text-xs font-medium text-[#0A0A0A] transition hover:border-[#E8651A] hover:text-[#E8651A] dark:border-white/15 dark:bg-[#141414] dark:text-white"
        >
          How your key is handled
        </Link>
      </div>

      {clearedBanner && (
        <div
          role="status"
          className="rounded-2xl border border-[#0A0A0A] bg-[#0A0A0A] px-4 py-3 text-sm text-white dark:border-white dark:bg-white dark:text-[#0A0A0A]"
        >
          All keys and tokens were cleared from memory, sessionStorage, and localStorage.
        </div>
      )}

      <section
        aria-labelledby="provider-section-heading"
        className="space-y-5 rounded-2xl border border-black/10 bg-white p-6 shadow-xs dark:border-white/12 dark:bg-[#141414]"
      >
        <h2
          id="provider-section-heading"
          className="text-lg font-semibold text-[#0A0A0A] dark:text-white"
        >
          LLM Provider &amp; Credentials
        </h2>

        <div>
          <label
            htmlFor="settings-provider"
            className="block text-sm font-medium text-[#0A0A0A] dark:text-white"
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
            className="mt-1 block w-full rounded-xl border border-black/15 bg-[#FAF9F6] px-3 py-2 text-sm text-[#0A0A0A] dark:border-white/15 dark:bg-[#0D0D0D] dark:text-white"
          >
            {providers.map((p) => (
              <option key={p.id} value={p.id}>
                {p.label} ({p.id})
              </option>
            ))}
          </select>
          <p className="mt-1 text-xs text-black/60 dark:text-white/60">
            Endpoint: <code className="break-all">{currentProvider?.base_url}</code>
          </p>
        </div>

        <div>
          <label
            htmlFor="settings-api-key"
            className="block text-sm font-medium text-[#0A0A0A] dark:text-white"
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
              className="min-w-0 flex-1 rounded-xl border border-black/15 bg-[#FAF9F6] px-3 py-2 font-mono text-sm text-[#0A0A0A] placeholder:text-black/35 dark:border-white/15 dark:bg-[#0D0D0D] dark:text-white dark:placeholder:text-white/35"
            />
            <button
              type="button"
              onClick={() => setShowApiKey((v) => !v)}
              className="rounded-full border border-black/15 px-3.5 py-2 text-xs font-medium text-[#0A0A0A] hover:border-[#E8651A] hover:text-[#E8651A] dark:border-white/15 dark:text-white"
            >
              {showApiKey ? "Hide" : "Show"}
            </button>
          </div>
          <p className="mt-1 text-xs text-black/60 dark:text-white/60">
            Leave blank to run deterministic PyPI metadata and AST API signals only (zero LLM
            calls).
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
              className="block text-sm font-medium text-[#0A0A0A] dark:text-white"
            >
              Custom OpenAI-compatible Base URL (self-host only)
            </label>
            <input
              id="settings-base-url"
              type="url"
              value={settings.baseUrl}
              onChange={(e) => updateSettings({ baseUrl: e.target.value })}
              placeholder="http://127.0.0.1:11434/v1"
              className="mt-1 block w-full rounded-xl border border-black/15 bg-[#FAF9F6] px-3 py-2 font-mono text-sm text-[#0A0A0A] dark:border-white/15 dark:bg-[#0D0D0D] dark:text-white"
            />
          </div>
        ) : (
          <p className="rounded-xl border border-black/10 bg-[#FAF9F6] px-3.5 py-2.5 text-xs text-black/65 dark:border-white/12 dark:bg-[#0D0D0D] dark:text-white/65">
            Custom LLM base URLs are disabled in hosted mode to prevent SSRF. Deploy with{" "}
            <code>SELF_HOST=true</code> to use local or custom endpoints.
          </p>
        )}

        <div>
          <label
            htmlFor="settings-github-token"
            className="block text-sm font-medium text-[#0A0A0A] dark:text-white"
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
              className="min-w-0 flex-1 rounded-xl border border-black/15 bg-[#FAF9F6] px-3 py-2 font-mono text-sm text-[#0A0A0A] placeholder:text-black/35 dark:border-white/15 dark:bg-[#0D0D0D] dark:text-white dark:placeholder:text-white/35"
            />
            <button
              type="button"
              onClick={() => setShowGithubToken((v) => !v)}
              className="rounded-full border border-black/15 px-3.5 py-2 text-xs font-medium text-[#0A0A0A] hover:border-[#E8651A] hover:text-[#E8651A] dark:border-white/15 dark:text-white"
            >
              {showGithubToken ? "Hide" : "Show"}
            </button>
          </div>
          <p className="mt-1 text-xs text-black/60 dark:text-white/60">
            Optional fine-grained read-only token for public repositories to raise GitHub API rate
            limits during live analysis. Sent only in the <code>X-GitHub-Token</code> header.
          </p>
        </div>
      </section>

      <section
        aria-labelledby="storage-section-heading"
        className="space-y-4 rounded-2xl border border-black/10 bg-white p-6 shadow-xs dark:border-white/12 dark:bg-[#141414]"
      >
        <h2
          id="storage-section-heading"
          className="text-lg font-semibold text-[#0A0A0A] dark:text-white"
        >
          Browser Key Storage Rules
        </h2>

        <fieldset className="space-y-3">
          <legend className="sr-only">Choose how keys are stored in this browser</legend>

          <label className="flex cursor-pointer items-start gap-3 rounded-xl border border-black/10 p-3.5 hover:border-black/25 dark:border-white/12 dark:hover:border-white/25">
            <input
              type="radio"
              name="key-storage-mode"
              value="memory"
              checked={settings.storageMode === "memory"}
              onChange={() => handleStorageModeChange("memory")}
              className="mt-1 accent-[#E8651A]"
            />
            <span>
              <span className="block text-sm font-medium text-[#0A0A0A] dark:text-white">
                Memory only (default, safest)
              </span>
              <span className="block text-xs text-black/60 dark:text-white/60">
                Keys stay only in JavaScript tab memory and disappear immediately on reload or tab
                close. Nothing is written to browser storage.
              </span>
            </span>
          </label>

          <label className="flex cursor-pointer items-start gap-3 rounded-xl border border-black/10 p-3.5 hover:border-black/25 dark:border-white/12 dark:hover:border-white/25">
            <input
              type="radio"
              name="key-storage-mode"
              value="session"
              checked={settings.storageMode === "session"}
              onChange={() => handleStorageModeChange("session")}
              className="mt-1 accent-[#E8651A]"
            />
            <span>
              <span className="block text-sm font-medium text-[#0A0A0A] dark:text-white">
                This tab session (sessionStorage)
              </span>
              <span className="block text-xs text-black/60 dark:text-white/60">
                Survives page refreshes in this tab, and is cleared automatically when the tab
                closes.
              </span>
            </span>
          </label>

          <div className="rounded-xl border border-[#E8651A]/50 bg-[#E8651A]/8 p-3.5 dark:border-[#E8651A]/60 dark:bg-[#E8651A]/15">
            <label className="flex cursor-pointer items-start gap-3">
              <input
                type="checkbox"
                checked={settings.storageMode === "local"}
                onChange={(e) => handleStorageModeChange(e.target.checked ? "local" : "memory")}
                className="mt-1 accent-[#E8651A]"
              />
              <span>
                <span className="block text-sm font-medium text-[#0A0A0A] dark:text-white">
                  Remember on this device (localStorage opt-in)
                </span>
                <span className="mt-1 block text-xs text-black/75 dark:text-white/80">
                  Warning: storing API keys in <code>localStorage</code> persists them across
                  browser restarts and exposes them to anyone with access to this browser profile or
                  malicious browser extensions. Do not enable on shared devices.
                </span>
              </span>
            </label>
          </div>
        </fieldset>

        <div className="flex flex-wrap items-center justify-between gap-3 border-t border-black/8 pt-4 dark:border-white/10">
          <div className="text-xs text-black/60 dark:text-white/60">
            Status:{" "}
            <strong className="text-[#0A0A0A] dark:text-white">
              {hasApiKey ? `LLM key set (${settings.storageMode})` : "No LLM key (signals-only)"}
            </strong>
            {hasGithubToken ? " · GitHub token set" : ""}
          </div>
          <button
            type="button"
            onClick={handleClearKeys}
            className="rounded-full border border-[#E8651A] bg-[#E8651A]/10 px-4 py-2 text-xs font-semibold text-[#E8651A] transition hover:bg-[#E8651A] hover:text-white"
          >
            Clear key and tokens
          </button>
        </div>
      </section>
    </div>
  );
}
