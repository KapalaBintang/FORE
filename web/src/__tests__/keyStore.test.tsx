import { QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createQueryClient } from "../App";
import { KeyProvider } from "../context/KeyContext";
import { createReportJob } from "../lib/api";
import {
  clearAllStoredKeys,
  LOCAL_STORAGE_KEY,
  SESSION_STORAGE_KEY,
} from "../lib/keyStore";
import { SettingsPage } from "../pages/SettingsPage";

function renderSettings() {
  const qc = createQueryClient();
  return render(
    <QueryClientProvider client={qc}>
      <KeyProvider>
        <MemoryRouter initialEntries={["/settings"]}>
          <SettingsPage />
        </MemoryRouter>
      </KeyProvider>
    </QueryClientProvider>,
  );
}

describe("BYOK key storage rules", () => {
  beforeEach(() => {
    clearAllStoredKeys();
    window.sessionStorage.clear();
    window.localStorage.clear();
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            provider: "openrouter",
            self_host: false,
            cache_hit: true,
            stale: false,
            models: [
              {
                id: "nvidia/nemotron-3.5-super-vl:free",
                context_length: 131072,
                supports_tools: true,
                supports_structured_output: true,
              },
            ],
            providers: [
              {
                id: "openrouter",
                label: "OpenRouter",
                base_url: "https://openrouter.ai/api/v1",
                default_model_hint: "nvidia/nemotron-3.5-super-vl:free",
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      ),
    );
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    clearAllStoredKeys();
  });

  it("keeps keys strictly in memory by default without touching sessionStorage or localStorage", async () => {
    const user = userEvent.setup();
    renderSettings();

    const keyInput = screen.getByLabelText(/LLM API Key/i);
    await user.type(keyInput, "sk-sentinel-memory-only-12345");

    expect(window.sessionStorage.getItem(SESSION_STORAGE_KEY)).toBeNull();
    expect(window.localStorage.getItem(LOCAL_STORAGE_KEY)).toBeNull();
    expect(screen.getByText(/LLM key set \(memory\)/i)).toBeInTheDocument();
  });

  it("persists to sessionStorage only when chosen and wipes localStorage", async () => {
    const user = userEvent.setup();
    renderSettings();

    await user.type(screen.getByLabelText(/LLM API Key/i), "sk-sentinel-session-12345");
    await user.click(screen.getByLabelText(/This tab session \(sessionStorage\)/i));

    expect(window.sessionStorage.getItem(SESSION_STORAGE_KEY)).toContain(
      "sk-sentinel-session-12345",
    );
    expect(window.localStorage.getItem(LOCAL_STORAGE_KEY)).toBeNull();
  });

  it("persists to localStorage only behind explicit remember-on-device opt-in and clears all stores on clear", async () => {
    const user = userEvent.setup();
    renderSettings();

    await user.type(screen.getByLabelText(/LLM API Key/i), "sk-sentinel-local-12345");
    await user.type(screen.getByLabelText(/GitHub Token/i), "ghp_sentinel_token_999");
    await user.click(screen.getByLabelText(/Remember on this device \(localStorage opt-in\)/i));

    expect(window.localStorage.getItem(LOCAL_STORAGE_KEY)).toContain("sk-sentinel-local-12345");
    expect(window.localStorage.getItem(LOCAL_STORAGE_KEY)).toContain("ghp_sentinel_token_999");
    expect(window.sessionStorage.getItem(SESSION_STORAGE_KEY)).toBeNull();

    await user.click(screen.getByRole("button", { name: /Clear key and tokens/i }));

    expect(window.localStorage.getItem(LOCAL_STORAGE_KEY)).toBeNull();
    expect(window.sessionStorage.getItem(SESSION_STORAGE_KEY)).toBeNull();
    expect(screen.getByLabelText(/LLM API Key/i)).toHaveValue("");
    expect(screen.getByLabelText(/GitHub Token/i)).toHaveValue("");
  });

  it("sends keys only in HTTP headers and scrubs secrets from error messages", async () => {
    const secretKey = "sk-sentinel-never-leak-77777";
    const ghToken = "ghp_sentinel_never_leak_88888";
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          error: {
            code: "invalid_llm_config",
            message: `Upstream rejected key ${secretKey} with token ${ghToken}`,
          },
        }),
        { status: 401, headers: { "Content-Type": "application/json" } },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      createReportJob(
        { package: "httpx", from_version: "0.27.0", to_version: "0.28.0" },
        {
          apiKey: secretKey,
          provider: "openrouter",
          model: "nvidia/nemotron-3.5-super-vl:free",
          githubToken: ghToken,
        },
      ),
    ).rejects.toThrow(/\[REDACTED\]/);

    const [calledUrl, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(calledUrl).toBe("/v1/reports");
    expect(calledUrl).not.toContain(secretKey);
    expect(calledUrl).not.toContain(ghToken);
    const headers = init.headers as Record<string, string>;
    expect(headers["X-LLM-Api-Key"]).toBe(secretKey);
    expect(headers["X-GitHub-Token"]).toBe(ghToken);
  });
});
