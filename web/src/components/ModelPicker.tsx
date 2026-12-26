import { useMemo, useState } from "react";
import { AUTO_ROUTER_MODEL_ID } from "../lib/keyStore";
import type { FreeModelInfo, ProviderOption } from "../types/api";

interface ModelPickerProps {
  provider: string;
  providerSpec?: ProviderOption;
  selectedModel: string;
  onSelectModel: (modelId: string) => void;
  models: FreeModelInfo[];
  isLoading: boolean;
  errorMessage?: string | null;
  stale?: boolean;
  onRetry?: () => void;
}

export function formatContextLength(tokens: number): string {
  if (!Number.isFinite(tokens) || tokens <= 0) {
    return "unknown ctx";
  }
  if (tokens >= 1_000_000) {
    return `${(tokens / 1_000_000).toFixed(1)}M ctx`;
  }
  if (tokens >= 1000) {
    return `${Math.round(tokens / 1000)}k ctx`;
  }
  return `${tokens} ctx`;
}

export function ModelPicker({
  provider,
  providerSpec,
  selectedModel,
  onSelectModel,
  models,
  isLoading,
  errorMessage,
  stale,
  onRetry,
}: ModelPickerProps) {
  const [filterText, setFilterText] = useState("");
  const [toolsOnly, setToolsOnly] = useState(false);

  const isOpenRouter = provider === "openrouter";
  const isAutoRouter = selectedModel.trim().toLowerCase() === AUTO_ROUTER_MODEL_ID;

  const filteredModels = useMemo(() => {
    const query = filterText.trim().toLowerCase();
    return models.filter((m) => {
      if (toolsOnly && !m.supports_tools) {
        return false;
      }
      if (query && !m.id.toLowerCase().includes(query)) {
        return false;
      }
      return true;
    });
  }, [models, filterText, toolsOnly]);

  return (
    <div className="space-y-3">
      <div>
        <label
          htmlFor="settings-model-input"
          className="block text-sm font-medium text-slate-900 dark:text-slate-100"
        >
          Model ID
        </label>
        <input
          id="settings-model-input"
          type="text"
          value={selectedModel}
          onChange={(e) => onSelectModel(e.target.value)}
          placeholder={
            providerSpec?.default_model_hint ||
            (isOpenRouter
              ? "Leave blank for server default or pick a free model below"
              : "Required for non-OpenRouter providers")
          }
          className="mt-1 block w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 placeholder:text-slate-400 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
          aria-describedby="settings-model-help"
        />
        <p id="settings-model-help" className="mt-1 text-xs text-slate-600 dark:text-slate-400">
          {isOpenRouter
            ? "Pick a free model below or enter any OpenRouter model ID. The openrouter/free auto-router is rejected for reproducibility."
            : `Enter a model ID supported by ${providerSpec?.label ?? provider} (e.g. ${
                providerSpec?.default_model_hint ?? "provider-model-id"
              }).`}
        </p>
        {isAutoRouter && (
          <p role="alert" className="mt-1 text-xs font-medium text-red-700 dark:text-red-400">
            <code>openrouter/free</code> is rejected by the API. Choose an explicit model ID instead.
          </p>
        )}
      </div>

      {isOpenRouter && (
        <div className="rounded-lg border border-slate-200 bg-slate-50 p-3 dark:border-slate-800 dark:bg-slate-900/60">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-xs font-semibold uppercase tracking-wide text-slate-700 dark:text-slate-300">
              OpenRouter free models (from GET /v1/models)
            </h3>
            {stale && (
              <span className="rounded bg-amber-100 px-2 py-0.5 text-xs font-medium text-amber-800 dark:bg-amber-950 dark:text-amber-200">
                Stale cache
              </span>
            )}
          </div>

          <div className="mt-2 flex flex-wrap items-center gap-3">
            <label htmlFor="model-filter" className="sr-only">
              Filter models
            </label>
            <input
              id="model-filter"
              type="search"
              value={filterText}
              onChange={(e) => setFilterText(e.target.value)}
              placeholder="Filter free models..."
              className="min-w-0 flex-1 rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
            />
            <label className="inline-flex items-center gap-1.5 text-xs text-slate-700 dark:text-slate-300">
              <input
                type="checkbox"
                checked={toolsOnly}
                onChange={(e) => setToolsOnly(e.target.checked)}
                className="rounded border-slate-300 text-sky-600"
              />
              Tool support only
            </label>
          </div>

          {isLoading && (
            <p className="mt-3 text-xs text-slate-600 dark:text-slate-400" role="status">
              Loading free models from <code>/v1/models</code>...
            </p>
          )}

          {errorMessage && (
            <div
              role="alert"
              className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-900 dark:border-amber-800 dark:bg-amber-950/60 dark:text-amber-100"
            >
              <span>Could not load model list ({errorMessage}). You can still type a model ID above.</span>
              {onRetry && (
                <button
                  type="button"
                  onClick={onRetry}
                  className="rounded border border-amber-600 px-2 py-0.5 font-medium hover:bg-amber-100 dark:hover:bg-amber-900"
                >
                  Retry
                </button>
              )}
            </div>
          )}

          {!isLoading && !errorMessage && filteredModels.length === 0 && (
            <p className="mt-3 text-xs text-slate-600 dark:text-slate-400">
              No models match your filter.
            </p>
          )}

          {!isLoading && filteredModels.length > 0 && (
            <ul
              aria-label="Available free models"
              className="mt-3 max-h-64 space-y-1.5 overflow-y-auto pr-1"
            >
              {filteredModels.map((model) => {
                const isSelected = selectedModel.trim() === model.id;
                return (
                  <li key={model.id}>
                    <button
                      type="button"
                      onClick={() => onSelectModel(model.id)}
                      aria-pressed={isSelected}
                      className={`flex w-full flex-wrap items-center justify-between gap-2 rounded-md border px-3 py-2 text-left text-xs transition ${
                        isSelected
                          ? "border-sky-600 bg-sky-50 text-sky-950 dark:border-sky-400 dark:bg-sky-950/60 dark:text-sky-100"
                          : "border-slate-200 bg-white text-slate-800 hover:border-slate-300 hover:bg-slate-100 dark:border-slate-800 dark:bg-slate-950 dark:text-slate-200 dark:hover:border-slate-700"
                      }`}
                    >
                      <span className="break-all font-mono font-medium">{model.id}</span>
                      <span className="flex shrink-0 flex-wrap items-center gap-1.5">
                        <span className="rounded bg-slate-200 px-1.5 py-0.5 text-[11px] font-medium text-slate-800 dark:bg-slate-800 dark:text-slate-200">
                          {formatContextLength(model.context_length)}
                        </span>
                        <span
                          className={`rounded px-1.5 py-0.5 text-[11px] font-medium ${
                            model.supports_tools
                              ? "bg-emerald-100 text-emerald-900 dark:bg-emerald-950 dark:text-emerald-200"
                              : "bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-400"
                          }`}
                        >
                          {model.supports_tools ? "Tools" : "No tools"}
                        </span>
                        {model.supports_structured_output && (
                          <span className="rounded bg-sky-100 px-1.5 py-0.5 text-[11px] font-medium text-sky-900 dark:bg-sky-950 dark:text-sky-200">
                            JSON
                          </span>
                        )}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}
