import type {
  BYOKRequestHeaders,
  CreateReportRequest,
  GalleryDetailResponse,
  GalleryListResponse,
  HealthResponse,
  JobCreatedResponse,
  JobStatusResponse,
  ModelsResponse,
  PermalinkJsonResponse,
  SSECompleteEvent,
  SSEErrorEvent,
  SSENodeEvent,
  SSEStatusEvent,
} from "../types/api";

export type ApiErrorKind =
  | "quota_exhausted"
  | "key_rejected"
  | "not_found"
  | "invalid_input"
  | "network"
  | "server";

export class ApiClientError extends Error {
  readonly status: number;
  readonly code: string;
  readonly kind: ApiErrorKind;
  readonly hint?: string;
  readonly retryAfterSeconds?: number;

  constructor(opts: {
    message: string;
    status: number;
    code: string;
    kind: ApiErrorKind;
    hint?: string;
    retryAfterSeconds?: number;
  }) {
    super(opts.message);
    this.name = "ApiClientError";
    this.status = opts.status;
    this.code = opts.code;
    this.kind = opts.kind;
    this.hint = opts.hint;
    this.retryAfterSeconds = opts.retryAfterSeconds;
  }
}

export function getApiBaseUrl(): string {
  const configured = (import.meta.env.VITE_API_BASE_URL as string | undefined) ?? "";
  return configured.trim().replace(/\/+$/, "");
}

export function resolveApiUrl(path: string): string {
  if (/^https?:\/\//i.test(path)) {
    return path;
  }
  const base = getApiBaseUrl();
  const normalized = path.startsWith("/") ? path : `/${path}`;
  return `${base}${normalized}`;
}

export function scrubSecretsFromText(text: string, secrets: Array<string | undefined>): string {
  let result = text;
  for (const raw of secrets) {
    const trimmed = raw?.trim();
    if (trimmed && trimmed.length >= 4) {
      result = result.split(trimmed).join("[REDACTED]");
    }
  }
  return result;
}

export function classifyErrorKind(status: number, code: string, message: string): ApiErrorKind {
  const lower = `${code} ${message}`.toLowerCase();
  if (
    status === 429 ||
    code === "rate_limited" ||
    code === "ip_concurrency_limit" ||
    code === "server_concurrency_limit" ||
    code === "queue_full" ||
    lower.includes("quota") ||
    lower.includes("rate limit") ||
    lower.includes("too many requests")
  ) {
    return "quota_exhausted";
  }
  if (
    status === 401 ||
    status === 403 ||
    code === "invalid_llm_config" ||
    code === "not_allowed" ||
    lower.includes("api key") ||
    lower.includes("unauthorized") ||
    lower.includes("authentication") ||
    lower.includes("invalid key") ||
    lower.includes("forbidden")
  ) {
    return "key_rejected";
  }
  if (status === 404 || code === "not_found") {
    return "not_found";
  }
  if (status === 400 || status === 422 || code === "invalid_input") {
    return "invalid_input";
  }
  if (status === 0) {
    return "network";
  }
  return "server";
}

interface ParsedApiErrorPayload {
  error?: {
    code?: string;
    message?: string;
    hint?: string;
  };
  detail?: string;
}

async function requestJson<T>(
  path: string,
  options: RequestInit = {},
  secretValues: Array<string | undefined> = [],
): Promise<T> {
  const url = resolveApiUrl(path);
  let response: Response;
  try {
    response = await fetch(url, {
      ...options,
      credentials: "omit",
    });
  } catch (err) {
    const rawMsg = err instanceof Error ? err.message : "Network request failed";
    throw new ApiClientError({
      message: scrubSecretsFromText(
        `Unable to reach the API server (${rawMsg}). Check your connection and retry.`,
        secretValues,
      ),
      status: 0,
      code: "network_error",
      kind: "network",
    });
  }

  if (!response.ok) {
    let code = `http_${response.status}`;
    let message = `Request failed with status ${response.status}.`;
    let hint: string | undefined;
    try {
      const body = (await response.json()) as ParsedApiErrorPayload;
      if (body.error) {
        code = body.error.code || code;
        message = body.error.message || message;
        hint = body.error.hint;
      } else if (typeof body.detail === "string") {
        message = body.detail;
      }
    } catch {
      // Non-JSON error body
    }
    const retryHeader = response.headers.get("Retry-After");
    const retryAfterSeconds = retryHeader ? Number.parseInt(retryHeader, 10) : undefined;
    const safeMessage = scrubSecretsFromText(message, secretValues);
    const safeHint = hint ? scrubSecretsFromText(hint, secretValues) : undefined;
    throw new ApiClientError({
      message: safeMessage,
      status: response.status,
      code,
      kind: classifyErrorKind(response.status, code, safeMessage),
      hint: safeHint,
      retryAfterSeconds: Number.isFinite(retryAfterSeconds) ? retryAfterSeconds : undefined,
    });
  }

  return (await response.json()) as T;
}

export function buildBYOKHeaders(creds?: BYOKRequestHeaders): Record<string, string> {
  const headers: Record<string, string> = {};
  if (!creds) {
    return headers;
  }
  const apiKey = creds.apiKey?.trim();
  const provider = creds.provider?.trim();
  const model = creds.model?.trim();
  const baseUrl = creds.baseUrl?.trim();
  const githubToken = creds.githubToken?.trim();

  if (apiKey) {
    headers["X-LLM-Api-Key"] = apiKey;
    if (provider) {
      headers["X-LLM-Provider"] = provider;
    }
    if (model) {
      headers["X-LLM-Model"] = model;
    }
    if (baseUrl) {
      headers["X-LLM-Base-Url"] = baseUrl;
    }
  }
  if (githubToken) {
    headers["X-GitHub-Token"] = githubToken;
  }
  return headers;
}

export async function fetchHealth(): Promise<HealthResponse> {
  return requestJson<HealthResponse>("/healthz", {
    method: "GET",
    headers: { Accept: "application/json" },
  });
}

export async function fetchModels(): Promise<ModelsResponse> {
  return requestJson<ModelsResponse>("/v1/models", {
    method: "GET",
    headers: { Accept: "application/json" },
  });
}

export async function fetchGallery(): Promise<GalleryListResponse> {
  return requestJson<GalleryListResponse>("/v1/gallery", {
    method: "GET",
    headers: { Accept: "application/json" },
  });
}

export async function fetchGalleryDetail(slug: string): Promise<GalleryDetailResponse> {
  return requestJson<GalleryDetailResponse>(`/v1/gallery/${encodeURIComponent(slug)}`, {
    method: "GET",
    headers: { Accept: "application/json" },
  });
}

export async function fetchPermalinkReport(reportId: string): Promise<PermalinkJsonResponse> {
  return requestJson<PermalinkJsonResponse>(`/r/${encodeURIComponent(reportId)}`, {
    method: "GET",
    headers: { Accept: "application/json" },
  });
}

export async function createReportJob(
  payload: CreateReportRequest,
  credentials?: BYOKRequestHeaders,
): Promise<JobCreatedResponse> {
  const secretValues = [credentials?.apiKey, credentials?.githubToken];
  return requestJson<JobCreatedResponse>(
    "/v1/reports",
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        ...buildBYOKHeaders(credentials),
      },
      body: JSON.stringify(payload),
    },
    secretValues,
  );
}

export async function fetchReportJob(jobId: string): Promise<JobStatusResponse> {
  return requestJson<JobStatusResponse>(`/v1/reports/${encodeURIComponent(jobId)}`, {
    method: "GET",
    headers: { Accept: "application/json" },
  });
}

export interface ReportStreamHandlers {
  onStatus?: (event: SSEStatusEvent) => void;
  onNode?: (event: SSENodeEvent) => void;
  onComplete?: (event: SSECompleteEvent) => void;
  onErrorEvent?: (event: SSEErrorEvent) => void;
  onConnectionError?: () => void;
}

export function subscribeReportEvents(
  jobId: string,
  handlers: ReportStreamHandlers,
): () => void {
  if (typeof EventSource === "undefined") {
    handlers.onConnectionError?.();
    return () => {};
  }

  const url = resolveApiUrl(`/v1/reports/${encodeURIComponent(jobId)}/events`);
  const source = new EventSource(url);
  let closed = false;

  const close = () => {
    if (!closed) {
      closed = true;
      source.close();
    }
  };

  source.addEventListener("status", (evt) => {
    try {
      const parsed = JSON.parse((evt as MessageEvent<string>).data) as SSEStatusEvent;
      handlers.onStatus?.(parsed);
    } catch {
      // Ignore malformed SSE payloads cleanly
    }
  });

  source.addEventListener("node", (evt) => {
    try {
      const parsed = JSON.parse((evt as MessageEvent<string>).data) as SSENodeEvent;
      handlers.onNode?.(parsed);
    } catch {
      // Ignore malformed SSE payloads cleanly
    }
  });

  source.addEventListener("complete", (evt) => {
    try {
      const parsed = JSON.parse((evt as MessageEvent<string>).data) as SSECompleteEvent;
      handlers.onComplete?.(parsed);
    } finally {
      close();
    }
  });

  source.addEventListener("error", (evt) => {
    const data = (evt as MessageEvent<string>).data;
    if (typeof data === "string" && data.trim()) {
      try {
        const parsed = JSON.parse(data) as SSEErrorEvent;
        handlers.onErrorEvent?.(parsed);
      } finally {
        close();
      }
      return;
    }
    if (!closed) {
      handlers.onConnectionError?.();
    }
  });

  return close;
}
