# Contributing to Upgrade Risk Analyst

Thank you for your interest in contributing. This guide covers local setup, coding and safety rules, test commands, and pull request expectations.

---

## Ways to contribute

- **Bug reports & edge cases:** broken PyPI/GitHub tag mappings, AST diff false positives or misses, or CLI/Action errors (include package name, `from` and `to` versions, and exact command output with any tokens removed).
- **Deterministic signals (`app/signals/`):** improved Python AST public API diffing, re-export resolution, and metadata checks.
- **CLI, Action, MCP, and Web UI (`app/`, `web/`):** usability, accessibility, and local impact scan improvements.
- **Documentation & translations (`README.md`, `docs/`):** clearer guides, examples, or additional README translations under `docs/readme/`.
- **Evaluation cases (`evals/`):** hand-verified upgrade cases with frozen snapshots and real upstream citations (never LLM-fabricated gold findings).

---

## Local setup

**Prerequisites:** Python 3.12, [`uv`](https://github.com/astral-sh/uv), Git, and optionally Docker (for Postgres + pgvector integration tests) and Node.js 22 (for `web/`).

```bash
# 1. Fork and clone the repository
git clone https://github.com/KapalaBintang/FORE.git
cd FORE

# 2. Install Python dependencies (all optional extras + dev tools)
uv sync --locked --all-extras

# 3. Install git hooks (ruff lint/format + Conventional Commit check)
uv run pre-commit install --hook-type pre-commit --hook-type commit-msg

# 4. Optional: start local Postgres + pgvector (loopback 127.0.0.1:5433)
docker compose up -d db

# 5. Optional: install frontend dependencies
cd web
npm ci
cd ..
```

If you only work on lightweight features (`quickcheck`, `scan`, `action`), you can also test a minimal wheel install with no extras:

```bash
uv build --wheel
uv venv .venv-clean --python 3.12
uv pip install --python .venv-clean dist/repo_analyst-0.13.0-py3-none-any.whl
```

---

## Checks to run before opening a PR

GitHub Actions (`.github/workflows/ci.yml`) runs three jobs: `lint-and-test`, `web`, and `eval-gate`. Run the matching checks locally:

```bash
# Python lint, format, and tests (with `docker compose up -d db` running for 0 skipped)
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
```

If you touched `web/`:

```bash
cd web
npm run typecheck
npm test
npm run build
npm run test:e2e
cd ..
```

If you touched retrieval, signals, agent, or evaluation code, verify the offline replay CI gate (zero live LLM calls):

```bash
uv run python scripts/seed_ci_smoke.py
uv run repo-analyst eval-validate evals/ci_smoke/cases.jsonl
uv run repo-analyst eval --suite retrieval --dataset evals/ci_smoke/cases.jsonl --split dev --check
LLM_CACHE_MODE=replay OPENROUTER_MODEL=nvidia/nemotron-3.5-super-vl:free OPENROUTER_API_KEY=ci-replay-dummy-key \
  uv run repo-analyst eval --suite report --mode agent+signals --dataset evals/ci_smoke/cases.jsonl --split dev --top-k 12 --max-wall-seconds 300 --check
uv run repo-analyst eval-adversarial evals/adversarial/examples.jsonl
```

---

## Engineering and safety rules

- **Mock network and LLM calls in tests:** unit and integration tests must never make live HTTP requests to PyPI, GitHub, OpenRouter, or Langfuse. Use `httpx.MockTransport` or recorded fixtures.
- **Protect secrets and user code:**
  - Never commit `.env`, API keys, or tokens. Keep `.env.example` up to date when adding settings.
  - User-supplied keys (BYOK headers) must stay in memory for the request only — never logged, traced, cached, checkpointed, or echoed in errors.
  - Local source code scanned by `scan` / `--scan` / `scan_impact` must never leave the machine or enter prompts, caches, traces, logs, or databases.
- **Keep reports honest:**
  - Low-coverage or `signals-only` reports must never emit a `low` verdict.
  - Partial coverage (rate limit or request cap) must warn at the top and never present `0` matches as a clean result.
  - Never fabricate benchmark numbers, gold findings, or screenshots; mark unmeasured results `TBD`.
- **LLM & agent boundaries:**
  - All LLM calls go through `app/llm/` (never import LLM SDKs directly elsewhere).
  - Keep the agent an explicit LangGraph `StateGraph` with typed state and enforced budgets.
  - Prefer deterministic Python extraction (`ast`, version/metadata diffs) over LLM calls wherever it gives the same result.
- **Code style:** Python 3.12 type hints, small focused functions, specific exceptions handled at boundaries, tests added alongside the change (failing test first for bug fixes).

---

## Commit messages

This repository enforces [Conventional Commits](https://www.conventionalcommits.org/) via `.pre-commit-config.yaml`:

```text
<type>(<scope>): <imperative lowercase subject, max 72 chars, no trailing period>
```

- **Allowed types:** `feat`, `fix`, `refactor`, `perf`, `test`, `docs`, `build`, `ci`, `chore`
- **Common scopes:** `ingest`, `retrieval`, `mcp`, `agent`, `llm`, `memory`, `guardrails`, `eval`, `obs`, `cli`, `db`, `deps`, `repo`, `ui`

Examples:
- `fix(signals): resolve inherited methods across base modules`
- `feat(cli): add json output option to scan`
- `docs(repo): clarify quickcheck rate-limit behavior`

---

## Pull request checklist

- [ ] Branch is up to date and focused on one logical change.
- [ ] Failing test added first for bug fixes; tests pass with `ruff check .` and `ruff format --check .`.
- [ ] No secrets, `.env`, or untracked cache/result artifacts staged.
- [ ] Documentation updated if CLI flags, config options, API headers, or MCP tools changed.

---

## Security issues

Please do not open public GitHub issues for security vulnerabilities (such as untrusted-checkout execution, SSRF, or secret leakage). Report them privately via GitHub Security Advisories on the repository so they can be patched before disclosure.
