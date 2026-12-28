# Upgrade Risk Analyst — Launch Kit

This kit collects the demo walkthrough, three-mode comparison, evaluation table (including the `skill` mode row), and a draft announcement post. Every unmeasured or post-fix benchmark cell is marked `TBD` — do not replace `TBD` with estimates.

---

## 1. Three Ways to Use (Mode Comparison)

| Dimension | Hosted Web App (BYOK) | Self-Host (`serve` / Docker) | Agent Skill + MCP (`SKILL.md`) |
| --- | --- | --- | --- |
| **Who supplies the LLM** | User enters an API key in the browser (or uses free deterministic signals-only + 16-case static gallery with zero key) | User's `.env` (OpenRouter `:free`, paid provider, or local Ollama/vLLM via `SELF_HOST=true`) or browser UI | User's own coding agent and LLM (Claude Code, Cursor, etc.) |
| **Quality** | Built-in LangGraph `StateGraph` + deterministic signals + citation/grounding verification (or deterministic signals-only without key) | Same LangGraph `StateGraph` + signals + local Postgres hybrid retrieval & reranker | Depends on the host agent's model following `skills/upgrade-risk/SKILL.md` over the same bounded read-only MCP tools (measured separately below) |
| **Cost** | \$0 on gallery / signals-only; \$0 with OpenRouter `:free` BYOK key (rate-limited) | \$0 with OpenRouter `:free` or local model; self-hosted compute | User's existing agent subscription / model billing; MCP tools themselves cost \$0 (zero LLM inside) |
| **Privacy (actual behavior)** | Browser key in tab memory by default; sent in HTTPS headers to API RAM only (never logged/cached/traced/DB). Pasted code goes to the API server for post-graph deterministic AST scan only (never to any LLM; discarded unless `store_impact` opted in). Public PyPI/GitHub data goes to user's chosen allowlisted LLM. | Everything runs on `127.0.0.1`. Keys stay in `.env` or browser memory. Local `--scan` / pasted code never leaves your machine and never enters LLM prompts. Only public PyPI/GitHub data goes to your configured LLM. | No LLM key given to `repo-analyst`. MCP tools run locally with zero LLM calls and `scan_impact` returns only match locations (no raw source). Only what your host agent includes in its prompt goes to your configured LLM. |
| **Setup effort** | Zero install — open browser | Low — `docker compose -f docker-compose.self-host.yml up --build` or `uv sync && repo-analyst serve` | Low–Medium — add `repo-analyst` MCP stdio server + copy `skills/upgrade-risk/` |

---

## 2. Benchmark Table (`evals/datasets/cases.jsonl`)

> **Summary & caveats:** Measured with `OPENROUTER_MODEL=nvidia/nemotron-3.5-super-vl:free`, `AGENT_MAX_TOKENS=60000`, `AGENT_MAX_WALL_SECONDS=600` on `dev` (`n=6`) and `test` (`n=4`). **The hidden-change hypothesis was not supported** on either split (on `dev`, `agent`/`agent+signals` tied `baseline-a` on hidden recall at `0.3000`; on `test`, `baseline-a` beat `agent`/`agent+signals` on overall recall `0.8750` vs `0.6250`, hidden recall `0.7500` vs `0.5000`, precision `0.2649` vs `0.1906`, and verdict match `3/4` vs `2/4`, while `agent`/`agent+signals` scored higher on citation accuracy and groundedness). Test cases were seen before two fixes (AST inheritance/re-exports + citation-judge passage batching), gold labels are self-authored, `skill` mode is unmeasured (`TBD`), MCP client installs are unverified, Langfuse tracing covers the CLI `check` command only (not `eval` or the web API), and the GitHub Action is verified on a live same-repo PR (updating the comment on a second push and PRs from forks remain untested live).

### Dev Split (`n=6`, `nvidia/nemotron-3.5-super-vl:free`, `AGENT_MAX_TOKENS=60000`)

| Mode | Recall | Precision | Hidden Recall | Citation Accuracy | Groundedness | Unjudged | Verdict Match | Reqs / Report | Source JSON |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `baseline-a` (changelog-only) | 0.3867 | 0.2923 | 0.3000 | 1.0000 | 1.0000 | 0* | 0.8333 (5/6) | 1.00 | `evals/results/report_baseline-a_20261226T010012Z.json` |
| `baseline-b` (single-pass RAG) | 0.3067 | 0.2177 | 0.1000 | 0.9000 | 0.9000 | 0 | 0.5000 (3/6) | 1.00 | `evals/results/report_baseline-b_20261227T030643Z.json` |
| `agent` (LangGraph without signals) | 0.5533 | 0.2317 | 0.3000 | 1.0000 | 1.0000 | 0 | 0.6667 (4/6) | 6.67 | `evals/results/report_agent_20261227T031914Z.json` |
| `agent+signals` (LangGraph + metadata/AST signals) | 0.5533 | 0.2236 | 0.3000 | 0.9821 | 0.9527 | 0* | 0.6667 (4/6) | 6.50 | `evals/results/report_agent+signals_20261226T011149Z.json` |
| `skill` (scripted `SKILL.md` + MCP tools) | TBD | TBD | TBD | TBD | TBD | TBD | TBD | TBD | TBD (fake-LLM tested only) |

*\*Scored before commit `52824bb` (`total_unjudged_citations` field); verified 0 failed/unjudged verdicts across all 6 dev cases.*

### Test Split (`n=4`, `nvidia/nemotron-3.5-super-vl:free`, `AGENT_MAX_TOKENS=60000`)

| Mode | Recall | Precision | Hidden Recall | Citation Accuracy | Groundedness | Unjudged | Verdict Match | Reqs / Report | Source JSON |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `baseline-a` (changelog-only) | 0.8750 | 0.2649 | 0.7500 | 0.7500 | 0.7500 | 0 | 0.7500 (3/4) | 1.00 | `evals/results/report_baseline-a_20261227T041543Z.json` |
| `baseline-b` (single-pass RAG) | 0.3333 | 0.3000 | 0.0000 | 0.6500 | 0.6500 | 0 | 0.2500 (1/4) | 1.00 | `evals/results/report_baseline-b_20261227T041946Z.json` |
| `agent` (LangGraph without signals) | 0.6250 | 0.1938 | 0.5000 | 1.0000 | 1.0000 | 0 | 0.5000 (2/4) | 6.50 | `evals/results/report_agent_20261227T042556Z.json` |
| `agent+signals` (LangGraph + metadata/AST signals) | 0.6250 | 0.1906 | 0.5000 | 0.9333 | 0.8833 | 0 | 0.5000 (2/4) | 6.75 | `evals/results/report_agent+signals_20261228T100035Z.json` |
| `skill` (scripted `SKILL.md` + MCP tools) | TBD | TBD | TBD | TBD | TBD | TBD | TBD | TBD | TBD (fake-LLM tested only) |

Note: `control_pass_count` was `0/1` for all four evaluated modes on both `dev` and `test`.

To run `skill`-mode evaluation once quota is available:

```bash
uv run repo-analyst eval --suite report --mode skill --dataset evals/datasets/cases.jsonl --split dev
```

---

## 3. Demo Script

Full CLI + observability walkthrough lives in [`scripts/demo.md`](../scripts/demo.md). Quick 2-minute web + self-host demo:

1. Start locally: `uv run repo-analyst serve --host 127.0.0.1 --port 8000` (after `cd web && npm run build`).
2. Open `http://127.0.0.1:8000/gallery` -> show snapshot-based findings (`flask 2.3.3 -> 3.0.0`, `httpx 0.27.0 -> 0.28.0`) with deterministic AST citations and explicit signals-only disclosures.
3. Open `/settings` -> show memory-only default key storage, `/v1/models`-backed free model picker, and `/trust` key-handling page.
4. Return to `/` -> paste a small `requirements.txt` + Python snippet calling `httpx.Client(proxies=...)`, submit a check, watch live SSE node progress, and inspect the cited report + **Affects you** vs **No usage found** impact split + Copy-as-Markdown / README badge snippet.

---

## 4. Draft Launch Write-Up (Fill `TBD` After Final Eval)

> **Upgrade Risk Analyst: Find what can break before you bump a Python dependency — with citations**
>
> Upgrading a Python dependency often means piecing together PyPI metadata, `CHANGELOG.md`, GitHub releases, merged PRs, and post-release regression issues. **Upgrade Risk Analyst** (`repo-analyst`) automates that triage with deterministic PyPI metadata + Python AST public API diffs, hybrid retrieval over GitHub artifacts, and an explicit LangGraph agent that verifies every citation and refuses to guess `low` when coverage is thin.
>
> **How it works:**
> - **Deterministic signals first (zero LLM calls):** Diffs `requires_python`, base `requires_dist`, and public AST signatures across tags (including `__init__.py` re-exports and inherited methods).
> - **Bounded read-only MCP server (11 tools):** Exposes `resolve_package`, `get_upgrade_signals`, `get_evidence_bundle`, `scan_impact`, and drill-down tools over stdio with untrusted-data tagging and prompt-injection down-weighting.
> - **Three ways to run:** Browser UI with ephemeral BYOK (or zero-key signals-only + 16-case gallery), one-command self-host (`repo-analyst serve` / Docker), or directly inside your own coding agent via `skills/upgrade-risk/SKILL.md`.
>
> **Evaluation highlights (`evals/datasets/cases.jsonl`):**
> - Recall (`baseline-a` vs `baseline-b` vs `agent+signals` vs `skill`): `TBD`
> - Citation accuracy & groundedness: `TBD`
> - Low-coverage honesty & control pass rate: `TBD`
> - Lighthouse accessibility score (`web/`): `TBD`
>
> Source & docs: https://github.com/KapalaBintang/FORE
