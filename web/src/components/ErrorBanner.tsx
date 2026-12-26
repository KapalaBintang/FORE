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
      className="rounded-2xl border border-[#E8651A] bg-[#E8651A]/8 p-4 text-sm text-[#0A0A0A] dark:border-[#E8651A] dark:bg-[#E8651A]/15 dark:text-white"
    >
      <h2 className="font-semibold text-[#0A0A0A] dark:text-white">{resolvedTitle}</h2>
      <p className="mt-1 text-black/80 dark:text-white/85">{message}</p>
      {hint && <p className="mt-1 text-xs text-black/70 dark:text-white/70">{hint}</p>}
      {kind === "quota_exhausted" && (
        <p className="mt-2 text-xs text-black/75 dark:text-white/75">
          {retryAfterSeconds
            ? `Try again in about ${retryAfterSeconds} seconds, switch to another free model in Settings, or browse precomputed reports in the Gallery.`
            : "Wait for your quota window to reset, pick another model in Settings, or browse the precomputed Gallery."}
        </p>
      )}
      {kind === "key_rejected" && (
        <p className="mt-2 text-xs text-black/75 dark:text-white/75">
          Verify your provider, model ID, and API key in Settings — or clear your key to run
          deterministic signals only.
        </p>
      )}

      <div className="mt-3 flex flex-wrap gap-2">
        {onRetry && (
          <button
            type="button"
            onClick={onRetry}
            className="rounded-full bg-[#E8651A] px-3.5 py-1.5 text-xs font-medium text-white hover:bg-[#C85210]"
          >
            Retry
          </button>
        )}
        {(kind === "key_rejected" || kind === "quota_exhausted") && (
          <Link
            to="/settings"
            className="rounded-full border border-black/20 bg-white px-3.5 py-1.5 text-xs font-medium text-[#0A0A0A] hover:border-[#E8651A] hover:text-[#E8651A] dark:border-white/20 dark:bg-[#141414] dark:text-white"
          >
            Open Settings
          </Link>
        )}
        <Link
          to="/gallery"
          className="rounded-full border border-black/15 bg-white px-3.5 py-1.5 text-xs font-medium text-[#0A0A0A] hover:border-[#E8651A] dark:border-white/15 dark:bg-[#141414] dark:text-white"
        >
          Browse Gallery
        </Link>
      </div>
    </div>
  );
}
