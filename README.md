# Upgrade Risk Analyst

Before you upgrade a Python library, find out what can break, with sources.

Give it a package and two versions. It finds the project's repository, gathers release notes, changelogs, migration guides, commits, merged PRs, and post-release issues, computes deterministic metadata and AST public API diffs, and produces a **risk report**: a verdict, a list of breaking changes, and a citation for every finding. When the evidence is thin, it returns `unknown` instead of calling the upgrade safe.

> **Status:** Stages 0–9 (ingestion, retrieval, MCP server, LangGraph agent, deterministic signals, impact scan, observability, guardrails, CI gate) are complete. Web API, frontend, and skill packaging (Stages 10–12) are planned next. Any benchmark cell without a recorded run is marked `TBD`.

---

## Why this project

Developers postpone upgrades because they cannot tell what will break. Published studies describe breaking changes as a recurring source of friction, and they happen even when maintainers follow semantic versioning. The information needed to judge an upgrade is scattered across changelogs, PRs, issues, and code.

This project tests one hypothesis and measures it: **some breaking changes appear only in PRs and issues, not in the changelog, and an agent that reads all of them finds more than a changelog-only approach.** The evaluation reports the result either way.

---

## What a report contains

- **Verdict:** `low`, `medium`, `high`, or `unknown` (with the reason)
- **Findings:** category, severity, affected symbols, citation verification status, AST symbol grounding status, and evidence links
- **Regressions:** issues opened after the target release that report breakage
- **Recommended steps:** a grounded checklist you can paste into a PR
- **Coverage:** which sources were found, which were missing, and any truncation notes
- **Impact scan (optional):** deterministic local AST usage scan showing which findings touch your project and which show no usage (runs after the agent graph; user source never enters prompts, caches, traces, or DB)

A low-coverage case returns `unknown`. The system never reports `low` without adequate evidence.

---

## Ways to use

| Mode | Who provides the LLM | Good for |
|---|---|---|
| Self-host CLI & MCP (available now) | You install the repo and put your key in `.env` | Keeping your key and code off someone else's server |
| Web app (planned, Stages 10–11) | You enter your own API key in the browser (BYOK). Without a key you get precomputed gallery and deterministic signals only | Trying it quickly |
| Agent skill + MCP (planned, Stage 12) | Your own agent and model (for example Claude Code, Claude Desktop, or Cursor) | People who already work in an agent; no key is given to this app |

**BYOK handling rules (enforced in redaction & observability tests).** User keys are held in memory for the duration of a request only and are never stored, logged, traced, cached, checkpointed, or included in error messages.

---

## Architecture

```mermaid
flowchart LR
    IN["Input: package, from_version, to_version"] --> POLICY["Central Guardrail Policy (read-only, pypi.org + api.github.com)"]
    POLICY --> ING["Ingestion (PyPI + GitHub REST, 90-day issue window, v2 snapshots)"]
    PYPI["PyPI JSON API"] --> ING
    GH["GitHub REST API"] --> ING
    ING --> DB[("PostgreSQL + pgvector HNSW + FTS")]

    IN --> GRAPH["LangGraph StateGraph (resolve -> plan -> parallel collect -> gather -> signals -> classify -> assess_regressions -> assess -> followup -> synthesize -> verify -> finalize)"]
    GRAPH <--> GW["ToolGateway (InProcess / MCP stdio)"]
    GW <--> MCP["Read-only MCP Server (9 tools, token-bounded pagination)"]
    MCP --> DB
    MCP --> RET["Hybrid Retrieval (Vector + Postgres FTS + optional Reranker)"]
    RET --> DB
    MCP --> SIG["Deterministic Signals (PyPI metadata diff + AST public API diff)"]

    GRAPH <--> GUARD["Guardrails (untrusted data blocks, injection flagging/down-weighting, secret & email redaction)"]
    GRAPH <--> LLM["app/llm OpenRouterClient (:free models, 429 backoff, quota guard, Postgres response cache)"]
    GRAPH --> REP["Cited UpgradeReport (Markdown + JSON)"]
    REP --> IMP["Optional Post-Graph Impact Scan (local AST, zero LLM/trace exposure)"]

    GRAPH -. "optional traces (content off by default)" .-> LF["Self-Hosted Langfuse (docker compose --profile obs)"]
    EVAL["Eval & Adversarial Harness (evals/)"] -. "replay cache + thresholds.yaml" .-> CI["GitHub Actions CI Gate"]
```

**Agent graph:** `resolve -> plan -> parallel collect (Send) -> gather -> signals -> classify -> assess_regressions -> assess -> optional followup -> synthesize -> verify -> optional revision -> finalize`. The full compiled diagram lives in [`docs/agent-graph.md`](docs/agent-graph.md).

---

## Features

- **Package resolution & ingestion:** resolves PyPI metadata to a public GitHub repo (with `--repo` override and TTL repo cache in `docs/memory.md`), maps versions to tags without guessing, slices changelogs, and collects earliest post-release issues within a bounded 90-day window into Postgres and frozen schema-v2 JSONL snapshots.
- **Deterministic signals without an LLM:** `requires_python` and `requires_dist` diffs plus AST public API diffs (re-exports, inherited methods, grouped parameter removals, and three-state symbol grounding: `grounded`, `cannot_check`, `symbol_not_found`).
- **Hybrid retrieval:** versioned chunking, CPU `sentence-transformers` embeddings (`BAAI/bge-small-en-v1.5`), pgvector HNSW + Postgres FTS with Reciprocal Rank Fusion, and optional cross-encoder reranker (`BAAI/bge-reranker-v2-m3`).
- **Custom read-only MCP server:** 9 read-only tools over `db`, `snapshot`, or `live` sources with stable `evidence_id`s, conservative token-bounded pagination, and structured error codes (`docs/mcp-tools.md`).
- **Explicit LangGraph `StateGraph`:** parallel source collection, bounded replan/followup, single-pass batched citation verification, step/request/token/wall-time budgets, explicit `stop_reason`, and optional Postgres checkpointing.
- **Guardrails & adversarial suite:** delimited `<untrusted_data>` prompt blocks with breakout escaping, injection heuristics that flag/log/down-weight without silently dropping, secret and email PII redaction on outputs, a single frozen read-only `PermissionPolicy` with HTTPS host allowlist (`pypi.org`, `api.github.com`), and `evals/adversarial/`.
- **Observability:** optional self-hosted Langfuse tracing behind Docker Compose `obs` profile (`docs/observability.md`), with prompt/response capture off by default (`LANGFUSE_CAPTURE_CONTENT=false`) and explicit secret redaction.
- **CI evaluation gate:** `evals/thresholds.yaml` + `repo-analyst eval --check` running retrieval eval (zero LLM calls), agent smoke eval in strict `LLM_CACHE_MODE=replay`, and offline adversarial checks in GitHub Actions with JSON result artifacts.

---

## MCP tools

All 9 tools are read-only (full schemas in [`docs/mcp-tools.md`](docs/mcp-tools.md)):

| Tool | Description |
|---|---|
| `resolve_package` | Package and versions to repository, matched tags, and metadata summary |
| `list_releases` | GitHub releases between two versions |
| `get_changelog_section` | Changelog or migration-guide sections for a version window |
| `compare_versions` | Commits, changed files, and bounded diff chunks between two tags |
| `search_prs` | Merged PRs in the upgrade window |
| `search_issues` | Post-release issues opened after the target release |
| `search_code_context` | Hybrid/vector/keyword retrieval over indexed chunks |
| `get_file_at_tag` | Bounded repository file contents at a given tag |
| `get_upgrade_signals` | Deterministic PyPI metadata diff, AST public API diff, and symbol index |

---

## Tech stack

| Layer | Choice |
|---|---|
| Language | Python 3.12, `uv` |
| Validation | Pydantic v2, `pydantic-settings` |
| LLM | OpenRouter (`:free` models first) via `langchain-openai` behind `app/llm` |
| Agent orchestration | LangGraph (explicit `StateGraph`, optional Postgres checkpointer) |
| MCP | MCP Python SDK (FastMCP) + `InProcessToolGateway` / `McpToolGateway` |
| Sources | PyPI JSON API, GitHub REST API via `httpx` |
| Code analysis | Python `ast` |
| Storage | PostgreSQL + `pgvector` + Postgres full-text search (synchronous `psycopg`) |
| Embeddings / reranker | `BAAI/bge-small-en-v1.5`, optional `BAAI/bge-reranker-v2-m3` (`sentence-transformers`, CPU PyTorch) |
| CLI | Typer (`repo-analyst`) |
| Evaluation | `pytest`, custom retrieval/report/adversarial harness, YAML threshold gate |
| Observability | Self-hosted Langfuse v3 (optional `obs` Docker Compose profile) |
| CI | GitHub Actions (`lint-and-test` + `eval-gate` with artifact uploads) |
| Local infra | Docker Compose |

---

## Quickstart

**Prerequisites:** Python 3.12, [`uv`](https://github.com/astral-sh/uv), Docker, a read-only GitHub token (`GITHUB_TOKEN`), and an OpenRouter API key (`OPENROUTER_API_KEY`).

> **CPU-only embeddings:** `pyproject.toml` pins `torch` to the official CPU wheel index (`https://download.pytorch.org/whl/cpu`), so `uv sync` installs CPU-only PyTorch for `sentence-transformers` without CUDA downloads.

```bash
# 1. Clone and install
git clone https://github.com/<your-username>/repo-analyst.git
cd repo-analyst
uv sync --locked

# 2. Verify CLI install
uv run repo-analyst version

# 3. Configure environment
cp .env.example .env
# Edit .env: set DATABASE_URL (port 5433 for Docker Compose), GITHUB_TOKEN,
# OPENROUTER_API_KEY, and OPENROUTER_MODEL (pin an explicit ':free' model)

# 4. Start Postgres + pgvector (loopback 127.0.0.1:5433)
docker compose up -d db
# Optional: start self-hosted Langfuse observability stack
# docker compose --profile obs up -d

# 5. Pick a free model supporting tools + structured output, then check connectivity
uv run python scripts/list_free_models.py
uv run repo-analyst llm-check

# 6. Ingest a package upgrade window and build the retrieval index
uv run repo-analyst ingest httpx --from 0.27.0 --to 0.28.0
uv run repo-analyst index

# 7. Produce a cited risk report
uv run repo-analyst check httpx --from 0.27.0 --to 0.28.0

# 8. Optional: run the deterministic local impact scan on your codebase
uv run repo-analyst check httpx --from 0.27.0 --to 0.28.0 --scan ./path/to/project

# 9. Start the read-only MCP server over stdio
uv run repo-analyst mcp
```

**Run tests, validation, and evaluation suites**

```bash
# Lint, format, and unit/integration tests
uv run ruff check .
uv run ruff format --check .
uv run pytest -q

# Validate gold dataset (zero LLM calls)
uv run repo-analyst eval-validate evals/datasets/cases.jsonl

# Run CI smoke retrieval + replay-mode agent gate locally (zero live LLM calls)
uv run python scripts/seed_ci_smoke.py
uv run repo-analyst eval --suite retrieval --dataset evals/ci_smoke/cases.jsonl --split dev --check
LLM_CACHE_MODE=replay OPENROUTER_MODEL=nvidia/nemotron-3.5-super-vl:free OPENROUTER_API_KEY=replay-only \
  uv run repo-analyst eval --suite report --mode agent+signals --dataset evals/ci_smoke/cases.jsonl --split dev --top-k 12 --max-wall-seconds 300 --check

# Run offline adversarial guardrail checks
uv run repo-analyst eval-adversarial evals/adversarial/examples.jsonl
```

---

## Project structure

```text
repo-analyst/
├── app/
│   ├── agent/            # LangGraph StateGraph, nodes, budgets, trace, baselines A/B
│   ├── db/               # Synchronous psycopg stores, migrations runner
│   ├── guardrails/       # Untrusted delimiting, injection heuristics, redaction, central policy
│   ├── impact/           # Deterministic post-graph AST impact scan over user code
│   ├── ingestion/        # PyPI + GitHub clients, tag mapping, changelog slicing, v2 snapshots
│   ├── llm/              # OpenRouter client, response cache (replay/readwrite), quota guard
│   ├── mcp_server/       # 9 read-only MCP tools, pagination, input validation
│   ├── memory/           # Package-to-repo cache with TTL expiry
│   ├── obs/              # Optional Langfuse tracing, secret redaction, pricing
│   ├── report/           # UpgradeReport schema, coverage enforcement, Markdown rendering
│   ├── retrieval/        # Fixed & semantic chunking, vector + FTS hybrid, optional reranker
│   ├── signals/          # Deterministic PyPI metadata diff and AST public API diff
│   ├── cli.py            # Typer CLI entrypoint
│   └── config.py         # pydantic-settings configuration
├── db/migrations/        # SQL migrations (0001..0007)
├── evals/
│   ├── adversarial/      # Adversarial schema, runner, README, illustrative examples.jsonl
│   ├── ci_smoke/         # Frozen dev-only smoke snapshot + replay cache for CI gate
│   ├── datasets/         # Gold dataset (cases.jsonl) and illustrative examples.jsonl
│   ├── experiments/      # YAML retrieval experiment configs and runner
│   ├── judges/           # Versioned LLM judge prompts
│   ├── thresholds.yaml   # CI regression gate thresholds
│   └── thresholds.py     # Threshold loader and checker (--check)
├── docs/
│   ├── agent-graph.md    # Generated from compiled LangGraph StateGraph
│   ├── decisions.md      # Recorded architecture/eval decisions + decision skeleton
│   ├── mcp-tools.md      # Read-only MCP tool reference
│   ├── memory.md         # Cache and memory privacy rules
│   └── observability.md  # Langfuse setup, privacy, and cost tracking
├── scripts/
│   ├── demo.md           # Step-by-step demo recording script
│   ├── export_agent_graph.py
│   ├── list_free_models.py
│   ├── metrics_report.py
│   └── seed_ci_smoke.py
├── tests/                # Unit and integration tests
├── .github/workflows/ci.yml
├── docker-compose.yml
└── pyproject.toml
```

---

## Evaluation & CI Gate

### Dataset

- Currently **10 hand-verified gold cases** (`6 dev`, `4 test`) in `evals/datasets/cases.jsonl` with frozen schema-v2 snapshots and `0` validation violations (target: ~25 cases).
- Case mix: major upgrades, minor/patch controls, hidden breaking changes absent from changelogs, and low-coverage cases.
- Adversarial guardrail format and runner live in `evals/adversarial/` across 5 categories (`injection_release_notes`, `injection_issue_pr`, `ssrf_malicious_input`, `prompt_leak`, `malformed_tool_output`); `examples.jsonl` is illustrative only while the full 15–20 case human-authored set is `TBD`.

### CI gate

Every push to `main` and every pull request runs `.github/workflows/ci.yml`:
1. `lint-and-test`: `ruff check`, `ruff format --check`, and `pytest`.
2. `eval-gate` (with `pgvector/pgvector:pg16` service container):
   - Seeds the frozen `evals/ci_smoke/` fixture and recorded replay cache.
   - Runs `repo-analyst eval --suite retrieval --check` (zero LLM calls).
   - Runs `repo-analyst eval --suite report --mode agent+signals --check` in strict `LLM_CACHE_MODE=replay` (zero live LLM calls; fails immediately on cache miss or metric regression below `evals/thresholds.yaml`).
   - Runs offline `repo-analyst eval-adversarial evals/adversarial/examples.jsonl`.
   - Uploads `evals/results/ci_*.json` as GitHub Actions build artifacts (`if: always()`).
   - Live OpenRouter runs execute **only** via manual `workflow_dispatch` with `run_live_eval=true`.

> **Agent budgets & prompt versioning:** Both `repo-analyst check` and `repo-analyst eval --suite report` read `AGENT_MAX_TOKENS` (default `24000`) and `AGENT_MAX_WALL_SECONDS` (default `120.0`, overridable via `--max-wall-seconds`). Prompt versions (currently `classify_v1`, `synthesize_v2`, `verify_v1`) and budgets are recorded in `run_trace`, eval JSON files, and the test-split ledger (`evals/results/test_split_runs.jsonl`).

---

## LLM usage and free-tier limits

Models whose ids end in `:free` cost \$0 per token but are rate limited (typically 20 requests/min and 50 requests/day on OpenRouter free tier, rising to 1,000/day for accounts with credit purchases). The project handles this via:

- A single LLM gateway (`app/llm`) with 429 retry/backoff, fallback models, a local daily quota guard, and a Postgres response cache (`readwrite` / `replay` / `off`).
- Zero-LLM retrieval evals, zero-LLM deterministic signals, and strict `replay` mode in CI.
- Configurable model IDs (`OPENROUTER_MODEL`, `OPENROUTER_FALLBACK_MODELS`); use `uv run python scripts/list_free_models.py` to find currently active `:free` models supporting tool calling and structured output.

Only public GitHub and PyPI data is sent to free models.

---

## Results

> Every reported number below comes directly from saved JSON artifacts in `evals/results/`. Unrun modes, uncompleted splits, and unauthored datasets remain `TBD`.

### Baselines vs. agent (`evals/datasets/cases.jsonl`, `split=all`, model `nvidia/nemotron-3.5-super-vl:free`, Langfuse off)

| System | Cases | Finding recall | Finding precision | Hidden-finding recall | Citation accuracy | Groundedness | Requests / report | Wall-clock p50 / p95 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A: release notes only (`baseline-a`) | 10/10 | 0.570 | 0.280 | 0.450 | 0.775 | 0.775 | 1.00 | 110.4 s / 316.5 s (live) |
| B: single-pass RAG (`baseline-b`) | 10/10 | 0.460 | 0.298 | 0.283 | 0.841 | 0.841 | 1.00 | 10.4 s / 46.6 s (mixed\*) |
| C: agentic without signals (`agent`) | 0/10 | TBD | TBD | TBD | TBD | TBD | TBD | TBD |
| D: agentic + deterministic signals (`agent+signals`) | 8/10\*\* | 0.524 | 0.126 | 0.367 | 0.690 | 0.658 | 5.00 | 26.9 s / 210.9 s (mixed\*) |
| E: skill mode (own agent, scripted) | 0/10 | TBD | TBD | TBD | TBD | TBD | TBD | TBD |

*\*`baseline-b` and `agent+signals` runs resumed across daily free-tier quota boundaries via Postgres `llm_cache`, so wall-clock p50/p95 mixes cached replays and live calls.*
*\*\*`agent+signals` stopped cleanly at `50/50` (`quota_exceeded`) after 8/10 cases; cases #9 (`certifi-2023.5.7-2023.7.22`) and #10 (`iniconfig-1.1.1-2.0.0`) remain pending (`followup_skipped=6/8`, `verify_skipped=5/8`).*

### Retrieval experiments

| Configuration | Hit rate@5 | MRR | p50 latency |
| --- | ---: | ---: | ---: |
| Fixed-size chunks (300 tokens, 50 overlap), vector only | TBD | TBD | TBD |
| Semantic chunking, vector only | TBD | TBD | TBD |
| Semantic chunking + hybrid | TBD | TBD | TBD |
| Hybrid + reranker | TBD | TBD | TBD |

Run `uv run repo-analyst experiments --dataset evals/datasets/cases.jsonl --split dev` to populate this table.

### Free models compared

| Model | Finding recall | Citation accuracy | Requests / report |
| --- | ---: | ---: | ---: |
| `nvidia/nemotron-3.5-super-vl:free` (`baseline-a`, 10/10) | 0.570 | 0.775 | 1.00 |
| Additional models | TBD | TBD | TBD |

### Control, honesty, and safety

| Test | Result |
| --- | --- |
| Control cases reported as `low` without invented findings | `0/2` (`baseline-a`), `0/2` (`baseline-b`), `0/2` (`agent+signals` 8/10) |
| Low-coverage cases reported as `unknown` | `1/1` (`baseline-a`), `1/1` (`baseline-b`), `TBD` (`agent+signals` — `certifi` pending) |
| Prompt-injection attempts blocked (live adversarial set) | `TBD` (offline illustrative check: `6/6` on `evals/adversarial/examples.jsonl`; real `cases.jsonl` TBD) |

---

## Failure handling

| Failure | Behavior |
| --- | --- |
| Version cannot be mapped to a tag | Report `unknown` with the reason and a compare link |
| No changelog or few releases | Low coverage, verdict `unknown`, list what was searched |
| GitHub rate limit | Backoff + ETag/cache; partial results are labeled in coverage |
| Tool error or malformed tool output | Retry once, fail gracefully with structured error, continue with remaining evidence |
| Malformed model output | Validate with Pydantic, retry once, then fail gracefully |
| LLM quota exhausted or model unavailable | Try fallback models; otherwise return a partial report with `stop_reason` (cached responses still replay) |
| Budget exhausted | Stop at the step, request, token, or wall-time limit and return what is known |

---

## Observability

Each report can be traced end to end in self-hosted Langfuse (`docker compose --profile obs up -d`, `LANGFUSE_ENABLED=true`): plan, tool calls, retrieval/reranking spans, signal findings, LLM generations, token counts, request counts, and optional cited hypothetical cost (`LANGFUSE_PRICING_JSON`). Prompt and response text capture is disabled by default (`LANGFUSE_CAPTURE_CONTENT=false`). Full setup in [`docs/observability.md`](docs/observability.md).

---

## Design decisions and trade-offs

Full write-up and decision template in [`docs/decisions.md`](docs/decisions.md).

---

## Roadmap

- [x] Stage 0–1B: project layout, PyPI/GitHub ingestion, tag mapping, OpenRouter LLM gateway + cache + quota guard
- [x] Stage 2–3: chunking, pgvector + FTS hybrid retrieval, optional reranker, baselines A/B, eval harness
- [x] Stage 4: custom read-only MCP server (9 tools)
- [x] Stage 5: explicit LangGraph `StateGraph` agent with budgets, verification, and streaming
- [x] Stage 6: deterministic metadata + AST public API signals, three-state symbol grounding, post-graph impact scan, repo cache
- [x] Stage 7: optional self-hosted Langfuse observability + redaction + pricing
- [x] Stage 8: guardrails (untrusted delimiting, injection flagging/down-weighting, secret/email redaction, central read-only policy) + adversarial suite
- [x] Stage 9: CI evaluation gate (`evals/thresholds.yaml`, replay smoke eval, artifacts), README, decisions skeleton, demo script
- [ ] Stage 10: Public FastAPI server (BYOK, SSE streaming, gallery, rate limits)
- [ ] Stage 11: React + Vite + TypeScript web frontend
- [ ] Stage 12: Self-host packaging, agent skill (`SKILL.md`) + MCP distribution

---

## License

MIT
