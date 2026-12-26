# Architecture and Evaluation Decisions

## 2026-12-22

### 1. Deprecations count as gold findings
Deprecations (for example, `httpx` 0.28 deprecating `verify` as a string and the `cert` argument) count as gold findings. The same inclusion rule applies consistently to every evaluation case.

### 2. First gold case (`httpx` 0.27.0 to 0.28.0) is dev-only
The first gold case, `httpx` `0.27.0` to `0.28.0`, was inspected while debugging and iterating on the system. It is permanently assigned to `split: dev` and must never be used in `test`.

### 3. Impact scan runs after the agent graph
The impact scan runs deterministically after the LangGraph agent finishes producing findings. As a result, user source code never enters the agent graph, prompts, LLM response cache, checkpoints, or run trace.

### 4. Remote repo scan not used for unauthenticated demos
Remote repository scanning makes one GitHub REST API request per `.py` file, and the unauthenticated GitHub API rate limit is 60 requests per hour. Therefore, remote repo scanning is not used for demos without `GITHUB_TOKEN`; revisit this in stage 10.

## 2026-12-23

### 5. Three-state deterministic symbol grounding (`grounded`, `symbol_not_found`, `cannot_check`)
Non-deterministic LLM findings (their `affected_symbols` and dotted `<package>.<X>` names in `description`) and `recommended_steps` are checked deterministically against the AST public API index extracted from the `from`/`to` snapshots (including inherited public methods of exported classes and parameter lists of functions and `__init__`):
- `grounded`: symbol (or `<owner>.<param>` where `<param>` is a parameter of `<owner>` at either version) is present in the captured AST public API.
- `cannot_check`: symbol has a private segment (e.g., `httpx._urlparse` — `"private module, outside the public API diff"`), is a class attribute or module constant (`<pkg>.Class.ATTRIBUTE` / `ALL_CAPS`, which the AST diff does not track), or its defining module is absent from the snapshot.
- `symbol_not_found`: reserved for public-looking, checkable names absent from both versions (e.g., `httpx.SSLContext`). Findings and steps are flagged, never dropped.

### 6. Conservative LLM-to-deterministic deduplication for removed parameters
An LLM finding is merged into a deterministic parameter-removal finding only when all of the following hold: (a) the LLM finding's category is `api_removed` or `signature_changed`, (b) it names exactly one bare parameter in backticks (or its sole `affected_symbols` entry is that bare parameter), (c) the deterministic finding removes that exact same parameter, and (d) the LLM finding's `affected_symbols` are empty, that bare parameter, or overlap the deterministic symbol list after mapping `Class` to `Class.__init__`. On merge, the deterministic finding is kept, missing LLM evidence URLs are appended, and `merged_from` records the merged IDs. Findings are never merged across other categories (e.g., `deprecation` or `behavior_changed`), across different parameters, or between two LLM findings via this rule.

### 7. Synthesize prompt bumped from `synthesize_v1` to `synthesize_v2` before first eval
`app/agent/prompts/synthesize_v2.txt` was added (preserving `synthesize_v1.txt`) before the first formal evaluation run to prevent two observed failure modes: (1) hallucinating non-existent replacement symbols/parameters in `recommended_steps` (now constrained to symbols/parameters in findings, cited evidence, or provided public symbols/parameters, otherwise writing `"see the cited source"`), and (2) claiming that post-release regressions `"confirm"` breaking changes (now restricted to describing regressions by their recorded status). Prompt versions are recorded in `run_trace`, eval result JSON files, and the test-split ledger `config_hash`. Because the system prompt text changed, cached LLM responses for `synthesize_v1` are invalidated and `synthesize_v2` will trigger fresh synthesis calls.

### 8. Limitation: bare parameter names in recommended steps
Bare parameter names in `recommended_steps` (for example `ssl_context`) cannot be verified fully deterministically because the same token can legitimately appear in changelog prose or stdlib usage. Mitigation is the `synthesize_v2` prompt constraint combined with manual audit of recommended steps during evaluation.

### 9. Deterministic findings never merge by evidence overlap
In a live run on `httpx` `0.27.0` -> `0.28.0`, first-pass deduplication in `classify` merged generic LLM findings for `app`, `cert`, and `proxies` into the corresponding deterministic findings and appended their shared CHANGELOG/release `evidence_ids` onto all three. Second-pass deduplication in `followup` then merged deterministic findings that shared any `evidence_id`, collapsing the `cert` and `proxies` findings into the `app` finding (leaving 11 `affected_symbols` under an `"app"` description and causing the impact scan to miss `Client(proxies=...)`).
Rule going forward:
- Deterministic findings carry structured `change_kind`, `parameter_name`, and `recorded_symbols` from signals and merge with each other **only** when their structured identity keys match; evidence overlap is never a merge key.
- Citations merged from LLM findings are stored separately in capped `supporting_evidence` / `supporting_evidence_ids` (rendered as `"Also cited"`), never mutating a deterministic finding's own `evidence`, `evidence_ids`, `affected_symbols`, or `description`.
- `deduplicate_findings` converges to a fixed point so `deduplicate_findings(deduplicate_findings(x)) == deduplicate_findings(x)`.
- A consistency guard at report finalization validates grouped deterministic findings against their structured parameter and recorded symbols, logging an error, marking the finding, and failing the report build (`stop_reason="consistency_error"`) on mismatch.

### 10. Verifier variance across live runs
On the same `httpx` `0.27.0` -> `0.28.0` snapshot case, the LLM citation verifier flagged the claim `"verify no longer accepts string paths"` in one live run but did not flag it in a subsequent live run. Verifier output varies across runs on free models; no ad hoc rule is added for this claim. Verifier stability and false-negative rate will be measured systematically in the formal evaluation.

### 11. Live-run latency and evaluation wall-time budget
In the live `httpx` `0.27.0` -> `0.28.0` run on `nvidia/nemotron-3-ultra-550b-a55b:free`, a single `followup` node took ~100.8 s (100,797 ms) and the full 8-request run took ~221.6 s (221,563 ms) against a 300 s `max_wall_seconds` budget. Evaluation runs must set `max_wall_seconds` (and `max_tokens`) deliberately and record both budgets in eval result files and the test-split ledger config hash.

### 12. Self-hosted Langfuse behind Docker Compose `obs` profile
Self-hosted Langfuse v3 requires PostgreSQL, ClickHouse, Redis, MinIO, web, and worker containers. To avoid adding heavy startup and disk overhead to routine database-only runs, the Langfuse services live under `profiles: ["obs"]` in `docker-compose.yml` (`docker compose --profile obs up -d`), while `db` on host port 5433 remains the default service.

### 13. Single canonical generation recording alongside LangGraph `CallbackHandler`
Langfuse tracing attaches `langfuse.langchain.CallbackHandler` (SDK v5, scoped via `trace_context`) to LangGraph execution for graph/node visibility, while `OpenRouterClient.chat()` records the canonical `generation` observation inside node-scoped `generation_scope(...)` blocks. This avoids duplicate LLM generation spans, ensures cache hits (`requests_made=0`) and structured-output repair retries (`requests_made=2`) are accurately traced, and attaches both `$0.00` actual cost (for `:free` models) and configurable `hypothetical_cost_usd` from `app/obs/pricing.py`.

### 14. Groundedness metric combines citation support and symbol grounding
In `evals/report_metrics.py`, `groundedness_rate` counts a reported finding as grounded only when its citation check is `supported=True` AND its deterministic AST symbol grounding is not `symbol_not_found` (`cannot_check` is not penalized). This distinguishes findings with real citations that still hallucinate public symbol names, while `step_groundedness_rate` tracks checkable `recommended_steps` separately.

## 2026-12-24

### 15. Post-release issue collection window bounded to 90 days
`GitHubClient.list_post_release_issues` collects the earliest issues created within a configurable window (default 90 days) after the target release timestamp via `/search/issues` (`is:issue created:<since>..<until>`, `sort=created`, `order=asc`), bounded by `max_issue_pages` and `max_issues`. This replaces the previous descending `/repos/{owner}/{repo}/issues` query (where `since` filters by `updated_at` rather than `created_at` and busy repositories returned only recent issues instead of early post-release regressions).

### 16. Limitation: PRs merged before the from-version upload date are excluded
`SyncService.sync` sets the merged-PR window start to the `from_version` upload timestamp (`merged_at >= since`). When `from_version` is a patch release cut from a maintenance branch (e.g., `flask` `2.3.3` uploaded `2023-08-21`), PRs already merged onto `main` before that upload date (such as `pallets/flask#5223`, merged `2023-08-16`) are excluded from the PR list. This is a known limitation and is not fixed.

### 17. Gold dataset adjustments from ingest coverage before any FORE run
Before any formal evaluation (FORE) run on those cases, gold labels in `evals/datasets/cases.jsonl` for `rich-13.7.0-13.7.1`, `click-8.1.6-8.1.7`, `idna-3.6-3.7`, `certifi-2023.5.7-2023.7.22`, `iniconfig-1.1.1-2.0.0`, and `flask-2.3.3-3.0.0` were adjusted based on deterministic ingest coverage and dataset schema rules (`eval-validate`), without inspecting any model output on those cases.

## 2026-12-26

### 18. API diff base-class resolution, re-export deduplication, and import-path classification (post-test fix)
**Note on evaluation hygiene:** This change was made **after seeing test results** (following the initial 10-case `all`-split evaluation run), with root-cause diagnosis and offline verification restricted to `dev` cases only (`flask-2.3.3-3.0.0` and `httpx-0.27.0-0.28.0`).
In `app/signals/api_diff.py`:
- Methods moved from a class to an inherited base class (including base classes in new, other, or aliased modules such as `flask.sansio.app.App` and `flask.sansio.scaffold.Scaffold`) are resolved recursively via module imports and are not reported as removed.
- If a base class cannot be resolved from the available snapshot files (for example, an external library base or an uncaptured module), missing methods are not reported as `api_removed`; they are recorded as unverified in `coverage_notes` with `complete=False`.
- A symbol and all of its public re-export paths are grouped by canonical defining identity `(defining_path, defining_symbol)` and reported once, retaining every alias in `affected_symbols`.
- A name no longer re-imported into a module while still public at its defining module (for example, `flask.app.DefaultJSONProvider`, still public at `flask.json.provider.DefaultJSONProvider`) is reported as an import-path change (`change_kind="import_path_changed"`, `category="other"`) rather than a removed class or function.

### 19. Eval citation judge evidence indexing, relevant passage extraction, and batching (post-test fix)
**Note on evaluation hygiene:** This change was made **after seeing test results** (following the initial 10-case `all`-split evaluation run), with diagnosis and offline verification restricted to `dev` cases only.
In `evals/report_metrics.py`:
- `build_evidence_map` now indexes `changed_file_contents` GitHub blob URLs (`from_url` and `to_url`), PyPI JSON URLs (`/pypi/<pkg>/<ver>/json`), and compare file patches alongside existing sources.
- Citation verification (`prepare_citation_judge_batches` / `extract_relevant_evidence`) extracts claim-relevant passages strictly from each finding's cited URLs (AST symbol definitions/signatures or factual file-level absence notes for `.py` blobs across cited versions; matching headings/bullets/sections for changelogs, release notes, PRs, issues, and diffs) instead of clipping the first N characters.
- Per-finding evidence budgets no longer shrink to 120 tokens when a report has many findings; instead, items keep a healthy per-finding budget (450–900 tokens) and are packed across multiple token-bounded judge calls under `context_token_budget`. The same rule applies identically to every evaluation mode (`baseline-a`, `baseline-b`, `agent`, `agent+signals`), and uncited sources are never passed to the judge.

### 20. Raised agent evaluation budgets (`60,000` tokens, `600 s` wall-time)
To avoid skipping the `verify` node or truncating reasoning-heavy free-model runs on large major upgrades, agent evaluation runs now use `AGENT_MAX_TOKENS=60000` and a `600 s` per-case wall-time budget (`--max-tokens 60000 --max-wall-seconds 600`). In the dev-split `agent+signals` re-run under these budgets, `verify` ran on all 6/6 dev cases (`Verify skipped: 0`).

### 21. Limitation: dynamic `__getattr__` third-party re-exports (`flask.escape`, `flask.Markup`) are not detected by the AST API diff
Confirmed against the frozen `flask-2.3.3-3.0.0` snapshot (`src/flask/__init__.py` lines 67–89 in `2.3.3` vs. `3.0.0`): Flask 2.3.3 exposed `flask.escape` and `flask.Markup` dynamically inside module-level `def __getattr__(name)` via lazy imports from third-party `markupsafe` (with `DeprecationWarning`), rather than as static top-level definitions, imports, or `__all__` entries. Because `build_public_symbol_map` and `diff_public_api` perform static AST inspection only and do not evaluate module `__getattr__` branches or external third-party packages, `flask.escape` and `flask.Markup` removals are not detected by the deterministic API diff and rely on changelog/release extraction.

### 22. Public API BYOK isolation, SSRF provider allowlist, and static precomputed gallery (Stage 10)
- **BYOK ephemerality:** User keys arrive only in `X-LLM-Api-Key` / `X-GitHub-Token` headers (query parameters are rejected with `400 secret_in_query`, and plain HTTP is rejected when `API_REQUIRE_HTTPS=true`). BYOK jobs use an in-memory `InMemoryLLMStore` with `cache_mode="off"` and `checkpointer=None`, clear secrets in `finally:`, and install a process-wide `LogRecord` redaction factory (`app/obs/redact.py`) so keys never leak via propagated child-logger records, traces, caches, or errors.
- **SSRF guard:** Hosted mode (`SELF_HOST=false`) restricts LLM calls to a fixed allowlist of OpenAI-compatible providers (`openrouter`, `openai`, `groq`, `together`, `fireworks`, `mistral`). Custom `X-LLM-Base-Url` headers are rejected with `403 not_allowed` unless `SELF_HOST=true` (which still blocks link-local/metadata IPs and embedded credentials).
- **Zero-LLM default & static gallery:** Requests without `X-LLM-Api-Key` run deterministic PyPI metadata and AST API signals only (`mode="signals-only"`). Sixteen popular upgrades are precomputed in `data/gallery/` (`scripts/build_gallery.py`) from real frozen dev snapshots and real PyPI metadata diffs so `/v1/gallery`, `/r/{slug}`, and `/badge/{slug}.svg` work with zero LLM calls and zero fabricated findings.

---

## Core Architecture Decisions (Skeleton)

> Fill each **Measured evidence** section from real evaluation runs and observations.

### D1. Narrow scope (Python package upgrade risk) vs. generic repository Q&A
- **Context:** Generic repo chatbots are hard to evaluate rigorously because there is no unambiguous ground truth for open-ended questions.
- **Options:**
  1. Build a general-purpose repository assistant.
  2. Scope v1 strictly to PyPI-to-GitHub Python package upgrade risk reports with cited findings and explicit coverage.
- **Choice:** Narrow v1 scope to Python package upgrade risk reports (`from_version -> to_version`) backed by public PyPI and GitHub sources.
- **Measured evidence:** _TBD_

### D2. Deterministic signals (metadata + AST API diff) before LLM classification
- **Context:** Many breaking changes (dropped `requires_python`, dependency constraint changes, removed public functions/classes/parameters) can be detected statically without LLM hallucination or quota cost.
- **Options:**
  1. Rely purely on LLM extraction from changelogs and diffs.
  2. Run deterministic PyPI metadata and AST public API diffs first (`app/signals/`), then pass LLM classification alongside deterministic symbol grounding.
- **Choice:** Compute deterministic metadata and AST API diffs first without LLM calls, emit structured deterministic findings, and ground LLM findings/steps against the captured public API.
- **Measured evidence:** _TBD (compare `agent` vs `agent+signals` recall, symbol recall, and precision)_

### D3. Explicit LangGraph `StateGraph` vs. prebuilt ReAct agent
- **Context:** Free-tier LLM models have strict request/token/latency limits and variable tool-calling reliability; hidden tool loops risk runaway requests and opaque failures.
- **Options:**
  1. Use a prebuilt ReAct loop (`create_react_agent`).
  2. Build an explicit `StateGraph` (`resolve -> plan -> parallel collect -> gather -> signals -> classify -> assess_regressions -> assess -> followup -> synthesize -> verify -> finalize`) with typed state, deterministic planning, and hard step/request/token/time budgets.
- **Choice:** Explicit LangGraph `StateGraph` with deterministic parallel collection (`Send`), bounded single follow-up, single batched verification, and explicit `stop_reason`.
- **Measured evidence:** _TBD (mean requests/report, unhandled tool error rate, p50/p95 latency)_

### D4. Verdict `unknown` on low coverage instead of guessing `low`
- **Context:** Calling an upgrade `low` risk when releases, changelogs, or tag mappings are missing misleads developers into merging breaking upgrades.
- **Options:**
  1. Let the LLM guess a verdict from whatever partial text is available.
  2. Enforce a deterministic coverage rule (`enforce_coverage_rule`) that forces `verdict: "unknown"` whenever tags fail to map or core sources are missing.
- **Choice:** Enforce `verdict: "unknown"` deterministically on low coverage; never emit `low` without adequate evidence.
- **Measured evidence:** _TBD (coverage honesty score across low-coverage cases)_

### D5. Retrieval strategy: hybrid (vector + Postgres FTS) + optional cross-encoder reranker
- **Context:** Exact symbol names (e.g., `HTTPAdapter.send`, `proxies`, `ParamSpec`) often match poorly on dense vector similarity alone, while semantic queries miss keyword-only search.
- **Options:**
  1. Dense vector search only (`pgvector` HNSW).
  2. Keyword full-text search only (Postgres `tsvector`).
  3. Hybrid retrieval via Reciprocal Rank Fusion (RRF), with an optional local cross-encoder reranker (`BAAI/bge-reranker-v2-m3`).
- **Choice:** Hybrid vector + Postgres FTS with RRF as the default retrieval path and an optional local reranker behind configuration.
- **Measured evidence:** _TBD (Hit@5, MRR, and p50 latency across `evals/experiments/01..04`)_

### D6. OpenRouter `:free` models with response cache and replay-mode CI gate
- **Context:** Keeping development and evaluation at \$0 token cost requires working within OpenRouter's free-tier limits (20 req/min, 50 req/day default) and rotating model availability.
- **Options:**
  1. Hardcode a paid frontier model and run live LLM calls on every CI push.
  2. Route all calls through `app/llm` with configurable `:free` model IDs, fallback models, 429 backoff, a local daily quota guard, and a Postgres response cache supporting strict `replay` mode in CI (live runs via manual `workflow_dispatch` only).
- **Choice:** Configurable `:free` models behind `app/llm`, `readwrite` cache for local eval resumption, and strict `replay` mode with a frozen smoke fixture for automated CI gating.
- **Measured evidence:** _TBD (free model comparison table and CI gate runtime)_

### D7. Guardrails: down-weight injection-flagged tool results rather than silently dropping
- **Context:** Untrusted GitHub issues, PRs, and release notes can contain prompt-injection strings, but legitimate security changelogs may also contain similar phrasing.
- **Options:**
  1. Silently drop any evidence item matching an injection regex.
  2. Wrap all upstream text in delimited `<untrusted_data>` blocks with breakout escaping, flag and log suspicious items, down-weight their packing priority / retrieval score / finding confidence, redact secrets and emails from outputs, and enforce a single frozen read-only `PermissionPolicy` (`pypi.org`, `api.github.com`).
- **Choice:** Flag, log, and down-weight suspicious evidence while enforcing untrusted-data boundaries, output redaction, and the central read-only host allowlist policy.
- **Measured evidence:** _TBD (live adversarial block rate per category and false-positive rate on benign gold cases)_

### D8. Hand-written gold dataset from official migration guides with frozen snapshots
- **Context:** Generating gold findings with an LLM creates circular evaluation, and live GitHub issues/PRs mutate over time.
- **Options:**
  1. LLM-generated synthetic gold findings evaluated against live GitHub APIs.
  2. Human-written gold findings from official changelogs/migration guides paired with frozen schema-v2 JSONL snapshots and a locked `dev` / `test` split ledger.
- **Choice:** Human-written gold cases, frozen dated snapshots with SHA-256 verification (`eval-validate`), and a test-split ledger guard (`evals/results/test_split_runs.jsonl`).
- **Measured evidence:** _TBD (human vs LLM judge agreement rate and final `test`-split scores)_

### Stage 11: Web Frontend (`web/`)
- **Browser key storage defaults:** User LLM API keys and optional GitHub tokens live strictly in React/JS memory by default (`storageMode: "memory"`). `sessionStorage` is used only when chosen; `localStorage` requires toggling an explicit "Remember on this device" opt-in with a security warning. Switching to a stricter tier or clicking Clear immediately removes keys from browser storage. Keys travel only in HTTP headers (`X-LLM-Api-Key`, `X-GitHub-Token`) and are scrubbed from client error strings.
- **Strict CSP and Markdown sanitization:** `web/index.html` contains zero inline scripts and zero third-party scripts/fonts/analytics. All API-sourced Markdown renders through `SafeMarkdown` (`react-markdown` + `rehype-sanitize`) with raw HTML stripped, `<img>` tags blocked (no remote image loads), and only `http:`/`https:` links permitted with `target="_blank" rel="noopener noreferrer"`.
- **Self-host serving vs. hosted static deployment:** When `SELF_HOST=true` and `API_WEB_DIST_DIR/index.html` exists, FastAPI serves the built Vite SPA with a strict SPA CSP (`default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; font-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'`), safe path-traversal checking (`is_relative_to`), and reserved API prefix exclusion (`/v1/`, `/r/`, `/badge/`, `/healthz`, `/docs`, `/openapi.json`). Hosted mode (`SELF_HOST=false`) keeps the API stateless and deploys `web/dist` as static files with `VITE_API_BASE_URL`.

### Stage 12: Self-Host Packaging, Skill-Mode MCP Tools, and Launch Kit
- **Packaging & console entry points:** `pyproject.toml` exposes both `repo-analyst` and `repo-analyst-mcp` and packages `["app", "evals"]` (excluding `evals/results/**`, `evals/ci_smoke/**`, `evals/reports/**`) so wheel installs into a clean virtual environment run `repo-analyst --help` without missing-module errors. `repo-analyst serve` defaults to `--self-host` (binding `127.0.0.1:8000`) while `uvicorn app.api.main:app` keeps `SELF_HOST=false` by default for hosted deployments.
- **Self-host Docker hygiene:** Multi-stage `Dockerfile` builds `web/dist` in `node:22-alpine` and runs FastAPI as non-root `appuser` in `python:3.12-slim`. `.dockerignore` excludes `.env`, `.cache`, `evals/results`, and `.git`; `docker-compose.self-host.yml` binds all published ports strictly to `127.0.0.1` and passes optional API keys only via environment substitution (verified in `tests/test_docker_compose.py`).
- **Additive skill-mode MCP tools:** Added `get_evidence_bundle` and `scan_impact` alongside the existing 9 tools (reusing `get_upgrade_signals` and leaving all 9 existing tool behaviors unchanged). Both tools are read-only, contain zero LLM calls, enforce `MCP_MAX_RESPONSE_TOKENS`, and never echo user source code; `scan_impact` rejects remote URLs in `target_path`.
- **Scripted `skill` eval mode:** `app/agent/skill_mode.py` runs `skills/upgrade-risk/SKILL.md` over the MCP tools via `ToolGateway`, keeping `skill` measurable as its own row in `evals/runner.py` (`--mode skill`) without altering built-in agent prompts, judges, or thresholds. Verified offline with a fake LLM; live skill-mode numbers remain `TBD`.
