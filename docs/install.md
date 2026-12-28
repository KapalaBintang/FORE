# Installation, Self-Hosting, and MCP / Skill Setup

This guide covers installing `repo-analyst`, running the self-hosted web app and API locally (directly or via Docker), configuring MCP clients, and installing the `upgrade-risk` agent skill.

> **Verification status:** Paths and commands marked **verified** were executed locally in this repository's automated tests. Third-party MCP client configuration snippets and external agent skill install paths are marked **unverified** — confirm the current config file path and JSON/TOML schema in your client's official documentation before use.

---

## 1. Local Install (Python 3.12+)

### From a local checkout with `uv` (verified)

```bash
git clone https://github.com/KapalaBintang/FORE.git
cd FORE
uv sync --locked
uv run repo-analyst --help
uv run repo-analyst version
```

### Build & install wheel into an isolated environment (verified)

```bash
uv build --wheel
# Install the built wheel into a clean virtual environment:
uv venv /tmp/ra-venv --python 3.12
uv pip install --python /tmp/ra-venv dist/repo_analyst-*.whl
/tmp/ra-venv/bin/repo-analyst --help
```

### `uvx` or `pipx` from a local checkout or git URL (**unverified** — package is not published on PyPI yet)

```bash
# Local checkout (unverified with uvx/pipx externally):
uvx --from . repo-analyst --help
pipx install .
```

Console entry points defined in `pyproject.toml`:
- `repo-analyst`: full CLI (`ingest`, `index`, `check`, `mcp`, `serve`, `eval`, etc.)
- `repo-analyst-mcp`: read-only MCP stdio server directly (`--data-source db|snapshot|live`)

---

## 2. Self-Host Web App + API (One Command)

### Option A: Local process (`repo-analyst serve`, verified)

```bash
# 1. Build the React + Vite frontend once
cd web && npm ci && npm run build && cd ..

# 2. Start API + built frontend on localhost (SELF_HOST=true by default on `serve`)
uv run repo-analyst serve --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000` (health check: `http://127.0.0.1:8000/healthz`).
Pass `--no-self-host` to disable custom LLM base URLs and SPA static serving.

### Option B: Docker Compose self-host stack (`docker-compose.self-host.yml`)

Starts Postgres (`pgvector/pgvector:pg16`) and the self-hosted FastAPI + built web UI container with one command. All published ports bind strictly to `127.0.0.1` (`127.0.0.1:8000` and `127.0.0.1:5433`).

```bash
cp .env.example .env
# Optional: set OPENROUTER_API_KEY, OPENROUTER_MODEL, and GITHUB_TOKEN in .env
# (or leave blank and enter keys ephemerally in the browser UI / browse the gallery)

docker compose -f docker-compose.self-host.yml up --build
```

**Environment variables (self-host compose):**

| Variable | Default in compose | Purpose |
| --- | --- | --- |
| `SELF_HOST` | `true` | Enables built SPA serving, `.env` key fallback, and custom `X-LLM-Base-Url` (e.g. local Ollama/vLLM) |
| `DATABASE_URL` | `postgresql://repo_analyst:repo_analyst@db:5432/repo_analyst` | Local development container Postgres URL (not exposed externally) |
| `OPENROUTER_API_KEY` | *(empty)* | Optional OpenRouter key from host env / `.env` (never baked into image; `.dockerignore` excludes `.env`) |
| `OPENROUTER_MODEL` | *(empty)* | Optional explicit `:free` model ID |
| `GITHUB_TOKEN` | *(empty)* | Optional fine-grained read-only public GitHub token to raise API rate limits |
| `API_WEB_DIST_DIR` | `/app/web/dist` | Path to built frontend static files |
| `API_GALLERY_DIR` | `/app/data/gallery` | Path to 16 precomputed static gallery JSON reports |

**First run checklist:**
1. Check `http://127.0.0.1:8000/healthz` -> `{"status":"ok","mode":"self-host",...}`.
2. Open `http://127.0.0.1:8000/gallery` to inspect the 16 precomputed reports (zero LLM calls).
3. Open `http://127.0.0.1:8000/settings` to pick a free OpenRouter model or supply a local OpenAI-compatible base URL.

---

## 3. MCP Client Configuration Snippets (**unverified** in external clients)

> **Important:** The snippets below follow each client's published stdio MCP schema, but have **not** been tested inside the third-party desktop/IDE applications themselves (**unverified**). Verify the exact config file location and schema in your client's current documentation.

Replace `/path/to/FORE` with your absolute repository path (or replace `"command": "uv"` with the absolute path to `repo-analyst-mcp` from a clean venv).

### Claude Desktop (**unverified**)

Config file path (check current Anthropic docs):
- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`

```json
{
  "mcpServers": {
    "repo-analyst": {
      "command": "uv",
      "args": [
        "--directory",
        "/path/to/FORE",
        "run",
        "repo-analyst",
        "mcp",
        "--data-source",
        "live"
      ],
      "env": {
        "GITHUB_TOKEN": ""
      }
    }
  }
}
```

### Claude Code (**unverified**)

Project `.mcp.json` or CLI registration (check current Claude Code docs):

```json
{
  "mcpServers": {
    "repo-analyst": {
      "command": "uv",
      "args": [
        "--directory",
        "/path/to/FORE",
        "run",
        "repo-analyst",
        "mcp",
        "--data-source",
        "live"
      ]
    }
  }
}
```

### Cursor (**unverified**)

Project `.cursor/mcp.json` or `~/.cursor/mcp.json` (check current Cursor docs):

```json
{
  "mcpServers": {
    "repo-analyst": {
      "command": "uv",
      "args": [
        "--directory",
        "/path/to/FORE",
        "run",
        "repo-analyst",
        "mcp",
        "--data-source",
        "live"
      ]
    }
  }
}
```

---

## 4. Installing the `upgrade-risk` Agent Skill (**unverified** in external agents)

The skill lives at [`skills/upgrade-risk/`](../skills/upgrade-risk/):
- `skills/upgrade-risk/SKILL.md` (YAML frontmatter `name` + `description`, concise workflow, verdict rules, citation rules, anti-injection rules)
- `skills/upgrade-risk/references/report-schema.md` (full 11-tool map, report fields, categories, severity rubric, coverage rule)

To install in an agent that supports the `SKILL.md` convention (**unverified** per external agent):
- Copy `skills/upgrade-risk/` into your agent's skills directory (for example `.claude/skills/upgrade-risk/` or `~/.agents/skills/upgrade-risk/`), and configure the `repo-analyst` MCP server above so the agent can call `resolve_package`, `get_upgrade_signals`, `get_evidence_bundle`, and `scan_impact`.

---

## 5. Privacy Behavior by Mode (Actual Implementation)

| Mode | Where keys live | Where user code / requirements go | What goes to an LLM |
| --- | --- | --- | --- |
| **Hosted Web App (BYOK)** | Browser tab memory by default (`sessionStorage` if chosen; `localStorage` only behind explicit opt-in toggle + warning). Sent only in HTTPS headers (`X-LLM-Api-Key`, `X-GitHub-Token`) to API RAM for one job and cleared in `finally:`. Never logged, cached, checkpointed, traced, or written to Postgres. | Pasted `requirements_text` / `source_files` are sent to the API server in the `POST /v1/reports` JSON body for post-graph deterministic Python AST scanning only. Raw code is never sent to any LLM, cache, trace, or DB. Derived match locations (`ImpactResult`) are dropped unless `store_impact` is explicitly opted in (in-memory job map only, never Postgres). | Public PyPI/GitHub evidence only, sent to the user's chosen allowlisted LLM provider. |
| **Self-Host (`repo-analyst serve` / Docker)** | Local `.env` or browser memory on `127.0.0.1`. Never baked into Docker images (`.dockerignore` excludes `.env`). | Local `--scan ./path` or pasted code is parsed deterministically on your machine. Raw user code never leaves your machine and never enters prompts, caches, traces, or DB. | Public PyPI/GitHub evidence only, sent to your configured LLM endpoint (including local OpenAI-compatible servers via `SELF_HOST=true`). |
| **Skill + MCP (`skills/upgrade-risk` + `repo-analyst mcp`)** | No LLM key is given to `repo-analyst`. Optional `GITHUB_TOKEN` stays local for GitHub REST rate limits. | `scan_impact` runs deterministic Python AST parsing locally and returns only match locations (file path, line, symbol, finding ID), never raw code. However, any code or text you paste directly into your host agent's chat goes to your host agent's configured LLM. | Only what your own host agent puts in its prompt (MCP tool outputs + your chat messages), sent exclusively to your host agent's configured LLM. No Upgrade Risk Analyst server is contacted. |

---

## 6. Troubleshooting

- **`GITHUB_TOKEN` rate limits (60 req/hr unauthenticated):** In `DATA_SOURCE=live` mode, supply a fine-grained read-only public GitHub token via `GITHUB_TOKEN` (local/MCP) or `X-GitHub-Token` (web BYOK) to raise the limit to 5,000 req/hr.
- **Built UI returns 404 on `/`:** Confirm `web/dist/index.html` exists (`cd web && npm run build`) and `SELF_HOST=true` (default when running `repo-analyst serve`).
- **Port `5433` already in use:** If `docker-compose.yml`'s `db` container is already running, stop it before starting `docker-compose.self-host.yml` (both bind `127.0.0.1:5433`).
- **MCP server won't start in `db` mode without Postgres:** Pass `--data-source live` (for live PyPI/GitHub fetches) or `--data-source snapshot --snapshot-dir <dir>` (for offline frozen snapshots).
