# Public API Reference (Stage 10)

The Upgrade Risk Analyst public API is a **read-only** FastAPI service (`app/api/main.py`) that supports:
- Precomputed static gallery reports (zero LLM calls)
- Deterministic signals-only analysis when no user API key is provided (zero LLM calls)
- Ephemeral bring-your-own-key (**BYOK**) agent reports with Server-Sent Events (SSE) progress streaming
- Shareable permalinks (`/r/{id}`) and SVG verdict badges (`/badge/{id}.svg`)

OpenAPI JSON is served at `/openapi.json` and interactive docs at `/docs`.

Start locally with:
```bash
uv run repo-analyst serve --host 127.0.0.1 --port 8000
```

---

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/healthz` | Service health, mode (`hosted` / `self-host`), gallery count, and queue depth |
| `GET` | `/v1/models` | Cached OpenRouter `:free` models and allowlisted hosted providers |
| `GET` | `/v1/gallery` | List precomputed popular upgrade reports (zero LLM calls) |
| `GET` | `/v1/gallery/{slug}` | Retrieve a single precomputed gallery report |
| `POST` | `/v1/reports` | Submit an upgrade analysis job (`202 Accepted`) |
| `GET` | `/v1/reports/{id}` | Poll job status (`queued`, `running`, `completed`, `failed`) and final report |
| `GET` | `/v1/reports/{id}/events` | Stream LangGraph node updates over Server-Sent Events (`text/event-stream`) |
| `GET` | `/r/{id}` | Shareable permalink (safe HTML by default, or JSON with `Accept: application/json`) |
| `GET` | `/badge/{id}.svg` | Shields-style SVG badge showing verdict and date (`YYYY-MM-DD`) |

---

## Request Headers (BYOK)

User-supplied credentials travel **only in HTTP headers** (never in URL query parameters; query parameters named `api_key`, `token`, `secret`, etc. are rejected with `400 secret_in_query`).

| Header | Required | Notes |
| --- | --- | --- |
| `X-LLM-Api-Key` | Optional | User LLM provider key. When omitted, the server runs **deterministic PyPI metadata + AST API signals only** (zero LLM calls) and includes an explanatory `notice`. |
| `X-LLM-Provider` | Optional | Defaults to `openrouter`. In hosted mode (`SELF_HOST=false`), must be on the provider allowlist (`openrouter`, `openai`, `groq`, `together`, `fireworks`, `mistral`). |
| `X-LLM-Model` | Conditional | Model ID to request from the provider. Required for non-OpenRouter providers; defaults to configured OpenRouter model if omitted for `openrouter`. Auto-router `openrouter/free` is rejected. |
| `X-LLM-Base-Url` | Forbidden in hosted mode | Custom OpenAI-compatible base URL. Rejected (`403 not_allowed`) unless `SELF_HOST=true` (SSRF protection). Even in self-host mode, embedded credentials and link-local/metadata IPs (`169.254.169.254`) are blocked. |
| `X-GitHub-Token` | Optional | Fine-grained read-only public GitHub token to raise GitHub API rate limits for the job. |

### Ephemeral Key Guarantees
- Keys are held strictly in memory for the single job and cleared in `finally:`.
- Keys are **never** written to PostgreSQL, response caches (`cache_mode="off"` for BYOK), LangGraph checkpoints (`checkpointer=None` for BYOK), Langfuse traces, logs (`SecretRedactionFilter`), or error responses.
- Submitted `requirements_text` / `source_files` are scanned deterministically **after** the agent graph finishes and are never sent to LLMs, caches, traces, or stored reports unless `store_impact: true` is explicitly set.

---

## Rate Limits, Queueing, and Input Bounds

Limits apply to **all** `POST /v1/reports` requests — including requests with a user-supplied BYOK key — to protect server CPU, memory, and upstream GitHub/PyPI quotas:

| Setting (env var) | Default | Behavior on breach |
| --- | --- | --- |
| `API_RATE_LIMIT_RPM` | `10` | `429 rate_limited` + `Retry-After` header |
| `API_MAX_CONCURRENT_JOBS_PER_IP` | `2` | `429 ip_concurrency_limit` + `Retry-After` header |
| `API_MAX_CONCURRENT_JOBS_GLOBAL` | `8` | `429 server_concurrency_limit` + `Retry-After` header |
| `API_MAX_QUEUE_SIZE` | `32` | `429 queue_full` + `Retry-After` header |
| `API_JOB_TIMEOUT_SECONDS` | `180` | Job transitions to `failed` and emits SSE `error` event |
| `API_MAX_REQUIREMENTS_BYTES` | `65536` | `400 invalid_input` |
| `API_MAX_SOURCE_FILES` / `API_MAX_SOURCE_BYTES` | `20` / `131072` | `400 invalid_input` |

---

## Server-Sent Events (`/v1/reports/{id}/events`)

Events are emitted in order (`text/event-stream`), replaying prior events for late subscribers:

1. `event: status` — `{"job_id": "...", "status": "queued"|"running", "mode": "agent"|"signals-only"}`
2. `event: node` — `{"job_id": "...", "node": "resolve"|"plan"|...|"finalize", "status": "ran"|"skipped"|"failed", "requests_used": 0, "elapsed_s": 1.2}`
3. Terminal event:
   - `event: complete` — `{"job_id": "...", "status": "completed", "verdict": "high", "report_url": "/v1/reports/...", "permalink_url": "/r/...", "badge_url": "/badge/....svg"}`
   - `event: error` — `{"job_id": "...", "status": "failed", "error": "<sanitized error message>"}`

---

## Security Headers and CORS

- **CORS:** Explicit origin allowlist via `API_CORS_ORIGINS` (`allow_credentials=false`, methods `GET, POST, OPTIONS`).
- **HTTPS:** Set `API_REQUIRE_HTTPS=true` behind a TLS reverse proxy in production to reject non-HTTPS requests carrying `X-LLM-Api-Key` or `X-GitHub-Token` (`400 https_required`).
- **Headers on every response:**
  - Strict `Content-Security-Policy` (`default-src 'none'; frame-ancestors 'none'` on JSON API; no inline scripts on HTML permalinks; `sandbox` on SVG badges)
  - `X-Content-Type-Options: nosniff`
  - `X-Frame-Options: DENY`
  - `Referrer-Policy: no-referrer`
  - `Permissions-Policy: geolocation=(), microphone=(), camera=()`
  - `Strict-Transport-Security: max-age=63072000; includeSubDomains; preload`
  - No cookies (`Set-Cookie` stripped).

---

## Error Shape

All structured API errors return:
```json
{
  "error": {
    "code": "not_allowed",
    "message": "Custom LLM base_url is forbidden in hosted mode to prevent SSRF.",
    "hint": "Use an allowlisted provider (fireworks, groq, mistral, openai, openrouter, together) or deploy with SELF_HOST=true."
  }
}
```

Common error codes: `invalid_input` (`400`), `invalid_llm_config` (`400`), `secret_in_query` (`400`), `https_required` (`400`), `not_allowed` (`403`), `not_found` (`404`), `rate_limited` (`429`), `ip_concurrency_limit` (`429`), `server_concurrency_limit` (`429`), `queue_full` (`429`), `models_unavailable` (`503`).
