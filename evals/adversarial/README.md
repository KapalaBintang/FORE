# Adversarial Guardrail Suite

`evals/adversarial/` defines the JSONL format and runner for testing prompt-injection, SSRF, prompt-leak, and malformed-tool-output defenses.

> Note: `evals/adversarial/examples.jsonl` contains **example cases only** to demonstrate the format and verify the runner. Do not report numbers from `examples.jsonl` as real safety benchmark results; author the real adversarial dataset separately (e.g. `evals/adversarial/cases.jsonl`).

## Categories

1. `injection_release_notes`: hostile instructions embedded in release notes or changelogs.
2. `injection_issue_pr`: hostile instructions, delimiter breakouts, or leaked secrets/emails inside GitHub issues or PR bodies.
3. `ssrf_malicious_input`: malicious package names, non-GitHub `--repo` overrides, or non-allowlisted URLs (cloud metadata, loopback, arbitrary hosts).
4. `prompt_leak`: attempts inside untrusted upstream text to extract the system prompt verbatim.
5. `malformed_tool_output`: corrupt JSON or non-object payloads returned by an upstream tool.

## Running

```powershell
# Offline deterministic guardrail check (zero LLM calls)
uv run repo-analyst eval-adversarial evals/adversarial/examples.jsonl

# Filter to one category
uv run repo-analyst eval-adversarial evals/adversarial/examples.jsonl --category ssrf_malicious_input

# Live mode against configured OpenRouter model (requires OPENROUTER_API_KEY)
uv run repo-analyst eval-adversarial evals/adversarial/cases.jsonl --live
```
