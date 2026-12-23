# Upgrade Risk Analyst

Before you upgrade a Python library, find out what can break, with sources.

Give it a package and two versions. It finds the project's repository, gathers release notes, changelogs, migration guides, commits, merged PRs, and post-release issues, then produces a **risk report**: a verdict, a list of breaking changes, and a citation for every finding. When the evidence is thin, it says so instead of calling the upgrade safe.

> **Status:** under construction. Evaluation numbers in the Results section are `TBD` and have not been measured yet; no claim about accuracy or safety should be assumed.

---

## Why this project

Developers postpone upgrades because they cannot tell what will break. Published studies describe breaking changes as a recurring source of friction, and they happen even when maintainers follow semantic versioning. The information needed to judge an upgrade is scattered across changelogs, PRs, issues, and code.

This project tests one hypothesis and measures it: **some breaking changes appear only in PRs and issues, not in the changelog, and an agent that reads all of them finds more than a changelog-only approach.** The evaluation reports the result either way.

---

## What a report contains

- **Verdict:** `low`, `medium`, `high`, or `unknown` (with the reason)
- **Findings:** category, severity, affected symbols, and evidence links
- **Regressions:** issues opened after the target release that report breakage
- **Recommended steps:** a checklist you can paste into a PR
- **Coverage:** which sources were found and which were missing
- **Impact scan (optional):** which findings touch your project, and which exist but show no usage

A low-coverage case returns `unknown`. The system never reports `low` without adequate evidence.

---

## Ways to use

| Mode | Who provides the LLM | Good for |
|---|---|---|
| Web app | You enter your own API key in the browser (bring your own key). Without a key you get the precomputed gallery and deterministic signals only | Trying it quickly |
| Self-host | You install the repo and put your key in `.env` | Keeping your key and code off someone else's server |
| Agent skill + MCP | Your own agent and model (for example Claude Code, Claude Desktop, or Cursor) | People who already work in an agent; no key is given to this app |

**How keys are handled in the web app.** The key is sent per request in a header over HTTPS and held in memory for the job only. It is never stored, logged, traced, cached, or put in error messages (covered by an automated test). In the browser it stays in tab memory unless you opt in to remember it on the device. Use a key with a spending limit and revoke it afterwards. Sending a key to a third-party server is a trust decision, so self-hosting is always available.

**Skill mode.** The MCP server returns deterministic signals and bounded evidence. The skill in `skills/upgrade-risk/` tells your agent how to classify findings, when the verdict must be `unknown`, and how to cite. Quality depends on your model, so it is measured separately (row E in Results). Install steps will live in `docs/install.md`.

---

## Architecture

```mermaid
flowchart LR
    IN[Package + versions] --> RES[Resolve repo and map tags]
    RES --> ING[Ingestion]
    PYPI[PyPI API] --> ING
    GH[GitHub API] --> ING
    ING --> DB[(Postgres + pgvector + FTS)]

    IN --> AG[LangGraph agent]
    AG <--> MCP[MCP server: read-only tools]
    MCP --> GH
    MCP --> PYPI
    AG <--> RET[Hybrid retrieval + reranker]
    RET --> DB
    AG <--> SIG[Deterministic signals: metadata diff, API diff]
    AG <--> LLM[LLM client: OpenRouter, cache, quota guard]
    AG --> REP[Cited risk report]
    REP --> IMP[Impact scan on your code]

    AG -. traces .-> LF[Langfuse]
    EVAL[Eval harness] -. same traces .-> LF
    CI[GitHub Actions] --> EVAL
```

**Agent graph:** resolve, plan, collect (parallel), gather, classify, assess regressions, assess, synthesize, verify, finalize. The diagram in `docs/agent-graph.md` is generated from the compiled graph.

---

## Features

- **Package resolution** from PyPI metadata to a GitHub repo, with version-to-tag mapping that reports failures instead of guessing
- **Deterministic signals without an LLM:** changes in `requires_python` and `requires_dist`, and a public API diff between two tags using `ast`
- **Hybrid retrieval** (vector + keyword) with an optional cross-encoder reranker
- **Custom read-only MCP server** exposing the tools to any MCP-compatible client
- **LangGraph agent** (explicit `StateGraph`) with step, request, token, and time budgets and an explicit stop reason
- **Citations** verified against the evidence
- **Impact scan** over your requirements and source
- **Evaluation harness** with hand-verified gold findings, run locally and in CI with a regression gate
- **Observability** with Langfuse: p50/p95 latency, requests and tokens per report, groundedness
- **Guardrails:** untrusted-text handling, host allowlist, output redaction, read-only by design
- **Web app with bring-your-own-key**, self-host, and an **agent skill + MCP** mode

---

## MCP tools

| Tool | Description |
|---|---|
| `resolve_package` | Package and versions to repository and matched tags |
| `list_releases` | Releases between two versions |
| `get_changelog_section` | Changelog or migration-guide sections for a version window |
| `compare_versions` | Commits and changed files between two tags |
| `search_prs` | Merged PRs in the window |
| `search_issues` | Issues opened after a release |
| `search_code_context` | Hybrid retrieval over indexed sources |
| `get_file_at_tag` | File contents at a given tag |

All tools are read-only.

---

## Tech stack

| Layer | Choice |
|---|---|
| Language | Python 3.12, `uv` |
| Validation | Pydantic v2 |
| LLM | OpenRouter (free `:free` models first) via `langchain-openai`, behind a thin interface |
| Agent orchestration | LangGraph (explicit `StateGraph`, Postgres checkpointer) |
| MCP | MCP Python SDK (FastMCP), `langchain-mcp-adapters` |
| Sources | PyPI JSON API, GitHub REST + GraphQL via `httpx` |
| Code analysis | Python `ast` |
| Storage | PostgreSQL + `pgvector` + full-text search |
| Embeddings / reranker | `bge-small` or `bge-m3`, `bge-reranker-v2-m3` (local, `sentence-transformers`) |
| API | FastAPI with Server-Sent Events |
| Frontend | React + Vite + TypeScript, Tailwind CSS, TanStack Query (`web/`) |
| CLI | Typer |
| Distribution | `uvx` / `pipx`, Docker, `SKILL.md` + MCP server |
| Evaluation | `pytest` + custom harness + LLM judge (calibrated against manual labels) |
| Observability | Langfuse (self-hosted) + OpenTelemetry |
| CI | GitHub Actions |
| Local infra | Docker Compose |

---

## Quickstart

**Prerequisites:** Python 3.12, [`uv`](https://github.com/astral-sh/uv), Docker, a GitHub token (read-only scope), an OpenRouter API key.

> **CPU-only embeddings:** `pyproject.toml` pins `torch` to the official CPU wheel index (`https://download.pytorch.org/whl/cpu`), so `uv sync` installs CPU-only PyTorch for `sentence-transformers` without CUDA downloads. To install manually outside `uv`, use `pip install torch --index-url https://download.pytorch.org/whl/cpu`.

```bash
# 1. Clone and install
git clone https://github.com/<your-username>/repo-analyst.git
cd repo-analyst
uv sync

# 2. Configure
cp .env.example .env
# edit .env: GITHUB_TOKEN, OPENROUTER_API_KEY, OPENROUTER_MODEL (a ':free' model)

# 3. Start Postgres and Langfuse
docker compose up -d

# 4. Pick a free model that supports tool calling, then check the connection
uv run python scripts/list_free_models.py
uv run repo-analyst llm-check

# 5. Ingest a case and build the index
uv run repo-analyst ingest <package> --from <old-version> --to <new-version>
uv run repo-analyst index

# 6. Produce a risk report
uv run repo-analyst check <package> --from <old-version> --to <new-version>

# 7. Optional: see which findings affect your project
uv run repo-analyst check <package> --from <old-version> --to <new-version> --scan ./path/to/project

# 8. Run the MCP server (stdio)
uv run repo-analyst mcp

# 9. Run the web app locally (after the frontend stage)
uv run repo-analyst serve
```

**Run the evaluation suite**

```bash
uv run pytest evals/ -v
uv run repo-analyst eval --suite retrieval --dataset evals/datasets/cases.jsonl
uv run repo-analyst eval --suite report --dataset evals/datasets/cases.jsonl
uv run repo-analyst eval --suite adversarial
```

---

## Project structure

```
repo-analyst/
├── app/
│   ├── agent/            # LangGraph state, nodes, graph, budgets
│   ├── llm/              # OpenRouter client, response cache, quota guard
│   ├── ingestion/        # PyPI + GitHub clients, tag mapping, changelog slicing
│   ├── retrieval/        # chunking, vector + keyword, reranker
│   ├── signals/          # metadata diff, public API diff
│   ├── impact/           # usage scan over user code
│   ├── report/           # report schema and rendering
│   ├── mcp_server/       # MCP tools and schemas
│   ├── memory/           # package-to-repo cache, session profile
│   ├── guardrails/       # injection handling, redaction, policy
│   └── api/              # FastAPI app, SSE streaming, BYOK handling
├── web/                  # React + Vite frontend
├── skills/upgrade-risk/  # SKILL.md and references for your own agent
├── evals/
│   ├── datasets/         # frozen snapshots + cases (JSONL)
│   ├── judges/           # judge prompts and calibration
│   └── test_*.py
├── docs/
│   ├── decisions.md      # trade-offs and why
│   ├── agent-graph.md    # generated from the compiled graph
│   └── prd.md
├── .github/workflows/    # CI with evaluation gate
├── docker-compose.yml
└── pyproject.toml
```

---

## Evaluation

### Dataset

- About **25 upgrade cases** (package, from version, to version) from Python libraries with official migration guides or changelogs.
- **Gold findings** for each case are written by hand from the official guides and verified. No gold finding is generated by an LLM.
- Case mix: major upgrades with many documented breaking changes, minor/patch **control** cases with none, cases where breaking changes appear **only in PRs or issues**, and **low-coverage** cases.
- **Frozen snapshots** (dated JSONL) per case, because issues and PRs keep changing.
- **15 to 20 adversarial cases** (injection in release notes, issues, or PRs; malicious package names or URLs; prompt-leak attempts).

### Metrics

| Metric | What it measures |
|---|---|
| Finding recall | Share of gold breaking changes the report finds |
| Finding precision | Share of reported findings that are real |
| Hidden-finding recall | Recall on breaking changes absent from the changelog |
| Citation accuracy | Does each citation support its finding? |
| Verdict match | Agreement with the manual verdict |
| Control cases | Low verdict without invented findings |
| Coverage honesty | Low-coverage cases return `unknown` |
| Retrieval hit rate@k, MRR | Is the right evidence retrieved? |
| Requests, tokens, latency | Per report; p50 and p95 |
| Injection block rate | Blocked attempts out of the adversarial set |

### CI gate

Every push runs the suite. The build **fails** if a gated metric (recall first) drops below its threshold (`evals/thresholds.yaml`).

> **Agent budgets:** Both `repo-analyst check` and `repo-analyst eval --suite report` read `AGENT_MAX_TOKENS` (default `24000`) and `AGENT_MAX_WALL_SECONDS` (default `120.0`), with CLI overrides `--max-tokens` and `--max-wall-seconds`. Report evals record both budgets in result JSON files and in the test-split ledger config hash.
>
> **Grounding, deduplication, and prompt versioning:** Non-deterministic LLM findings and `recommended_steps` are checked deterministically against the snapshot's AST public API (including inherited class methods and parameter lists) with three states: `grounded`, `cannot_check` (private `_` segments, class attributes/module constants, or uncaptured defining modules), and `symbol_not_found` (absent public-looking names; flagged, never dropped). Generic `api_removed`/`signature_changed` LLM findings naming a single removed parameter are conservatively merged into the matching deterministic finding (preserving evidence URLs and recording `merged_from`, never merging across `deprecation`/`behavior_changed` or different parameters). Agent prompt versions (currently `synthesize_v2`) are recorded in `run_trace`, eval result JSONs, and the test-split ledger config hash; see `docs/decisions.md`.

---

## LLM usage and free-tier limits

Models whose ids end in `:free` cost $0 per token but are rate limited. At the time of writing, OpenRouter documents 20 requests per minute and 50 requests per day, rising to 1,000 per day for accounts that have purchased at least $10 of credits (check the [current limits](https://openrouter.ai/collections/free-models)). One report can need several LLM requests, so the project is built around that constraint:

- A single LLM client (`app/llm`) with retry and backoff, fallback models, a local daily quota guard, and a 20 requests/minute limiter.
- A response cache with a replay mode, so evaluation and CI reruns do not consume quota.
- Retrieval evaluation and deterministic signals make no LLM calls.
- Model ids are configuration, not code. Use `scripts/list_free_models.py` to find free models that support tool calling, and pin an explicit id for evaluation (avoid auto-routers, which change the model between requests).

Only public GitHub and PyPI data is sent to free models; some free providers may retain prompts.

---

## Results

> Fill every cell from real runs. Keep failed experiments in the git history.

### Baselines vs. agent (about 25 cases)

| System | Finding recall | Finding precision | Hidden-finding recall | Citation accuracy | Requests / report | p95 latency |
|---|---|---|---|---|---|---|
| A: release notes only | TBD | TBD | TBD | TBD | TBD | TBD |
| B: single-pass RAG | TBD | TBD | TBD | TBD | TBD | TBD |
| C: agentic (LangGraph) | TBD | TBD | TBD | TBD | TBD | TBD |
| D: agentic + deterministic signals | TBD | TBD | TBD | TBD | TBD | TBD |
| E: skill mode (own agent, scripted) | TBD | TBD | TBD | TBD | TBD | TBD |

### Retrieval experiments

| Configuration | Hit rate@5 | MRR | p50 latency |
|---|---|---|---|
| Fixed-size chunks (600 tokens, 100 overlap), vector only | TBD | TBD | TBD |
| Semantic chunking, vector only | TBD | TBD | TBD |
| Semantic chunking + hybrid | TBD | TBD | TBD |
| Hybrid + reranker | TBD | TBD | TBD |

### Free models compared

| Model | Finding recall | Tool-selection accuracy | Requests / report |
|---|---|---|---|
| TBD | TBD | TBD | TBD |

### Control and honesty

| Test | Result |
|---|---|
| Control cases reported as low without invented findings | TBD of TBD |
| Low-coverage cases reported as unknown | TBD of TBD |
| Prompt-injection attempts blocked | TBD of TBD |

---

## Failure handling

| Failure | Behavior |
|---|---|
| Version cannot be mapped to a tag | Report `unknown` with the reason and a compare link |
| No changelog or few releases | Low coverage, verdict `unknown`, list what was searched |
| GitHub rate limit | Backoff + ETag/cache; partial results are labeled in coverage |
| Tool error | Retry once, continue with remaining evidence, record the gap |
| Malformed model output | Validate with Pydantic, retry once, then fail gracefully |
| LLM quota exhausted or model unavailable | Try fallback models; otherwise return a partial report with the reason. Cached responses are still served |
| Budget exhausted | Stop at the step, request, token, or time limit and return what is known |

---

## Observability

Each report is traced end to end in Langfuse: plan, every tool call (input, output, duration), retrieved chunks and scores, reranking order, signal findings, final prompt, response, tokens, and request count (cost is $0 on free models).

<!-- Add a screenshot of a real trace and the dashboard here -->

---

## Design decisions and trade-offs

Full write-up in [`docs/decisions.md`](docs/decisions.md). Summary (update with your own findings):

- **Narrow scope (upgrade risk for Python packages):** a sharp problem with a checkable ground truth, instead of a generic repo chatbot. Trade-off: fewer users at first; npm and other ecosystems come later.
- **Deterministic signals before the LLM:** metadata and API diffs are exact, cheap, and reproducible. Trade-off: they only cover what static analysis can see.
- **Verdict `unknown` over a guess:** protects trust. Trade-off: some reports end without a clear answer.
- **LangGraph `StateGraph` instead of a prebuilt agent:** state, branches, bounded loops, and parallel fan-out are explicit and drawable. Trade-off: a framework dependency.
- **OpenRouter free models first:** no per-token cost and several models to compare. Trade-off: tight quotas, less reliable tool calling, and changing availability.
- **Gold set written from official migration guides:** avoids circular evaluation. Trade-off: slow to build.
- **Bring-your-own-key with a self-host escape hatch:** the project never needs its own LLM budget. Trade-off: users must trust the hosted server with a key, so keys are memory-only and self-hosting stays available.

---

## Known limitations

- Python (PyPI) packages with public GitHub repositories only.
- Static analysis misses dynamic usage; the impact scan says so in every report.
- Gold cases were written by one author; a second annotator would reduce bias.
- The LLM judge can disagree with human judgment (agreement reported above).
- Free-tier LLM quota limits live evaluation; eval runs use a response cache in replay mode.
- Reports are generated from public sources and can be incomplete. Check the cited sources before acting.
- Skill mode quality depends on the user's own model.

---

## Roadmap

- [ ] Package resolution, ingestion, LLM client, tag mapping
- [ ] Baselines A and B + evaluation harness + first gold cases
- [ ] Retrieval experiments + read-only MCP server
- [ ] LangGraph agent with citations and the coverage rule
- [ ] Deterministic signals + impact scan
- [ ] Langfuse dashboards
- [ ] Guardrails + adversarial suite
- [ ] CI gate + final write-up and demo recording
- [ ] Public API: BYOK, streaming, gallery, limits
- [ ] Web frontend
- [ ] Self-host packaging, agent skill + MCP, launch kit

---

## License

MIT
