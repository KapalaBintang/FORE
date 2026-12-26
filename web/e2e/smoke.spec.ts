import { expect, test } from "@playwright/test";

const MOCK_REPORT = {
  package: "httpx",
  from_version: "0.27.0",
  to_version: "0.28.0",
  mode: "agent+signals",
  verdict: "high",
  summary:
    "Removed deprecated `proxies` parameter from `httpx.Client`. <script>window.__xss=1</script> ![blocked](https://evil.example/pixel.png)",
  verification: "ran",
  signals_status: "ok",
  finding_counts: { deterministic: 1, llm: 0, total: 1 },
  findings: [
    {
      id: "sig-api-1",
      category: "signature_changed",
      severity: "high",
      description: "Removed `proxies` parameter from `httpx.Client.__init__`.",
      affected_symbols: ["httpx.Client.__init__"],
      evidence: ["https://github.com/encode/httpx/pull/3305"],
      evidence_ids: ["ev-1"],
      supporting_evidence: [],
      supporting_evidence_ids: [],
      confidence: "high",
      deterministic: true,
      unsupported: false,
    },
  ],
  large_file_changes: [],
  regressions: [],
  recommended_steps: ["Replace proxies= with proxy= or mounts=."],
  step_grounding: [],
  coverage: {
    sources_found: ["mapped_tags", "releases", "changelog", "compare"],
    sources_missing: [],
    is_low_coverage: false,
    truncated: false,
    truncation_notes: [],
  },
  not_found: ["No additional undocumented deprecations identified."],
  impact: null,
};

test("browses gallery and completes a mocked BYOK live check over SSE", async ({ page }) => {
  let capturedApiKeyHeader: string | undefined;
  let capturedRequestUrl: string | undefined;

  await page.route("**/healthz", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        status: "ok",
        version: "0.11.0",
        mode: "hosted",
        gallery_count: 1,
        queue_depth: 0,
        active_jobs: 0,
      }),
    });
  });

  await page.route("**/v1/models", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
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
    });
  });

  await page.route("**/v1/gallery", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        total: 1,
        items: [
          {
            slug: "httpx-0.27.0-0.28.0",
            package: "httpx",
            from_version: "0.27.0",
            to_version: "0.28.0",
            verdict: "high",
            mode: "signals-only",
            finding_count: 1,
            generated_at: "2026-12-26",
            summary: "Signals-only deterministic report for httpx.",
            permalink_url: "/r/httpx-0.27.0-0.28.0",
            badge_url: "/badge/httpx-0.27.0-0.28.0.svg",
            api_url: "/v1/gallery/httpx-0.27.0-0.28.0",
          },
        ],
      }),
    });
  });

  await page.route("**/v1/gallery/httpx-0.27.0-0.28.0", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        slug: "httpx-0.27.0-0.28.0",
        generated_at: "2026-12-26",
        permalink_url: "/r/httpx-0.27.0-0.28.0",
        badge_url: "/badge/httpx-0.27.0-0.28.0.svg",
        report: { ...MOCK_REPORT, mode: "signals-only" },
      }),
    });
  });

  await page.route("**/v1/reports", async (route) => {
    capturedApiKeyHeader = route.request().headers()["x-llm-api-key"];
    capturedRequestUrl = route.request().url();
    await route.fulfill({
      status: 202,
      contentType: "application/json",
      body: JSON.stringify({
        id: "job-e2e-1",
        status: "queued",
        mode: "agent",
        created_at: "2026-12-26T12:00:00Z",
        status_url: "/v1/reports/job-e2e-1",
        events_url: "/v1/reports/job-e2e-1/events",
        permalink_url: "/r/job-e2e-1",
        badge_url: "/badge/job-e2e-1.svg",
      }),
    });
  });

  let jobPollCount = 0;
  await page.route("**/v1/reports/job-e2e-1/events", async (route) => {
    const sseBody = [
      'event: status\ndata: {"job_id":"job-e2e-1","status":"running","mode":"agent"}\n\n',
      'event: node\ndata: {"job_id":"job-e2e-1","node":"signals","status":"ran","requests_used":0,"elapsed_s":0.3}\n\n',
      'event: complete\ndata: {"job_id":"job-e2e-1","status":"completed","verdict":"high","report_url":"/v1/reports/job-e2e-1","permalink_url":"/r/job-e2e-1","badge_url":"/badge/job-e2e-1.svg"}\n\n',
    ].join("");
    await route.fulfill({
      status: 200,
      headers: { "Content-Type": "text/event-stream" },
      body: sseBody,
    });
  });

  await page.route("**/v1/reports/job-e2e-1", async (route) => {
    jobPollCount += 1;
    const isCompleted = jobPollCount >= 2;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        id: "job-e2e-1",
        package: "httpx",
        from_version: "0.27.0",
        to_version: "0.28.0",
        status: isCompleted ? "completed" : "running",
        mode: "agent",
        created_at: "2026-12-26T12:00:00Z",
        completed_at: isCompleted ? "2026-12-26T12:00:02Z" : null,
        report: isCompleted ? MOCK_REPORT : null,
        permalink_url: "/r/job-e2e-1",
        badge_url: "/badge/job-e2e-1.svg",
      }),
    });
  });

  // 1. Browse Gallery
  await page.goto("/gallery");
  await expect(page.getByRole("heading", { name: /Precomputed Upgrade Gallery/i })).toBeVisible();
  await page.getByRole("link", { name: /Inspect report/i }).click();
  await expect(
    page.getByText(/Signals-only report: changelog, PR, and issue text were NOT analyzed/i),
  ).toBeVisible();

  // 2. Configure BYOK key in memory-only mode on Settings
  await page.getByRole("link", { name: "Settings", exact: true }).click();
  await page.getByLabel(/LLM API Key/i).fill("sk-e2e-memory-sentinel-123");
  await page.getByText("nvidia/nemotron-3.5-super-vl:free").click();

  const storedKeys = await page.evaluate(() => ({
    session: window.sessionStorage.getItem("ura_byok_session_v1"),
    local: window.localStorage.getItem("ura_byok_local_v1"),
  }));
  expect(storedKeys.session).toBeNull();
  expect(storedKeys.local).toBeNull();

  // 3. Submit a live check from Home and view the SSE -> completed report
  await page.getByRole("link", { name: "Check", exact: true }).click();
  await page.getByRole("button", { name: /Fill form/i }).first().click();
  await page.getByRole("button", { name: /Run Upgrade Check/i }).click();

  await expect(page.getByRole("heading", { name: /Findings \(1\)/i })).toBeVisible();
  expect(capturedApiKeyHeader).toBe("sk-e2e-memory-sentinel-123");
  expect(capturedRequestUrl).not.toContain("sk-e2e-memory-sentinel-123");

  // Verify markdown sanitization in the rendered report (no script execution, no remote img)
  const xssRan = await page.evaluate(
    () => (window as unknown as { __xss?: number }).__xss ?? null,
  );
  expect(xssRan).toBeNull();
  await expect(page.locator("article img")).toHaveCount(0);
});
