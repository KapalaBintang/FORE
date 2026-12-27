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
          className="block text-sm font-medium text-[#0A0A0A] dark:text-white"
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
          className="mt-1 block w-full rounded-xl border border-black/15 bg-white px-3 py-2 text-sm text-[#0A0A0A] placeholder:text-black/35 dark:border-white/15 dark:bg-[#0D0D0D] dark:text-white dark:placeholder:text-white/35"
          aria-describedby="settings-model-help"
        />
        <p id="settings-model-help" className="mt-1 text-xs text-black/60 dark:text-white/60">
          {isOpenRouter
            ? "Pick a free model below or enter any OpenRouter model ID. The openrouter/free auto-router is rejected for reproducibility."
            : `Enter a model ID supported by ${providerSpec?.label ?? provider} (e.g. ${
                providerSpec?.default_model_hint ?? "provider-model-id"
              }).`}
        </p>
        {isAutoRouter && (
          <p role="alert" className="mt-1 text-xs font-medium text-[#E8651A]">
            <code>openrouter/free</code> is rejected by the API. Choose an explicit model ID instead.
          </p>
        )}
      </div>

      {isOpenRouter && (
        <div className="rounded-xl border border-black/10 bg-[#FAF9F6] p-3.5 dark:border-white/12 dark:bg-[#0D0D0D]">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-xs font-semibold uppercase tracking-wide text-black/70 dark:text-white/70">
              OpenRouter free models (from GET /v1/models)
            </h3>
            {stale && (
              <span className="rounded-full bg-[#E8651A]/15 px-2.5 py-0.5 text-xs font-medium text-[#E8651A]">
                Stale cache
              </span>
            )}
          </div>

          <div className="mt-2.5 flex flex-wrap items-center gap-3">
            <label htmlFor="model-filter" className="sr-only">
              Filter models
            </label>
            <input
              id="model-filter"
              type="search"
              value={filterText}
              onChange={(e) => setFilterText(e.target.value)}
              placeholder="Filter free models..."
              className="min-w-0 flex-1 rounded-full border border-black/15 bg-white px-3 py-1.5 text-xs text-[#0A0A0A] dark:border-white/15 dark:bg-[#141414] dark:text-white"
            />
            <label className="inline-flex items-center gap-1.5 text-xs text-black/75 dark:text-white/75">
              <input
                type="checkbox"
                checked={toolsOnly}
                onChange={(e) => setToolsOnly(e.target.checked)}
                className="rounded border-black/30 accent-[#E8651A]"
              />
              Tool support only
            </label>
          </div>

          {isLoading && (
            <p className="mt-3 text-xs text-black/60 dark:text-white/60" role="status">
              Loading free models from <code>/v1/models</code>...
            </p>
          )}

          {errorMessage && (
            <div
              role="alert"
              className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[#E8651A] bg-[#E8651A]/10 px-3 py-2 text-xs text-[#0A0A0A] dark:text-white"
            >
              <span>Could not load model list ({errorMessage}). You can still type a model ID above.</span>
              {onRetry && (
                <button
                  type="button"
                  onClick={onRetry}
                  className="rounded-full border border-[#E8651A] px-2.5 py-0.5 font-medium text-[#E8651A] hover:bg-[#E8651A] hover:text-white"
                >
                  Retry
                </button>
              )}
            </div>
          )}

          {!isLoading && !errorMessage && filteredModels.length === 0 && (
            <p className="mt-3 text-xs text-black/60 dark:text-white/60">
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
                      className={`flex w-full flex-wrap items-center justify-between gap-2 rounded-xl border px-3 py-2 text-left text-xs transition ${
                        isSelected
                          ? "border-[#E8651A] bg-[#E8651A]/10 text-[#0A0A0A] dark:bg-[#E8651A]/20 dark:text-white"
                          : "border-black/10 bg-white text-[#0A0A0A] hover:border-black/30 dark:border-white/12 dark:bg-[#141414] dark:text-white dark:hover:border-white/30"
                      }`}
                    >
                      <span className="break-all font-mono font-medium">{model.id}</span>
                      <span className="flex shrink-0 flex-wrap items-center gap-1.5">
                        <span className="rounded-full bg-black/6 px-2 py-0.5 text-[11px] font-medium text-black/80 dark:bg-white/10 dark:text-white/80">
                          {formatContextLength(model.context_length)}
                        </span>
                        <span
                          className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${
                            model.supports_tools
                              ? "bg-[#0A0A0A] text-white dark:bg-white dark:text-[#0A0A0A]"
                              : "bg-black/5 text-black/50 dark:bg-white/8 dark:text-white/50"
                          }`}
                        >
                          {model.supports_tools ? "Tools" : "No tools"}
                        </span>
                        {model.supports_structured_output && (
                          <span className="rounded-full bg-[#E8651A]/15 px-2 py-0.5 text-[11px] font-medium text-[#E8651A]">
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
