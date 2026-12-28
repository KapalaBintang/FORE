# Upgrade Risk Analyst

Before you upgrade a Python library, find out what can break, with sources.

## Quickstart (3 lines, no Docker, no Postgres, no LLM key)

Verified from the built `0.13.0` wheel in a clean Python 3.12 virtual environment (`23` packages, `18.1 MB`, no `torch`; build the wheel first with `uv build --wheel` and activate the venv):

```bash
uv pip install dist/repo_analyst-0.13.0-py3-none-any.whl
repo-analyst quickcheck httpx 0.27.0 0.28.0
repo-analyst scan ./sample_app --to httpx==0.28.0
```

> **Not yet published to PyPI:** `pip install repo-analyst` and `uvx repo-analyst quickcheck httpx 0.27.0 0.28.0` are **not yet published**. Install from the locally built wheel until `v0.13.0` is released. Optional: set `GITHUB_TOKEN` to raise GitHub's 60 req/hr anonymous limit.

Give it a package and two versions. In lightweight mode (`quickcheck`, `scan`, and the GitHub Action), it computes deterministic PyPI metadata diffs, static AST public API diffs, and local AST usage scans with zero database and zero LLM keys. In full mode (`check`, MCP server, web UI), it also gathers release notes, changelogs, migration guides, commits, merged PRs, and post-release issues to produce a cited **risk report**. When evidence is thin or only deterministic signals ran, it returns `unknown` instead of calling the upgrade safe.

> **Status:** Stages 0–13 (ingestion, retrieval, 11-tool MCP server, LangGraph agent, deterministic signals, impact scan, observability, guardrails, CI gate, public FastAPI server with BYOK/SSE/gallery, React + Vite + TypeScript web frontend, self-host Docker/packaging, `upgrade-risk` agent skill, and Stage 13 lightweight install + `quickcheck` + `scan` + GitHub Action) are implemented. Post-fix evaluation is in progress; unrecorded benchmark cells are marked `TBD`. The GitHub Action is **unverified** on a live PR.

---

## Why this project

Developers postpone upgrades because it is hard to see what will break across changelogs, PRs, issues, and source diffs — even when maintainers follow semantic versioning.

This project tests one hypothesis and measures it: **some breaking changes appear only in PRs and issues, not in the changelog, and an agent that reads all of them finds more than a changelog-only approach.** The evaluation reports the result either way.

---

## What a report contains

- **Verdict:** `low`, `medium`, `high`, or `unknown` (with the reason)
- **Findings:** category, severity, affected symbols, citation verification status, AST symbol grounding status, and evidence links
- **Regressions:** issues opened after the target release that report breakage
- **Recommended steps:** a grounded checklist you can paste into a PR
- **Coverage & Not Found:** which sources were found, which were missing, truncation notes, and what was not analyzed
- **Impact scan (optional):** deterministic local AST usage scan showing which findings touch your project and which show no usage (runs after the agent graph; user source never enters prompts, caches, traces, or DB)

Low-coverage cases and deterministic `signals-only` reports (where changelog, PR, and issue text are not analyzed) never emit `low` and return `unknown` when coverage is insufficient or no high/medium deterministic breaks are found.

---

## Ways to use

| Mode | Who provides the LLM | Good for |
|---|---|---|
| Lightweight CLI (`quickcheck` / `scan`, Stage 13) | None (zero LLM, zero DB, zero Docker; optional `GITHUB_TOKEN`) | Fast cited metadata + static AST diffs and local `file:line` impact checks without uploading source code |
| GitHub Action (`action.yml`, Stage 13 — **unverified** on a live PR) | None (uses `${{ github.token }}` only) | Automatic PR comments + Job Summary on `requirements*.txt` / `pyproject.toml` pin bumps (`examples/workflows/upgrade-risk.yml`) |
| Self-host CLI & MCP (available now) | You install the repo (`[all]` extras) and put your key in `.env` | Full changelog/PR/issue synthesis while keeping your key and code off someone else's server |
| Public FastAPI server (available now, Stage 10) | User supplies `X-LLM-Api-Key` per request (BYOK). Without a key: precomputed static gallery and deterministic `signals-only` mode (zero LLM calls) | Programmatic access, permalinks, SSE progress, and badges (`docs/api.md`) |
| Web frontend (available now, Stage 11) | Browser UI (`web/`) over the Stage 10 BYOK API (memory-only keys by default; signals-only without a key; zero analytics) | Trying it quickly in a browser or self-hosting via `SELF_HOST=true` |
| Agent skill + MCP (available now, Stage 12) | Your own agent and model via `skills/upgrade-risk/SKILL.md` + `repo-analyst mcp` (11 read-only tools, zero LLM inside) | People who already work in an agent; no LLM key is given to this app (`docs/install.md`) |

**BYOK handling rules (enforced in redaction & sentinel tests).** User keys arrive only in HTTP headers (`X-LLM-Api-Key`, `X-GitHub-Token`), are held in memory for the single job only, and are never stored, logged, traced, cached, checkpointed, or included in error messages. Hosted mode enforces a provider allowlist; custom `X-LLM-Base-Url` requires `SELF_HOST=true` to prevent SSRF.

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
    GRAPH <--> LLM["app/llm OpenRouterClient (:free models / BYOK provider allowlist, 429 backoff, quota guard, response cache)"]
    GRAPH --> REP["Cited UpgradeReport (Markdown + JSON)"]
    REP --> IMP["Optional Post-Graph Impact Scan (local AST, zero LLM/trace exposure)"]

    API["FastAPI Public API (BYOK, SSE, rate limits, static gallery, /r/{id}, /badge/{id}.svg)"] <--> GRAPH
    API --> SIG

    GRAPH -. "optional traces (content off by default)" .-> LF["Self-Hosted Langfuse (docker compose --profile obs)"]
    EVAL["Eval & Adversarial Harness (evals/)"] -. "replay cache + thresholds.yaml" .-> CI["GitHub Actions CI Gate"]
```

**Agent graph:** `resolve -> plan -> parallel collect (Send) -> gather -> signals -> classify -> assess_regressions -> assess -> optional followup -> synthesize -> verify -> optional revision -> finalize`. The full compiled diagram lives in [`docs/agent-graph.md`](docs/agent-graph.md).

---

## Features

- **Package resolution & ingestion:** resolves PyPI metadata to a public GitHub repo (with `--repo` override and TTL repo cache in `docs/memory.md`), maps versions to tags without guessing, slices changelogs, and collects earliest post-release issues within a bounded 90-day window into Postgres and frozen schema-v2 JSONL snapshots.
- **Deterministic signals without an LLM:** `requires_python` and `requires_dist` diffs plus AST public API diffs (recursive base-class inheritance resolution, canonical re-export alias deduplication, import-path change detection, grouped parameter removals, and three-state symbol grounding: `grounded`, `cannot_check`, `symbol_not_found`).
- **Hybrid retrieval:** versioned chunking, CPU `sentence-transformers` embeddings (`BAAI/bge-small-en-v1.5`), pgvector HNSW + Postgres FTS with Reciprocal Rank Fusion, and optional cross-encoder reranker (`BAAI/bge-reranker-v2-m3`).
- **Custom read-only MCP server:** 9 read-only tools over `db`, `snapshot`, or `live` sources with stable `evidence_id`s, conservative token-bounded pagination, and structured error codes (`docs/mcp-tools.md`).
- **Explicit LangGraph `StateGraph`:** parallel source collection, bounded replan/followup, single-pass batched citation verification, step/request/token/wall-time budgets, explicit `stop_reason`, and optional Postgres checkpointing.
- **Public FastAPI server & BYOK (`docs/api.md`):** async job queue with SSE node streaming (`/v1/reports/{id}/events`), ephemeral header-only BYOK keys with hosted provider allowlist and SSRF protection, per-IP rate limits and concurrency caps, strict CSP/security headers and CORS allowlist, 16 static precomputed gallery reports (`/v1/gallery`), safe HTML/JSON permalinks (`/r/{id}`), and SVG verdict badges (`/badge/{id}.svg`).
- **Guardrails & adversarial suite:** delimited `<untrusted_data>` prompt blocks with breakout escaping, injection heuristics that flag/log/down-weight without silently dropping, process-wide secret and email PII redaction, a single frozen read-only `PermissionPolicy` with HTTPS host allowlist (`pypi.org`, `api.github.com`), and `evals/adversarial/`.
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
| Public API | FastAPI, Uvicorn (SSE streaming, BYOK, static gallery) |
| LLM | OpenRouter (`:free` models first) + allowlisted OpenAI-compatible BYOK providers via `langchain-openai` behind `app/llm` |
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

## Full setup (agent, Postgres, web UI, MCP)

**Prerequisites:** Python 3.12, [`uv`](https://github.com/astral-sh/uv), Docker, a read-only GitHub token (`GITHUB_TOKEN`), and an OpenRouter API key (`OPENROUTER_API_KEY`).

> **Lightweight base vs. optional extras:** The base wheel installs only `23` packages (`18.1 MB`, no `torch`) for `quickcheck`, `scan`, and deterministic signals. Full agent, Postgres/pgvector, retrieval/embeddings, MCP, FastAPI server, and Langfuse dependencies live in optional extras (`db`, `embeddings`, `agent`, `mcp`, `server`, `obs`, or `all`). `uv sync --locked --all-extras` installs the full development environment (pinning CPU-only PyTorch from `https://download.pytorch.org/whl/cpu`).

```bash
# 1. Clone and install
git clone https://github.com/KapalaBintang/FORE.git
cd FORE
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

# 10. Start the read-only FastAPI server + built frontend locally (SELF_HOST=true by default)
uv run repo-analyst serve --host 127.0.0.1 --port 8000

# Or start the one-command Docker self-host stack (app + Postgres/pgvector, bound to 127.0.0.1)
docker compose -f docker-compose.self-host.yml up --build

# 11. Build and run the React + Vite + TypeScript web frontend (web/)
cd web
npm install
npm run build
# Dev mode with Vite proxy to http://127.0.0.1:8000:
npm run dev
# Or serve the built web/dist directly from FastAPI in self-host mode:
# SELF_HOST=true uv run repo-analyst serve --host 127.0.0.1 --port 8000
```

**Run tests, validation, and evaluation suites**

```bash
# Lint, format, and Python unit/integration tests
uv run ruff check .
uv run ruff format --check .
uv run pytest -q

# Frontend typecheck, Vitest unit/integration tests, and Playwright E2E smoke test
cd web
npm run typecheck
npm test
npm run test:e2e
cd ..

# Validate gold dataset (zero LLM calls)
uv run repo-analyst eval-validate evals/datasets/cases.jsonl

# Run CI smoke retrieval + replay-mode agent gate locally (zero live LLM calls)
uv run python scripts/seed_ci_smoke.py
uv run repo-analyst eval --suite retrieval --dataset evals/ci_smoke/cases.jsonl --split dev --check
LLM_CACHE_MODE=replay OPENROUTER_MODEL=nvidia/nemotron-3.5-super-vl:free OPENROUTER_API_KEY=replay-only \
  uv run repo-analyst eval --suite report --mode agent+signals --dataset evals/ci_smoke/cases.jsonl --split dev --top-k 12 --max-wall-seconds 300 --check

# Run offline adversarial guardrail checks (illustrative examples only)
uv run repo-analyst eval-adversarial evals/adversarial/examples.jsonl
```

---

## Project structure

```text
FORE/
├── app/
│   ├── agent/            # LangGraph StateGraph, nodes, budgets, trace, baselines A/B
│   ├── api/              # FastAPI public API, BYOK jobs, SSE, rate limits, gallery, badges
│   ├── db/               # Synchronous psycopg stores, migrations runner
│   ├── guardrails/       # Untrusted delimiting, injection heuristics, redaction, central policy
│   ├── impact/           # Deterministic post-graph AST impact scan over user code
│   ├── ingestion/        # PyPI + GitHub clients, tag mapping, changelog slicing, v2 snapshots
│   ├── llm/              # OpenRouter/BYOK client, provider allowlist, models cache, quota guard
│   ├── mcp_server/       # 9 read-only MCP tools, pagination, input validation
│   ├── memory/           # Package-to-repo cache with TTL expiry
│   ├── obs/              # Optional Langfuse tracing, secret redaction, pricing
│   ├── report/           # UpgradeReport schema, coverage rules, signals-only builder, rendering
│   ├── retrieval/        # Fixed & semantic chunking, vector + FTS hybrid, optional reranker
│   ├── signals/          # Deterministic PyPI metadata diff and AST public API diff
│   ├── action.py         # GitHub Action runner (PR diff + local AST scan + PR comment)
│   ├── cli.py            # Typer CLI entrypoint (quickcheck, scan, check, serve, mcp, eval)
│   ├── config.py         # pydantic-settings configuration
│   ├── extras.py         # Lazy optional-extra loader with install hints
│   ├── quickcheck.py     # Zero-DB, zero-LLM deterministic quickcheck + disk cache
│   └── scan.py           # Local project dependency + AST usage scanner
├── data/
│   └── gallery/          # 16 static precomputed signals-only gallery JSON reports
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
│   ├── api.md            # Public FastAPI headers, BYOK rules, limits, SSE, and errors
│   ├── decisions.md      # Recorded architecture/eval decisions + decision skeleton
│   ├── install.md        # Local, Docker self-host, MCP client, and SKILL.md install guide
│   ├── launch.md         # Demo walkthrough, 3-mode comparison, and benchmark table
│   ├── mcp-tools.md      # Read-only MCP tool reference (11 tools)
│   ├── memory.md         # Cache and memory privacy rules
│   └── observability.md  # Langfuse setup, privacy, and cost tracking
├── examples/
│   └── workflows/        # Example least-privilege GitHub Action workflow
├── skills/
│   └── upgrade-risk/     # Agent skill (SKILL.md + references/report-schema.md)
├── scripts/
│   ├── build_gallery.py  # Rebuilds static data/gallery/*.json entries (zero LLM calls)
│   ├── demo.md           # Step-by-step demo recording script
│   ├── export_agent_graph.py
│   ├── list_free_models.py
│   ├── metrics_report.py
│   └── seed_ci_smoke.py
├── tests/                # Python unit and integration tests
├── web/                  # React + Vite + TypeScript + Tailwind frontend (Vitest + Playwright)
├── .github/workflows/ci.yml
├── action.yml            # Composite GitHub Action (unverified on live PR)
├── Dockerfile
├── docker-compose.yml
├── docker-compose.self-host.yml
└── pyproject.toml
```

---

## Evaluation & CI Gate

### Dataset

- Currently **10 hand-verified gold cases** (`6 dev`, `4 test`) in `evals/datasets/cases.jsonl` with frozen schema-v2 snapshots and `0` validation violations (target: ~25 cases).
- Case mix: major upgrades, minor/patch controls, hidden breaking changes absent from changelogs, and low-coverage cases.
- Adversarial guardrail format and runner live in `evals/adversarial/` across 5 categories (`injection_release_notes`, `injection_issue_pr`, `ssrf_malicious_input`, `prompt_leak`, `malformed_tool_output`); `examples.jsonl` is illustrative only while the human-authored `cases.jsonl` set is `TBD`.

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

> **Agent budgets & prompt versioning:** Both `repo-analyst check` and `repo-analyst eval --suite report` read `AGENT_MAX_TOKENS` (default `24000`; raised to `60000` in dev evaluation runs) and `AGENT_MAX_WALL_SECONDS` (default `120.0`, overridable via `--max-wall-seconds`). Prompt versions (`classify_v1`, `synthesize_v2`, `verify_v1`) and budgets are recorded in `run_trace`, eval JSON files, and the test-split ledger (`evals/results/test_split_runs.jsonl`).

---

## LLM usage and free-tier limits

Models whose ids end in `:free` cost \$0 per token but are rate limited (typically 20 requests/min and 50 requests/day on OpenRouter free tier, rising to 1,000/day for accounts with credit purchases). The project handles this via:

- A single LLM gateway (`app/llm`) with 429 retry/backoff, fallback models, a local daily quota guard, and a Postgres response cache (`readwrite` / `replay` / `off`).
- Zero-LLM retrieval evals, zero-LLM deterministic signals, and strict `replay` mode in CI.
- Configurable model IDs (`OPENROUTER_MODEL`, `OPENROUTER_FALLBACK_MODELS`); use `uv run python scripts/list_free_models.py` to find currently active `:free` models supporting tool calling and structured output.

Only public GitHub and PyPI data is sent to free models.

---

## Results

> **Evaluation scope and caveats:** The table below reports **dev-split** results (`n=6`, `evals/datasets/cases.jsonl`) with `OPENROUTER_MODEL=nvidia/nemotron-3.5-super-vl:free`, `AGENT_MAX_TOKENS=60000`, and `AGENT_MAX_WALL_SECONDS=600`. **Held-out test-split results are pending (`TBD`).** Note two methodological caveats recorded in [`docs/decisions.md`](docs/decisions.md): (1) test-split cases were seen before two fixes — the AST public API diff inheritance/re-export fix (`643d28c`) and the citation-judge passage/batching fix (`58c2b65`) — so post-fix test numbers cannot be treated as strictly blind; and (2) all gold labels in `evals/datasets/cases.jsonl` are self-authored.

### Baselines vs. agent vs. skill (`evals/datasets/cases.jsonl`, dev split, `n=6`)

| Mode | Recall | Precision | Hidden recall | Citation acc | Groundedness | Unjudged | Verdict match | Controls | Coverage honesty | Reqs / report | Source JSON |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `baseline-a` (changelog-only) | 0.3867 | 0.2923 | 0.3000 | 1.0000 | 1.0000 | 0\* | 0.8333 (5/6) | 0/1 | 1/1 | 1.00 | `evals/results/report_baseline-a_20261226T010012Z.json` |
| `baseline-b` (single-pass RAG) | 0.3067 | 0.2177 | 0.1000 | 0.9000 | 0.9000 | 0 | 0.5000 (3/6) | 0/1 | 1/1 | 1.00 | `evals/results/report_baseline-b_20261227T030643Z.json` |
| `agent` (LangGraph, no signals) | 0.5533 | 0.2317 | 0.3000 | 1.0000 | 1.0000 | 0 | 0.6667 (4/6) | 0/1 | 1/1 | 6.67 | `evals/results/report_agent_20261227T031914Z.json` |
| `agent+signals` (LangGraph + AST/PyPI signals) | 0.5533 | 0.2236 | 0.3000 | 0.9821 | 0.9527 | 0\* | 0.6667 (4/6) | 0/1 | 1/1 | 6.50 | `evals/results/report_agent+signals_20261226T011149Z.json` |
| `skill` (MCP bundle + `SKILL.md`) | TBD | TBD | TBD | TBD | TBD | TBD | TBD | TBD | TBD | TBD | TBD (fake-LLM tested only) |

*\*`baseline-a` and `agent+signals` were recorded before `total_unjudged_citations` was added to the summary schema; all judge batches succeeded in those runs with 0 unjudged findings. Held-out test-split results (`split=test`) are pending (`TBD`); see also [`docs/launch.md`](docs/launch.md).*

### Retrieval experiments

| Configuration | Hit rate@5 | MRR | p50 latency |
| --- | ---: | ---: | ---: |
| Fixed-size chunks (300 tokens, 50 overlap), vector only | TBD | TBD | TBD |
| Semantic chunking, vector only | TBD | TBD | TBD |
| Semantic chunking + hybrid | TBD | TBD | TBD |
| Hybrid + reranker | TBD | TBD | TBD |

Run `uv run repo-analyst experiments --dataset evals/datasets/cases.jsonl --split dev` to populate this table.

### Control, honesty, and adversarial safety

- Control pass rate, low-coverage honesty rate, and live adversarial block rate (human-authored `evals/adversarial/cases.jsonl`): `TBD` (post-fix evaluation in progress).

### Frontend quality (Stage 11)

- Lighthouse accessibility score (`web/`): `TBD` (human to run Lighthouse against `npm run preview` or `SELF_HOST=true uv run repo-analyst serve` and record the measured score here).

---

## Testing the GitHub Action on a throwaway repo

The composite Action (`action.yml`) is currently **unverified** on a live GitHub pull request. To test it before tagging/publishing `v0.13.0`, pin it to a pushed **commit SHA** instead of `@v0.13.0`:

1. Push your branch to `KapalaBintang/FORE` and copy the full 40-character commit SHA (`git rev-parse HEAD`).
2. Create a throwaway GitHub repository with two files on `main`:
   - `requirements.txt` containing `httpx==0.27.0`
   - `client.py` containing `import httpx` and `httpx.Client(proxies={"http://": "http://proxy.local"})`
3. Add `.github/workflows/upgrade-risk.yml` to `main` (replace `<COMMIT_SHA>` with the SHA from step 1):

```yaml
name: Upgrade Risk Check
on:
  pull_request:
    paths:
      - "**/requirements*.txt"
      - "**/pyproject.toml"
permissions:
  contents: read
  pull-requests: write
jobs:
  upgrade-risk:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: KapalaBintang/FORE@<COMMIT_SHA>
        with:
          max-packages: "5"
```

4. Open a pull request that changes `requirements.txt` from `httpx==0.27.0` to `httpx==0.28.0`.
5. Confirm the workflow runs without extra secrets, posts one updatable PR comment flagging `client.py:2` (or wherever `proxies=` appears) with old+new source links, writes the same report to the Job Summary, and updates the existing comment in place if you push a second commit to the PR.

---

## Failure handling & limitations

| Failure | Behavior |
| --- | --- |
| Version cannot be mapped to a tag | Report `unknown` with the reason and a compare link |
| No changelog or few releases | Low coverage, verdict `unknown`, list what was searched |
| Signals-only / `quickcheck` / `scan` | Deterministic signals only, never emits `low`, discloses changelog/PR/issue text were not analyzed |
| GitHub rate limit | Backoff + disk cache (`quickcheck`/`scan`) or ETag cache; partial results are labeled in coverage |
| Tool error or malformed tool output | Retry once, fail gracefully with structured error, continue with remaining evidence |
| Malformed model output | Validate with Pydantic, retry once; citation judge splits failing batches and marks single-item failures `unjudged` |
| LLM quota exhausted or model unavailable | Try fallback models; otherwise return a partial report with `stop_reason` (cached responses still replay) |
| Budget exhausted | Stop at the step, request, token, or wall-time limit and return what is known |
| Shallow clone in GitHub Action | `git diff` fails with exit code 1 and an explicit error asking for `fetch-depth: 0` (never silently reports "no changes") |

### Limitations (quickcheck, scan, Action, and full agent)

- **What `quickcheck` and `scan` do not detect:**
  - Changelog-only, PR-only, and issue-only breaking changes or post-release regressions — `quickcheck`, `scan`, and the Action do **not** read changelog, PR, or issue text and never emit `low`.
  - **Dynamic `__getattr__` removals and runtime re-exports:** static AST diffing does not execute module `__getattr__` branches, dynamic `setattr` exports, or inspect external dependencies (for example, `flask.escape` and `flask.Markup` in Flask 2.3.3 -> 3.0.0).
  - Behavioral changes that do not alter public signatures or PyPI metadata (e.g., changed defaults computed at runtime, subtle protocol/error-type changes).
- **Static AST impact scan limits:** `scan` (and `--scan` / the Action) parses local Python files statically without executing user code or sending it off-machine; it misses dynamic imports (`importlib.import_module`), `getattr`/`eval`/`exec`, complex alias propagation, and inferred runtime types.
- **Dependency files supported:** `scan` and the GitHub Action read only `requirements*.txt` and `pyproject.toml` with exact `==` pins. Lock files (`uv.lock`, `poetry.lock`, `Pipfile.lock`, `pdm.lock`) are **not** read, and unpinned specifiers (e.g. `>=`, `~=`) are reported explicitly rather than guessed.
- **Anonymous GitHub rate limits:** without `GITHUB_TOKEN`, GitHub's 60 requests/hour anonymous IP limit yields partial coverage (or PyPI-metadata-only fallback when rate-limited); setting `GITHUB_TOKEN` raises the API limit and unlocks larger default request/file caps.
- **GitHub Action verification status:** `action.yml` and `examples/workflows/upgrade-risk.yml` are **unverified** on a live GitHub pull request (only offline unit/integration tests, including untrusted-checkout isolation and shallow-clone failure tests, have been run).
- **Request-heavy remote GitHub repo scan:** `scan_github_repo` (`app/impact/scan.py`) makes one GitHub REST API request per requirements file and per `.py` file (up to `ImpactScanLimits.max_files`), which quickly exhausts the 60 req/hr unauthenticated GitHub rate limit; use local `repo-analyst scan ./path` / `--scan ./path` or provide `GITHUB_TOKEN`.
- **Maintenance-branch PR window cutoff (full ingestion):** PR collection starts at `from_version`'s PyPI upload timestamp, so PRs merged onto `main` before a maintenance patch release was uploaded can be missed (see [`docs/decisions.md`](docs/decisions.md)).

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
- [x] Stage 10: Public FastAPI server (BYOK, SSE streaming, gallery, permalinks, SVG badges, rate limits)
- [x] Stage 11: React + Vite + TypeScript web frontend (`web/`, BYOK key storage rules, SSE progress, sanitized Markdown, Vitest + Playwright smoke test, self-host SPA serving)
- [x] Stage 12: Self-host packaging (`repo-analyst` / `repo-analyst-mcp`, `Dockerfile` + `docker-compose.self-host.yml`), 2 skill-mode MCP tools (`get_evidence_bundle`, `scan_impact`), refined `skills/upgrade-risk/`, scripted `skill` eval mode, `docs/install.md`, and `docs/launch.md`
- [x] Stage 13: Lightweight wheel without `torch` (optional extras), zero-DB/zero-LLM `quickcheck` and local `scan` commands, isolated least-privilege GitHub Action (`action.yml` + `examples/workflows/upgrade-risk.yml`, unverified on live PR), 3-line quickstart and limitations docs

---

## License

MIT
