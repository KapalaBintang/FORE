# Observability and Trace Debugging

Upgrade Risk Analyst uses optional [Langfuse](https://langfuse.com/) tracing (`langfuse` Python SDK v5) combined with LangGraph's `CallbackHandler` and a thin wrapper in `app/obs/tracing.py`. Every report run produces one trace linking planning, tool calls, retrieval, reranking, deterministic signals, and LLM generations so any bad report can be traced back to the exact step that caused it.

## 1. Starting Self-Hosted Langfuse

Langfuse v3 and its dependencies (`langfuse-db`, `langfuse-clickhouse`, `langfuse-redis`, `langfuse-minio`, `langfuse-worker`, `langfuse-web`) are configured in `docker-compose.yml` under the `obs` profile so regular database-only workflows (`docker compose up -d db`) stay lightweight. All published host ports bind strictly to `127.0.0.1` (`127.0.0.1:3000:3000` for Langfuse UI, `127.0.0.1:5433:5432` for Postgres).

Before starting `--profile obs`, set the required Langfuse container secrets in `.env` (never commit `.env`):

```powershell
# Generate 3 random hex secrets (LANGFUSE_ENCRYPTION_KEY must be 64 hex chars / 32 bytes)
uv run python -c "import secrets; print('LANGFUSE_SALT=' + secrets.token_hex(32)); print('LANGFUSE_ENCRYPTION_KEY=' + secrets.token_hex(32)); print('LANGFUSE_NEXTAUTH_SECRET=' + secrets.token_hex(32))"
```

Start the app Postgres database and Langfuse together:

```powershell
docker compose --profile obs up -d
```

Check container health and wait for migrations to finish:

```powershell
docker compose --profile obs ps
docker compose --profile obs logs -f langfuse-web
```

Once `langfuse-web` is ready:

1. Open `http://localhost:3000`.
2. Create a local account, organization, and project (for example, `repo-analyst`).
3. Open **Settings -> API Keys** and generate a key pair (`pk-lf-...` and `sk-lf-...`).
4. Add the following to your local `.env` (never commit `.env`):

```env
LANGFUSE_ENABLED=true
LANGFUSE_CAPTURE_CONTENT=false
LANGFUSE_HOST=http://localhost:3000
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
```

Content capture policy:

- `LANGFUSE_CAPTURE_CONTENT` defaults to `false`. When `false`, spans and generations record only counts, token numbers, model, `cache_hit`, status, timings, and `prompt_version` — never prompt text, response text, queries, or evidence snippets.
- Set `LANGFUSE_CAPTURE_CONTENT=true` only for local self-hosted debugging when you want to inspect prompts and outputs (all text still passes through secret redaction).
- **Hosted public service requirement:** a hosted public service **must** keep `LANGFUSE_CAPTURE_CONTENT=false` so user-submitted request content or third-party text is never stored in telemetry.

Optional overrides:

- `LANGFUSE_PRICING_JSON`: optional JSON map of USD per 1M input/output tokens used to compute `hypothetical_cost_usd` on `:free` models (actual cost is always `$0.00`). No unsourced default prices ship in the repo (`DEFAULT_PRICE_TABLE` is empty), so `hypothetical_cost_usd` is `null` (`unknown`) unless you supply sourced entries with `source` and `as_of` (`YYYY-MM-DD`):
  ```env
  LANGFUSE_PRICING_JSON={"nvidia/nemotron":{"input_per_1m":0.6,"output_per_1m":1.8,"source":"https://openrouter.ai/models","as_of":"2026-12-23"}}
  ```
- `LANGFUSE_SALT`, `LANGFUSE_ENCRYPTION_KEY`, `LANGFUSE_NEXTAUTH_SECRET`: optional overrides for the local Docker Compose defaults.

Stop Langfuse when finished (keeping the app database running or stopping everything):

```powershell
docker compose --profile obs down
```

### Running With Tracing Disabled

Tracing is completely optional. Leave `LANGFUSE_ENABLED=false` (the default) or leave any of `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, or `LANGFUSE_SECRET_KEY` unset:

- No Langfuse client is created and zero network calls are attempted.
- Lightweight local run metrics (`steps_used`, `tool_calls_total`, `tool_errors_total`, `hypothetical_cost_usd`) are still recorded in `report.run_trace`.

## 2. Finding a Trace for a Report

Every JSON report produced by `repo-analyst check` embeds a `run_trace` object:

- `run_trace.langfuse_trace_id`: exact Langfuse trace ID when tracing was enabled (`null` when disabled).
- `run_trace.thread_id`: matches `session_id` in Langfuse.

In the Langfuse UI (`http://localhost:3000`):

1. Open **Traces**.
2. Search by `langfuse_trace_id`, or filter by:
   - **Trace name:** `report:<package>:<from_version>-><to_version>` (for example `report:httpx:0.27.0->0.28.0`)
   - **Session ID:** `thread_id`
   - **Tags:** mode (`agent` or `agent+signals`) and package name.

## 3. Anatomy of a Report Trace

Each report creates one root `agent` observation with child spans from both LangGraph's `CallbackHandler` and `app/obs/tracing.py`:

| Span / Observation | Type | Key fields recorded |
| --- | --- | --- |
| `report:<pkg>:<from>-><to>` | `agent` (root) | Input package/versions/mode; final `verdict`, `stop_reason`, finding counts, `total_requests`, `total_tokens`, `total_elapsed_ms`, `tool_calls_total`, `tool_errors_total`, `actual_cost_usd`, `hypothetical_cost_usd`, `prompt_versions` |
| `planning` | `span` | Budgets and deterministic collection task plan |
| `tool:<tool_name>` | `tool` | Redacted arguments, `ok`, `elapsed_ms`, `attempt`, `item_count`, `error_code`/`error_message` (`level=ERROR` on failures) |
| `retrieval` | `retriever` | Query, `mode` (`vector`/`keyword`/`hybrid`), `index_name`, retrieved `chunks` with rank, `chunk_id`, `source_type`, `url`, and `score`, plus `elapsed_ms` |
| `reranking` | `retriever` | Query, `model_name`, `before_order` (candidates + base scores), `after_order` (reranked chunks + scores), `elapsed_ms`, `truncated_pairs` |
| `signals` | `span` | `signals_seen`, `signals_total`, `capped`, `unavailable_reason`, and deterministic finding summaries (`id`, `category`, `severity`, `affected_symbols`, `change_kind`, `parameter_name`) |
| `llm:classify:<group>` | `generation` | Prompt messages, raw output, `model`, `usage_details` (`input`/`output`/`total`), `requests_made`, `cache_hit`, `actual_cost_usd`, `hypothetical_cost_usd`, `prompt_version` |
| `llm:verify` | `generation` | Batched citation verification prompt, verdict output, tokens, `requests_made`, costs |
| `llm:synthesize` / `llm:revision` | `generation` | Final findings-only prompt (`is_final_report_prompt=true`), final report draft response, tokens, `requests_made`, costs |

## 4. Secret Redaction and Privacy

All trace inputs, outputs, and metadata pass through two independent redaction layers:

1. `ReportTracer` redacts every payload with `app/obs/redact.py` before passing it to the backend.
2. `LangfuseTraceBackend` registers `make_langfuse_mask_fn(...)` as the Langfuse SDK v5 `mask` callback so LangChain/LangGraph callback payloads are also masked.

Redaction strips:

- Configured secret literals (`OPENROUTER_API_KEY`, `GITHUB_TOKEN`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_PUBLIC_KEY`, database credentials) and request-scoped BYOK keys (`ephemeral_secrets`).
- Token and credential patterns (`sk-or-*`, `sk-lf-*`, `pk-lf-*`, `ghp_*`, `github_pat_*`, `Bearer ...`, `postgresql://user:pass@...`, query-string tokens).
- Sensitive dictionary keys (`api_key`, `secret`, `*_token`, `password`, `authorization`, `database_url`, `byok`) while preserving numeric token metrics (`prompt_tokens`, `completion_tokens`, `total_tokens`, `max_tokens`).
- Local `--scan` source code: impact scanning executes strictly after `run_agent_graph` and its `report_trace` context have already closed and flushed, so user code never enters any trace span.

## 5. Step-by-Step Guide: Debugging a Bad Report

When a report has a missed breaking change, a hallucinated symbol, an unsupported citation, a wrong verdict, or unexpectedly high latency, walk the trace in reverse order from finalization back to evidence collection:

### Case A: A known breaking change is missing

1. Open the root trace and check `output.stop_reason` and `metadata.skipped_optional_nodes`. If `stop_reason` starts with `budget_` or `signals_status` is `unavailable`, the run stopped early or skipped deterministic signals.
2. Inspect the `signals` span:
   - Check `signals_seen` vs `signals_total`, `capped`, and `unavailable_reason`.
   - For API removals/signature changes, check whether the symbol appeared in `signals.output.findings`. If not, the file may not have been captured in the snapshot or exceeded `SNAPSHOT_MAX_BYTES_PER_FILE`.
3. Inspect the `tool:*` spans (`tool:get_changelog_section`, `tool:list_releases`, `tool:compare_versions`, `tool:search_prs`, `tool:search_issues`):
   - Look for `level=ERROR` or `item_count=0` or truncation notes in `run_trace.truncation_notes`.
4. If the change was only in PRs/issues and expected via follow-up search, inspect `retrieval` and `reranking`:
   - In `retrieval`, verify whether the target URL/chunk was retrieved and what score it received.
   - In `reranking`, compare `before_order` vs `after_order` to see if the cross-encoder demoted a relevant chunk or truncated candidate pairs (`truncated_pairs > 0`).
5. Inspect `llm:classify:<group>`:
   - Check `input` (was the relevant evidence item in the batch?) and `output` (did the model drop it or cite an invalid `evidence_id`?).

### Case B: A finding has a hallucinated symbol or unsupported citation

1. Open `llm:synthesize` (and `llm:revision` if present) and check `input` (the final findings-only prompt) vs `output` (the drafted summary and `recommended_steps`).
2. Open `llm:verify` to see which findings were marked `supported=false` and the verifier's justification.
3. Trace the finding ID back to `llm:classify:<group>` to see the exact untrusted evidence text the model read when producing the claim.
4. Check `findings[].grounding` (`grounded`, `symbol_not_found`, `cannot_check`) and `step_grounding` in the JSON report to distinguish symbol hallucinations from uncaptured private modules.

### Case C: Verdict is `unknown` or wrong

1. Check the root trace `output.verdict` and `run_trace.truncation_notes`.
2. Check `tool:resolve_package`: if `from_tag` or `to_tag` failed to map, `stop_reason` is `tag_mapping_failed` and coverage rules force `verdict=unknown`.
3. Check the `collect` tool spans (`list_releases`, `get_changelog_section`, `compare_versions`): missing >= 2 core sources forces `verdict=unknown` deterministically in `enforce_coverage_rule`.
4. If coverage was complete, compare `llm:synthesize` output against `verify` output (unsupported findings are excluded from the derived verdict).

### Case D: High latency, high request count, or budget exhaustion

1. Sort child observations by duration in Langfuse (or inspect `run_trace.nodes[].elapsed_ms`).
2. Check each `llm:*` generation's metadata:
   - `requests_made == 2` with `structured_output_retried == true` indicates a JSON schema repair retry doubled the request count and latency.
   - `cache_hit == true` confirms zero live quota was spent on reruns.
3. Check `tool:*` spans with `attempt == 2` and `level == ERROR` to see if transient upstream/DB failures triggered retries.

## 6. Computing Operational Metrics (`scripts/metrics_report.py`)

`scripts/metrics_report.py` computes `p50` and `p95` latency, LLM requests and tokens per report, tool error rate, step-count distribution, hypothetical cost, and groundedness rate from eval result JSON files, standalone `UpgradeReport` JSON files, exported trace JSON/JSONL files, or directly from a running Langfuse instance.

From eval results or saved reports:

```powershell
uv run python scripts/metrics_report.py evals/results/
uv run python scripts/metrics_report.py evals/results/report_httpx_0.27.0_to_0.28.0_agent.json --format json
```

Directly from self-hosted Langfuse (uses `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`):

```powershell
uv run python scripts/metrics_report.py --from-langfuse --limit 50
uv run python scripts/metrics_report.py --from-langfuse --tag agent+signals --out evals/reports/metrics.md
```

### Groundedness Metric in Agent Eval

`evals/report_metrics.py` computes `groundedness_rate` per case (and `mean_groundedness_rate` in `ReportSummaryMetrics`):

- A reported finding counts as **grounded** only when both:
  1. The citation check verdict marks it `supported=True`, **and**
  2. Deterministic symbol grounding did not flag it `symbol_not_found` (`grounded`, `cannot_check`, and deterministic findings are not penalized).
- `step_groundedness_rate` separately measures the fraction of checkable `recommended_steps` (`grounded` vs `symbol_not_found`, excluding `cannot_check`).

## 7. Human Verification Checklist (TBD)

The following steps require a live local environment and are intentionally left for the human to run (no metrics or screenshots are fabricated):

- [ ] Start Langfuse with `docker compose --profile obs up -d`, create a local project, and populate `LANGFUSE_*` in `.env`.
- [ ] Run a real report with tracing enabled (`uv run repo-analyst check httpx --from 0.27.0 --to 0.28.0 --data-source snapshot --snapshot-dir <dir>`) and confirm the full trace appears in `http://localhost:3000`.
- [ ] Capture screenshots of a complete report trace and dashboard panels in Langfuse.
- [ ] Run `uv run python scripts/metrics_report.py evals/results/` (or `--from-langfuse`) on real eval/report runs and record observed p50/p95 latency and groundedness numbers.
