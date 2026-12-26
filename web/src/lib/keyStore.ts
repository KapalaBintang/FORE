import type { BYOKRequestHeaders, ProviderOption } from "../types/api";

export type KeyStorageMode = "memory" | "session" | "local";

export interface KeySettingsState {
  storageMode: KeyStorageMode;
  provider: string;
  apiKey: string;
  model: string;
  baseUrl: string;
  githubToken: string;
}

export const SESSION_STORAGE_KEY = "ura_byok_session_v1";
export const LOCAL_STORAGE_KEY = "ura_byok_local_v1";
export const AUTO_ROUTER_MODEL_ID = "openrouter/free";

export const FALLBACK_PROVIDERS: ProviderOption[] = [
  {
    id: "openrouter",
    label: "OpenRouter",
    base_url: "https://openrouter.ai/api/v1",
    default_model_hint: "nvidia/nemotron-3.5-super-vl:free",
  },
  {
    id: "openai",
    label: "OpenAI",
    base_url: "https://api.openai.com/v1",
    default_model_hint: "gpt-4o-mini",
  },
  {
    id: "groq",
    label: "Groq",
    base_url: "https://api.groq.com/openai/v1",
    default_model_hint: "llama-3.3-70b-versatile",
  },
  {
    id: "together",
    label: "Together AI",
    base_url: "https://api.together.xyz/v1",
    default_model_hint: "meta-llama/Meta-Llama-3.1-70B-Instruct-Turbo",
  },
  {
    id: "fireworks",
    label: "Fireworks AI",
    base_url: "https://api.fireworks.ai/inference/v1",
    default_model_hint: "accounts/fireworks/models/llama-v3p3-70b-instruct",
  },
  {
    id: "mistral",
    label: "Mistral AI",
    base_url: "https://api.mistral.ai/v1",
    default_model_hint: "mistral-small-latest",
  },
];

export function defaultKeySettings(): KeySettingsState {
  return {
    storageMode: "memory",
    provider: "openrouter",
    apiKey: "",
    model: "",
    baseUrl: "",
    githubToken: "",
  };
}

function safeGetStorage(kind: "session" | "local"): Storage | null {
  try {
    return kind === "session" ? window.sessionStorage : window.localStorage;
  } catch {
    return null;
  }
}

function parseStoredPayload(raw: string | null, storageMode: KeyStorageMode): KeySettingsState | null {
  if (!raw) {
    return null;
  }
  try {
    const parsed = JSON.parse(raw) as Partial<KeySettingsState>;
    return {
      storageMode,
      provider: typeof parsed.provider === "string" && parsed.provider ? parsed.provider : "openrouter",
      apiKey: typeof parsed.apiKey === "string" ? parsed.apiKey : "",
      model: typeof parsed.model === "string" ? parsed.model : "",
      baseUrl: typeof parsed.baseUrl === "string" ? parsed.baseUrl : "",
      githubToken: typeof parsed.githubToken === "string" ? parsed.githubToken : "",
    };
  } catch {
    return null;
  }
}

export function loadPersistedKeySettings(): KeySettingsState {
  const session = safeGetStorage("session");
  const fromSession = parseStoredPayload(session?.getItem(SESSION_STORAGE_KEY) ?? null, "session");
  if (fromSession) {
    return fromSession;
  }

  const local = safeGetStorage("local");
  const fromLocal = parseStoredPayload(local?.getItem(LOCAL_STORAGE_KEY) ?? null, "local");
  if (fromLocal) {
    return fromLocal;
  }

  return defaultKeySettings();
}

export function persistKeySettings(state: KeySettingsState): void {
  const session = safeGetStorage("session");
  const local = safeGetStorage("local");

  const payload = JSON.stringify({
    provider: state.provider,
    apiKey: state.apiKey,
    model: state.model,
    baseUrl: state.baseUrl,
    githubToken: state.githubToken,
  });

  if (state.storageMode === "memory") {
    session?.removeItem(SESSION_STORAGE_KEY);
    local?.removeItem(LOCAL_STORAGE_KEY);
    return;
  }

  if (state.storageMode === "session") {
    local?.removeItem(LOCAL_STORAGE_KEY);
    session?.setItem(SESSION_STORAGE_KEY, payload);
    return;
  }

  // Explicit opt-in "local" persistence
  session?.removeItem(SESSION_STORAGE_KEY);
  local?.setItem(LOCAL_STORAGE_KEY, payload);
}

export function clearAllStoredKeys(): void {
  safeGetStorage("session")?.removeItem(SESSION_STORAGE_KEY);
  safeGetStorage("local")?.removeItem(LOCAL_STORAGE_KEY);
}

export function toRequestHeaders(
  state: KeySettingsState,
  opts?: { selfHost?: boolean },
): BYOKRequestHeaders {
  return {
    apiKey: state.apiKey.trim() || undefined,
    provider: state.provider.trim() || undefined,
    model: state.model.trim() || undefined,
    baseUrl: opts?.selfHost ? state.baseUrl.trim() || undefined : undefined,
    githubToken: state.githubToken.trim() || undefined,
  };
}
