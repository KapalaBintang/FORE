# Upgrade Risk Analyst — Full Reference & Setup Guide

Detailed setup instructions, mode comparisons, MCP tool inventory, tech stack, project layout, CI evaluation gate, failure handling, and project roadmap moved from the main [README](../README.md).

---

## Ways to use

| Mode | Who provides the LLM | Good for |
|---|---|---|
| Lightweight CLI (`quickcheck` / `scan`) | None (zero LLM, zero DB, zero Docker; optional `GITHUB_TOKEN`) | Fast cited metadata + static AST diffs and local `file:line` impact checks without uploading source code |
| GitHub Action (`action.yml` — verified on a live same-repo PR; second-push updates and fork PRs still untested live) | None (uses `${{ github.token }}` only) | Automatic PR comments + Job Summary on `requirements*.txt` / `pyproject.toml` pin bumps (`examples/workflows/upgrade-risk.yml`) |
| Self-host CLI & MCP | You install the repo (`--all-extras`) and put your key in `.env` | Full changelog/PR/issue synthesis while keeping your key and code off someone else's server |
| Public FastAPI server | User supplies `X-LLM-Api-Key` per request (BYOK). Without a key: precomputed static gallery and deterministic `signals-only` mode (zero LLM calls) | Programmatic access, permalinks, SSE progress, and badges ([`docs/api.md`](api.md)) |
| Web frontend (`web/`) | Browser UI over the BYOK API (memory-only keys by default; signals-only without a key; zero analytics) | Trying it quickly in a browser or self-hosting via `SELF_HOST=true` |
| Agent skill + MCP | Your own agent and model via `skills/upgrade-risk/SKILL.md` + `repo-analyst mcp` (11 read-only tools, zero LLM inside) | Developers who already work in a coding agent; no LLM key is given to this app ([`docs/install.md`](install.md)) |

**BYOK handling rules (enforced in redaction and sentinel tests).** User keys arrive only in HTTP headers (`X-LLM-Api-Key`, `X-GitHub-Token`), are held in memory for the single job only, and are never stored, logged, traced, cached, checkpointed, or included in error messages. Hosted mode enforces a provider allowlist; custom `X-LLM-Base-Url` requires `SELF_HOST=true` to prevent SSRF.

---

## Full architecture

```mermaid
flowchart LR
    IN["Input: package, from_version, to_version"] --> POLICY["Central Guardrail Policy (read-only, pypi.org + api.github.com)"]
    POLICY --> ING["Ingestion (PyPI + GitHub REST, 90-day issue window, v2 snapshots)"]
    PYPI["PyPI JSON API"] --> ING
    GH["GitHub REST API"] --> ING
    ING --> DB[("PostgreSQL + pgvector HNSW + FTS")]

    IN --> GRAPH["LangGraph StateGraph (resolve -> plan -> parallel collect -> gather -> signals -> classify -> assess_regressions -> assess -> followup -> synthesize -> verify -> finalize)"]
    GRAPH <--> GW["ToolGateway (InProcess / MCP stdio)"]
    GW <--> MCP["Read-only MCP Server (11 tools, token-bounded pagination)"]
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

**Agent graph:** `resolve -> plan -> parallel collect (Send) -> gather -> signals -> classify -> assess_regressions -> assess -> optional followup -> synthesize -> verify -> optional revision -> finalize`. The compiled graph diagram lives in [`docs/agent-graph.md`](agent-graph.md).

---

## Detailed features

- **Package resolution and ingestion:** resolves PyPI metadata to a public GitHub repo (with `--repo` override and TTL repo cache in [`docs/memory.md`](memory.md)), maps versions to tags without guessing, slices changelogs, and collects earliest post-release issues within a bounded 90-day window into Postgres and frozen schema-v2 JSONL snapshots.
- **Deterministic signals without an LLM:** `requires_python` and `requires_dist` diffs plus AST public API diffs (recursive base-class inheritance resolution, canonical re-export alias deduplication, import-path change detection, grouped parameter removals with old+new line anchors, and three-state symbol grounding: `grounded`, `cannot_check`, `symbol_not_found`).
- **Hybrid retrieval:** versioned chunking, CPU `sentence-transformers` embeddings (`BAAI/bge-small-en-v1.5`), pgvector HNSW + Postgres FTS with Reciprocal Rank Fusion, and optional cross-encoder reranker (`BAAI/bge-reranker-v2-m3`).
- **Custom read-only MCP server:** 11 read-only tools over `db`, `snapshot`, or `live` sources with stable `evidence_id`s, conservative token-bounded pagination, and structured error codes ([`docs/mcp-tools.md`](mcp-tools.md)).
- **Explicit LangGraph `StateGraph`:** parallel source collection, bounded replan/followup, single-pass batched citation verification, step/request/token/wall-time budgets, explicit `stop_reason`, and optional Postgres checkpointing.
- **Public FastAPI server and BYOK ([`docs/api.md`](api.md)):** async job queue with SSE node streaming (`/v1/reports/{id}/events`), ephemeral header-only BYOK keys with hosted provider allowlist and SSRF protection, per-IP rate limits and concurrency caps, strict CSP/security headers and CORS allowlist, 16 static precomputed gallery reports (`/v1/gallery`), safe HTML/JSON permalinks (`/r/{id}`), and SVG verdict badges (`/badge/{id}.svg`).
- **Guardrails and adversarial suite:** delimited `<untrusted_data>` prompt blocks with breakout escaping, injection heuristics that flag/log/down-weight without silently dropping, process-wide secret and email PII redaction, a single frozen read-only `PermissionPolicy` with HTTPS host allowlist (`pypi.org`, `api.github.com`), and `evals/adversarial/`.
- **Observability:** optional self-hosted Langfuse tracing behind the Docker Compose `obs` profile ([`docs/observability.md`](observability.md)), with prompt/response capture off by default (`LANGFUSE_CAPTURE_CONTENT=false`) and explicit secret redaction.
- **CI evaluation gate:** `evals/thresholds.yaml` + `repo-analyst eval --check` running retrieval eval (zero LLM calls), agent smoke eval in strict `LLM_CACHE_MODE=replay`, and offline adversarial checks in GitHub Actions with JSON result artifacts.

---

## MCP tools (11 read-only tools)

All 11 tools registered in `app/mcp_server/tools.py` are read-only (full schemas in [`docs/mcp-tools.md`](mcp-tools.md)):

| Tool | Description |
|---|---|
| `resolve_package` | Resolve a PyPI package and version window to repository, matched tags, and metadata diff summary |
| `list_releases` | List GitHub releases between two versions |
| `get_changelog_section` | Return sliced changelog or migration-guide sections for a version window |
| `compare_versions` | Inspect commits, changed files, and bounded diff chunks between two tags |
| `search_prs` | Search merged GitHub PRs in the upgrade window |
| `search_issues` | Search post-release GitHub issues opened after the target release |
| `search_code_context` | Hybrid/vector/keyword retrieval over indexed chunks scoped to one package window |
| `get_file_at_tag` | Read bounded repository file contents at a given git tag |
| `get_upgrade_signals` | Run deterministic PyPI metadata diff, AST public API diff, and symbol index |
| `get_evidence_bundle` | Return a single size-bounded, cited evidence bundle across compare, changelog, releases, PRs, and issues |
| `scan_impact` | Run a deterministic local AST and requirements impact scan without echoing user source code |

---

## Tech stack

| Layer | Choice |
|---|---|
| Language | Python 3.12, `uv` |
| Validation | Pydantic v2, `pydantic-settings` |
| Public API | FastAPI, Uvicorn (SSE streaming, BYOK, static gallery) |
| Web UI | React, Vite, TypeScript, Tailwind CSS (`web/`) |
| LLM | OpenRouter (`:free` models first) + allowlisted OpenAI-compatible BYOK providers via `langchain-openai` behind `app/llm` |
| Agent orchestration | LangGraph (explicit `StateGraph`, optional Postgres checkpointer) |
| MCP | MCP Python SDK (FastMCP) + `InProcessToolGateway` / `McpToolGateway` |
| Sources | PyPI JSON API, GitHub REST API via `httpx` |
| Code analysis | Python `ast` |
| Storage | PostgreSQL + `pgvector` + Postgres full-text search (synchronous `psycopg`) |
| Embeddings / reranker | `BAAI/bge-small-en-v1.5`, optional `BAAI/bge-reranker-v2-m3` (`sentence-transformers`, CPU PyTorch) |
| CLI | Typer (`repo-analyst`, `repo-analyst-mcp`) |
| Evaluation | `pytest`, custom retrieval/report/adversarial harness, YAML threshold gate |
| Observability | Self-hosted Langfuse v3 (optional `obs` Docker Compose profile) |
| CI | GitHub Actions (`lint-and-test`, `eval-gate`, `web-check`) |
| Local infra | Docker Compose |

---

## Full setup (agent, Postgres, web UI, MCP)

**Prerequisites:** Python 3.12, [`uv`](https://github.com/astral-sh/uv), Docker, a read-only GitHub token (`GITHUB_TOKEN`), and an OpenRouter API key (`OPENROUTER_API_KEY`).

> **Lightweight base vs. optional extras:** The base wheel installs only `23` packages (`18.1 MB`, no `torch`) for `quickcheck`, `scan`, and deterministic signals. Full agent, Postgres/pgvector, retrieval/embeddings, MCP, FastAPI server, and Langfuse dependencies live in optional extras (`db`, `embeddings`, `agent`, `mcp`, `server`, `obs`, or `all`). `uv sync --locked --all-extras` installs the full development environment (pinning CPU-only PyTorch from `https://download.pytorch.org/whl/cpu`).

```bash
# 1. Clone and install full development extras
git clone https://github.com/KapalaBintang/FORE.git
cd FORE
uv sync --locked --all-extras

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

### Tests, validation, and evaluation commands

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

## Testing the GitHub Action on a throwaway repo

The composite Action (`action.yml`) is **verified on a live same-repo pull request** ([bintang25272552-web/fore-test#1](https://github.com/bintang25272552-web/fore-test/pull/1): comment posted, `client.py:3` flagged for `proxies`, check passed, full coverage). Updating the existing comment on a second push and pull requests from forks are still untested on live PRs. To reproduce or test those remaining scenarios before tagging `v0.13.0`, pin a pushed **commit SHA** instead of `@v0.13.0`:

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
5. Confirm the workflow runs without extra secrets, posts one updatable PR comment flagging `client.py:2` with old and new source links, writes the same report to the Job Summary, and updates the existing comment in place when you push a second commit.

---

## Project structure

```text
FORE/
├── app/
│   ├── agent/            # LangGraph StateGraph, nodes, budgets, trace, baselines A/B, skill mode
│   ├── api/              # FastAPI public API, BYOK jobs, SSE, rate limits, gallery, badges
│   ├── db/               # Synchronous psycopg stores, migrations runner
│   ├── guardrails/       # Untrusted delimiting, injection heuristics, redaction, central policy
│   ├── impact/           # Deterministic post-graph AST impact scan over user code
│   ├── ingestion/        # PyPI + GitHub clients, tag mapping, changelog slicing, v2 snapshots
│   ├── llm/              # OpenRouter/BYOK client, provider allowlist, models cache, quota guard
│   ├── mcp_server/       # 11 read-only MCP tools, pagination, input validation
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
├── docs/
│   ├── assets/           # README logo and generated hero scan screenshot
│   ├── readme/           # Translated READMEs (README_id.md)
│   ├── agent-graph.md    # Generated from compiled LangGraph StateGraph
│   ├── api.md            # Public FastAPI headers, BYOK rules, limits, SSE, and errors
│   ├── decisions.md      # Recorded architecture/eval decisions
│   ├── install.md        # Local, Docker self-host, MCP client, and SKILL.md install guide
│   ├── launch.md         # Demo walkthrough, 3-mode comparison, and benchmark table
│   ├── mcp-tools.md      # Read-only MCP tool reference (11 tools)
│   ├── memory.md         # Cache and memory privacy rules
│   ├── observability.md  # Langfuse setup, privacy, and cost tracking
│   └── reference.md      # This full reference guide
├── evals/
│   ├── adversarial/      # Adversarial schema, runner, README, illustrative examples.jsonl
│   ├── ci_smoke/         # Frozen dev-only smoke snapshot + replay cache for CI gate
│   ├── datasets/         # Gold dataset (cases.jsonl) and illustrative examples.jsonl
│   ├── experiments/      # YAML retrieval experiment configs and runner
│   ├── judges/           # Versioned LLM judge prompts
│   ├── thresholds.yaml   # CI regression gate thresholds
│   └── thresholds.py     # Threshold loader and checker (--check)
├── examples/
│   ├── sample-httpx-app/ # Reproducible sample app used for the README hero image
│   └── workflows/        # Example least-privilege GitHub Action workflow
├── skills/
│   └── upgrade-risk/     # Agent skill (SKILL.md + references/report-schema.md)
├── scripts/
│   ├── build_gallery.py  # Rebuilds static data/gallery/*.json entries (zero LLM calls)
│   ├── demo.md           # Step-by-step demo recording script
│   ├── export_agent_graph.py
│   ├── list_free_models.py
│   ├── metrics_report.py
│   ├── render_readme_hero.py # Renders verbatim scan output into docs/assets/hero-scan.png
│   ├── render_web_showcase.py # Records live GSAP web hero into docs/assets/web-showcase.gif
│   └── seed_ci_smoke.py
├── tests/                # Python unit and integration tests
├── web/                  # React + Vite + TypeScript + Tailwind frontend (Vitest + Playwright)
├── .github/workflows/ci.yml
├── action.yml            # Composite GitHub Action (verified on same-repo PR; second push & forks untested live)
├── Dockerfile
├── docker-compose.yml
├── docker-compose.self-host.yml
└── pyproject.toml
```

---

## Evaluation, CI gate, and pending tables

### Dataset and CI gate

- **Gold dataset:** 10 hand-verified gold cases (`6 dev`, `4 test`) in `evals/datasets/cases.jsonl` with frozen schema-v2 snapshots and `0` validation violations (target: ~25 cases).
- **Adversarial suite:** `evals/adversarial/` covers 5 categories (`injection_release_notes`, `injection_issue_pr`, `ssrf_malicious_input`, `prompt_leak`, `malformed_tool_output`); `examples.jsonl` is illustrative only while the human-authored `cases.jsonl` set is `TBD`.
- **CI gate (`.github/workflows/ci.yml`):**
  1. `lint-and-test`: `ruff check`, `ruff format --check`, and `pytest`.
  2. `eval-gate` (with `pgvector/pgvector:pg16` service container): seeds `evals/ci_smoke/`, runs retrieval eval (`--check`, zero LLM), runs `agent+signals` smoke eval in strict `LLM_CACHE_MODE=replay` (`--check`, zero live LLM calls), runs offline `eval-adversarial`, and uploads JSON result artifacts. Live OpenRouter runs execute only via manual `workflow_dispatch` with `run_live_eval=true`.
  3. `web-check`: Node setup, `npm ci`, `typecheck`, Vitest unit tests, production build, and Playwright E2E test.
- **Agent budgets and prompt versioning:** Both `repo-analyst check` and `repo-analyst eval --suite report` read `AGENT_MAX_TOKENS` (default `24000`; raised to `60000` in dev eval runs) and `AGENT_MAX_WALL_SECONDS` (default `120.0`, overridable via `--max-wall-seconds`). Prompt versions (`classify_v1`, `synthesize_v2`, `verify_v1`) and budgets are recorded in `run_trace`, eval JSON files, and `evals/results/test_split_runs.jsonl`.

### Retrieval experiments (pending)

| Configuration | Hit rate@5 | MRR | p50 latency |
| --- | ---: | ---: | ---: |
| Fixed-size chunks (300 tokens, 50 overlap), vector only | TBD | TBD | TBD |
| Semantic chunking, vector only | TBD | TBD | TBD |
| Semantic chunking + hybrid | TBD | TBD | TBD |
| Hybrid + reranker | TBD | TBD | TBD |

Run `uv run repo-analyst experiments --dataset evals/datasets/cases.jsonl --split dev` to populate this table.

### Other pending measurements

- Live adversarial block rate (human-authored `evals/adversarial/cases.jsonl`): `TBD`.
- `skill`-mode evaluation (`--mode skill`): `TBD` (fake-LLM tested only).
- Lighthouse accessibility score (`web/`): `TBD`.
- MCP client installs (external desktop/editor clients): unverified.
- GitHub Action live PR coverage: verified on a live same-repo PR; updating the comment on a second push and PRs from forks remain untested live.

---

## LLM usage, free-tier limits, and observability

Models whose IDs end in `:free` cost \$0 per token but are rate-limited (typically 20 requests/min and 50 requests/day on OpenRouter's free tier, rising to 1,000/day with credit purchases). The app handles this via:
- A single LLM gateway (`app/llm`) with 429 retry/backoff, fallback models, a local daily quota guard, and a Postgres response cache (`readwrite` / `replay` / `off`).
- Zero-LLM deterministic signals (`quickcheck`, `scan`, Action), zero-LLM retrieval evals, and strict `replay` mode in CI.
- Configurable model IDs (`OPENROUTER_MODEL`, `OPENROUTER_FALLBACK_MODELS`); run `uv run python scripts/list_free_models.py` to find active `:free` models supporting tool calling and structured output.

Only public GitHub and PyPI data is sent to free models. Optional self-hosted Langfuse tracing covers the CLI `check` command only (not `eval` runs or the FastAPI web API) via `docker compose --profile obs up -d` with `LANGFUSE_CAPTURE_CONTENT=false` by default and explicit secret redaction; see [`docs/observability.md`](observability.md).

---

## Failure handling

| Failure | Behavior |
| --- | --- |
| Version cannot be mapped to a tag | Report `unknown` with the reason and a compare link |
| No changelog or few releases | Low coverage, verdict `unknown`, list what was searched |
| Signals-only / `quickcheck` / `scan` | Deterministic signals only, never emits `low`, discloses changelog/PR/issue text were not analyzed |
| GitHub rate limit or request cap | Top-level `WARNING: PARTIAL COVERAGE` banner, `"0 found so far - analysis incomplete"` when no hits yet, backoff + disk/ETag cache |
| Tool error or malformed tool output | Retry once, fail gracefully with structured error, continue with remaining evidence |
| Malformed model output | Validate with Pydantic, retry once; citation judge splits failing batches and marks single-item failures `unjudged` |
| LLM quota exhausted or model unavailable | Try fallback models; otherwise return a partial report with `stop_reason` (cached responses still replay) |
| Budget exhausted | Stop at the step, request, token, or wall-time limit and return what is known |
| Shallow clone in GitHub Action | `git diff` fails with exit code 1 and an explicit error asking for `fetch-depth: 0` (never silently reports "no changes") |

**Additional known limitations** (see also [`docs/decisions.md`](decisions.md)):
- **Request-heavy remote GitHub repo scan:** `scan_github_repo` (`app/impact/scan.py`) makes one GitHub REST API request per requirements file and per `.py` file (up to `ImpactScanLimits.max_files`), which quickly exhausts the 60 req/hr unauthenticated GitHub limit; use local `repo-analyst scan ./path` / `--scan ./path` or provide `GITHUB_TOKEN`.
- **Maintenance-branch PR window cutoff (full ingestion):** PR collection starts at `from_version`'s PyPI upload timestamp, so PRs merged onto `main` before a maintenance patch release was uploaded can be missed.

---

## Roadmap

- [x] Core CLI, PyPI/GitHub ingestion, tag mapping, OpenRouter LLM gateway + cache + quota guard
- [x] Chunking, pgvector + FTS hybrid retrieval, optional reranker, baselines A/B, eval harness
- [x] Read-only MCP server (11 tools: core evidence, signals, evidence bundle, local impact scan)
- [x] Explicit LangGraph `StateGraph` agent with budgets, verification, and streaming
- [x] Deterministic metadata + AST public API signals, three-state symbol grounding, post-graph impact scan, repo cache
- [x] Optional self-hosted Langfuse observability + redaction + cited pricing
- [x] Guardrails (untrusted delimiting, injection flagging/down-weighting, secret/email redaction, central read-only policy) + adversarial suite
- [x] CI evaluation gate (`evals/thresholds.yaml`, replay smoke eval, artifacts)
- [x] Public FastAPI server (BYOK, SSE streaming, gallery, permalinks, SVG badges, rate limits)
- [x] React + Vite + TypeScript web frontend (`web/`, BYOK storage rules, SSE progress, sanitized Markdown, Vitest + Playwright E2E)
- [x] Self-host Docker + packaging, agent skill (`skills/upgrade-risk/`), skill eval mode
- [x] Lightweight wheel without `torch` (optional extras), zero-DB/zero-LLM `quickcheck` and local `scan`, isolated least-privilege GitHub Action (verified on a live same-repo PR)
- [ ] Live PR tests for second-push comment updates and fork PR fallback
- [ ] PyPI release (`v0.13.0`)
