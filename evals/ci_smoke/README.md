# CI Smoke Evaluation Fixture

Self-contained dev-only fixture (`httpx-0.27.0-0.28.0`) used by the GitHub Actions `eval-gate` job so every push and pull request runs:

1. `repo-analyst eval --suite retrieval --check` (zero LLM calls)
2. `repo-analyst eval --suite report --mode agent+signals --check` with `LLM_CACHE_MODE=replay` (zero live LLM calls; served strictly from `llm_cache.jsonl`)
3. `repo-analyst eval-adversarial evals/adversarial/examples.jsonl` (offline guardrail suite)

## Files

- `cases.jsonl`: single `dev`-split case (`httpx-0.27.0-0.28.0`) with hand-verified gold findings.
- `httpx-0.27.0-0.28.0/2026-12-24.jsonl`: frozen schema-v2 snapshot (public PyPI and GitHub data).
- `llm_cache.jsonl`: recorded OpenRouter responses (`nvidia/nemotron-3.5-super-vl:free`) for strict `replay` mode in CI.

## Local usage

```powershell
uv run python scripts/seed_ci_smoke.py
uv run repo-analyst eval --suite retrieval --dataset evals/ci_smoke/cases.jsonl --split dev --check
$env:LLM_CACHE_MODE="replay"
$env:OPENROUTER_MODEL="nvidia/nemotron-3.5-super-vl:free"
$env:LANGFUSE_ENABLED="false"
uv run repo-analyst eval --suite report --mode agent+signals --dataset evals/ci_smoke/cases.jsonl --split dev --top-k 12 --max-wall-seconds 300 --check
```
