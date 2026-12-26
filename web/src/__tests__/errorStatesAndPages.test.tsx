import { QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AppRoutes, createQueryClient } from "../App";
import { ErrorBanner } from "../components/ErrorBanner";
import { KeyProvider } from "../context/KeyContext";
import { ApiClientError } from "../lib/api";

function renderAppAt(route: string) {
  const qc = createQueryClient();
  return render(
    <QueryClientProvider client={qc}>
      <KeyProvider>
        <MemoryRouter initialEntries={[route]}>
          <AppRoutes />
        </MemoryRouter>
      </KeyProvider>
    </QueryClientProvider>,
  );
}

describe("ErrorBanner states", () => {
  it("renders quota exhausted state with retry guidance and Settings link", async () => {
    const user = userEvent.setup();
    const onRetry = vi.fn();
    const err = new ApiClientError({
      message: "Per-IP rate limit exceeded.",
      status: 429,
      code: "rate_limited",
      kind: "quota_exhausted",
      retryAfterSeconds: 45,
    });

    render(
      <MemoryRouter>
        <ErrorBanner error={err} onRetry={onRetry} />
      </MemoryRouter>,
    );

    expect(screen.getByText(/Quota or rate limit reached/i)).toBeInTheDocument();
    expect(screen.getByText(/about 45 seconds/i)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Open Settings/i })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Retry/i }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("renders key rejected state with link to Settings", () => {
    const err = new ApiClientError({
      message: "Provider rejected the API key.",
      status: 401,
      code: "invalid_llm_config",
      kind: "key_rejected",
    });

    render(
      <MemoryRouter>
        <ErrorBanner error={err} />
      </MemoryRouter>,
    );

    expect(screen.getByText(/API key or provider configuration rejected/i)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Open Settings/i })).toBeInTheDocument();
  });

  it("renders network error with retry action", async () => {
    const user = userEvent.setup();
    const onRetry = vi.fn();
    const err = new ApiClientError({
      message: "Unable to reach the API server.",
      status: 0,
      code: "network_error",
      kind: "network",
    });

    render(
      <MemoryRouter>
        <ErrorBanner error={err} onRetry={onRetry} />
      </MemoryRouter>,
    );

    expect(screen.getByText(/Network error/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Retry/i }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });
});

describe("Routes, Home signals-only banner, and Model picker", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("shows no-key signals-only banner on Home and fills form from example cases", async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            status: "ok",
            version: "0.10.0",
            mode: "hosted",
            gallery_count: 16,
            queue_depth: 0,
            active_jobs: 0,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      ),
    );

    renderAppAt("/");
    expect(
      screen.getByText(/Running without an LLM key \(deterministic signals only\)/i),
    ).toBeInTheDocument();

    const fillButtons = screen.getAllByRole("button", { name: /Fill form/i });
    await user.click(fillButtons[0]);
    expect(screen.getByLabelText(/Package \(PyPI\)/i)).toHaveValue("httpx");
    expect(screen.getByLabelText(/From version/i)).toHaveValue("0.27.0");
    expect(screen.getByLabelText(/To version/i)).toHaveValue("0.28.0");
  });

  it("loads models from /v1/models showing context length and tool support", async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            provider: "openrouter",
            self_host: false,
            cache_hit: false,
            stale: false,
            models: [
              {
                id: "nvidia/nemotron-3.5-super-vl:free",
                context_length: 131072,
                supports_tools: true,
                supports_structured_output: true,
              },
              {
                id: "example/no-tools-model:free",
                context_length: 32768,
                supports_tools: false,
                supports_structured_output: false,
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

    renderAppAt("/settings");
    await waitFor(() => {
      expect(screen.getByText("nvidia/nemotron-3.5-super-vl:free")).toBeInTheDocument();
    });
    expect(screen.getByText("131k ctx")).toBeInTheDocument();
    expect(screen.getByText("Tools")).toBeInTheDocument();

    await user.click(screen.getByText("nvidia/nemotron-3.5-super-vl:free"));
    expect(screen.getByLabelText(/Model ID/i)).toHaveValue("nvidia/nemotron-3.5-super-vl:free");
  });

  it("renders Trust page and 404 page", () => {
    const trust = renderAppAt("/trust");
    expect(screen.getByText(/How Your Key and Code Are Handled/i)).toBeInTheDocument();
    trust.unmount();

    renderAppAt("/this-route-does-not-exist");
    expect(screen.getByText(/Page not found/i)).toBeInTheDocument();
  });
});
