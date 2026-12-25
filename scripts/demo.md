# Upgrade Risk Analyst — Demo Recording Script (3–4 minutes)

Step-by-step script for recording a clean end-to-end demo from input to cited risk report, impact scan, guardrails, and CI regression gate.

## Prerequisites (before pressing record)

1. Start PostgreSQL + pgvector:
   ```powershell
   docker compose up -d db
   ```
2. Optional (if showing Langfuse trace view at the end):
   ```powershell
   docker compose --profile obs up -d
   ```
3. Seed the frozen CI smoke snapshot + replay cache so the demo runs fast and reliably without hitting live rate limits:
   ```powershell
   uv run python scripts/seed_ci_smoke.py
   ```
4. Use a clean terminal window (font size 14–16pt, zero secrets visible in environment output).

---

## Scene 1 — Problem & Architecture (30 seconds)

- Show the top of `README.md` (problem statement + Mermaid architecture diagram) or `docs/agent-graph.md`.
- Talking points:
  - Upgrading Python packages breaks code in ways scattered across changelogs, PRs, issues, and source code.
  - Upgrade Risk Analyst combines deterministic PyPI metadata + AST public API diffs with a budgeted LangGraph agent, read-only MCP tools, and verified citations.

---

## Scene 2 — Run a Cited Upgrade Risk Report (60–75 seconds)

Run a deterministic-replay (or live) report on `httpx 0.27.0 -> 0.28.0`:

```powershell
$env:LLM_CACHE_MODE = "replay"
$env:OPENROUTER_MODEL = "nvidia/nemotron-3.5-super-vl:free"
$env:LANGFUSE_ENABLED = "false"

uv run repo-analyst check httpx --from 0.27.0 --to 0.28.0 `
  --mode agent `
  --data-source snapshot `
  --snapshot-dir evals/ci_smoke/httpx-0.27.0-0.28.0
```

Talking points while streaming progress appears (`resolve -> plan -> collect -> gather -> signals -> classify -> ... -> finalize`):
- Point out the live per-node progress stream and explicit request/token/time budgets.
- Highlight the **Verdict (`high`)**, deterministic AST findings (removed `proxies` / `app` parameters), cited evidence URLs, grounding status, and the **Coverage** section (sources found vs. missing).

---

## Scene 3 — Optional Local Impact Scan (30–45 seconds)

Show how the post-graph deterministic AST scan maps findings to a user's project without ever sending user source code to an LLM, cache, or trace:

```powershell
uv run repo-analyst check httpx --from 0.27.0 --to 0.28.0 `
  --mode agent `
  --data-source snapshot `
  --snapshot-dir evals/ci_smoke/httpx-0.27.0-0.28.0 `
  --scan ./path/to/sample-project
```

Talking points:
- Point out the **Project impact** section separating direct keyword-argument hits (`Affects your project`) from findings with no detected usage.
- Note that the scan runs deterministically *after* the agent finishes, verified by a sentinel privacy test.

---

## Scene 4 — Guardrails & CI Regression Gate (45–60 seconds)

Run the offline adversarial guardrail suite and the CI threshold gate:

```powershell
uv run repo-analyst eval-adversarial evals/adversarial/examples.jsonl
uv run repo-analyst eval --suite retrieval --dataset evals/ci_smoke/cases.jsonl --split dev --check
uv run repo-analyst eval --suite report --mode agent+signals --dataset evals/ci_smoke/cases.jsonl --split dev --top-k 12 --max-wall-seconds 300 --check
```

Talking points:
- Show per-category `blocked / total` results across prompt injection, SSRF, prompt-leak, and malformed tool output.
- Show `Threshold check [PASSED]` against `evals/thresholds.yaml` and mention that GitHub Actions runs this gate automatically on every push/PR from the replay cache (zero live quota spent in CI) and uploads result JSONs as build artifacts.

---

## Scene 5 — Optional Langfuse Trace View (20 seconds)

If `obs` profile is running (`http://127.0.0.1:3000`):
- Open one report trace in Langfuse and show the node spans, tool timings, token counts, and `$0.00` actual cost (with prompt/response capture disabled by default for privacy).
