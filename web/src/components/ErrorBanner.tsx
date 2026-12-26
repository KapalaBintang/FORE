import { Link } from "react-router-dom";
import { ApiClientError, classifyErrorKind, type ApiErrorKind } from "../lib/api";

interface ErrorBannerProps {
  error: unknown;
  title?: string;
  onRetry?: () => void;
}

export function ErrorBanner({ error, title, onRetry }: ErrorBannerProps) {
  let kind: ApiErrorKind = "server";
  let message = "An unexpected error occurred.";
  let hint: string | undefined;
  let retryAfterSeconds: number | undefined;

  if (error instanceof ApiClientError) {
    kind = error.kind;
    message = error.message;
    hint = error.hint;
    retryAfterSeconds = error.retryAfterSeconds;
  } else if (typeof error === "string") {
    message = error;
    kind = classifyErrorKind(500, "", error);
  } else if (error instanceof Error) {
    message = error.message;
    kind = classifyErrorKind(500, "", error.message);
  }

  const headingByKind: Record<ApiErrorKind, string> = {
    quota_exhausted: "Quota or rate limit reached",
    key_rejected: "API key or provider configuration rejected",
    network: "Network error",
    not_found: "Resource not found",
    invalid_input: "Invalid request",
    server: "Analysis failed",
  };

  const resolvedTitle = title ?? headingByKind[kind];

  return (
    <div
      role="alert"
      className="rounded-xl border border-red-300 bg-red-50 p-4 text-sm text-red-950 dark:border-red-900 dark:bg-red-950/50 dark:text-red-100"
    >
      <h2 className="font-semibold">{resolvedTitle}</h2>
      <p className="mt-1">{message}</p>
      {hint && <p className="mt-1 text-xs opacity-90">{hint}</p>}
      {kind === "quota_exhausted" && (
        <p className="mt-2 text-xs">
          {retryAfterSeconds
            ? `Try again in about ${retryAfterSeconds} seconds, switch to another free model in Settings, or browse precomputed reports in the Gallery.`
            : "Wait for your quota window to reset, pick another model in Settings, or browse the precomputed Gallery."}
        </p>
      )}
      {kind === "key_rejected" && (
        <p className="mt-2 text-xs">
          Verify your provider, model ID, and API key in Settings — or clear your key to run
          deterministic signals only.
        </p>
      )}

      <div className="mt-3 flex flex-wrap gap-2">
        {onRetry && (
          <button
            type="button"
            onClick={onRetry}
            className="rounded-lg bg-red-700 px-3 py-1.5 text-xs font-medium text-white hover:bg-red-800 dark:bg-red-600 dark:hover:bg-red-500"
          >
            Retry
          </button>
        )}
        {(kind === "key_rejected" || kind === "quota_exhausted") && (
          <Link
            to="/settings"
            className="rounded-lg border border-red-400 bg-white px-3 py-1.5 text-xs font-medium text-red-900 hover:bg-red-100 dark:border-red-700 dark:bg-slate-900 dark:text-red-100 dark:hover:bg-red-950"
          >
            Open Settings
          </Link>
        )}
        <Link
          to="/gallery"
          className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-800 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
        >
          Browse Gallery
        </Link>
      </div>
    </div>
  );
}
