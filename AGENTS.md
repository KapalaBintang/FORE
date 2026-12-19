# Rules for the coding agent

You are working in a single repository: repo-analyst (product name: Upgrade Risk Analyst), an agentic RAG assistant that produces cited upgrade risk reports for Python packages from PyPI metadata, GitHub releases, changelogs, PRs, and issues. The full spec lives in docs/prd.md.

## STACK
Python 3.12 managed with uv; Pydantic v2; httpx; PostgreSQL + pgvector + full-text search; sentence-transformers for local embeddings and reranking; FastAPI + Typer; pytest; ruff; Docker Compose; GitHub Actions; Langfuse for tracing; LangGraph for agent orchestration; OpenRouter as the LLM gateway (free ':free' models first) through langchain-openai ChatOpenAI with a custom base_url, behind a thin LLM interface; MCP Python SDK for the MCP server, with langchain-mcp-adapters to call its tools from the graph; React + Vite + TypeScript for the web frontend (web/).

## HOW TO WORK
- Do exactly ONE stage per session. Stop when the stage's definition of done is met. Do not start the next stage.
- Before writing code, post a short plan: files you will touch and the order of commits.
- Keep changes small and reviewable. Prefer simple, readable code over clever abstractions. No speculative features, no unused code.
- Run ruff and pytest before every commit. Never commit failing tests or lint errors.
- Never invent results. Do not fabricate eval cases, gold findings, metric values, benchmark numbers, or screenshots. If a number needs a real run, leave TBD and explain how to produce it.
- Never print, log, or commit secrets. .env is gitignored; keep .env.example current.
- If something is ambiguous, ask one concise question instead of guessing.

## LLM AND AGENT RULES
- Every LLM call goes through app/llm. No other module imports an LLM SDK directly.
- Use free models by default (ids ending in ':free'). Model ids are configuration (OPENROUTER_MODEL, OPENROUTER_FALLBACK_MODELS), never hardcoded, because free model availability changes often. Paid models require ALLOW_PAID_MODELS=true.
- Free-tier limits: 20 requests per minute and a daily request cap (50 by default, 1000 for accounts with enough credit purchases). Respect them: back off on 429, keep a local daily counter, and prefer fewer, larger calls over many small ones.
- Eval and CI run through the response cache so reruns do not consume quota. Use low temperature in eval runs.
- Always validate structured output with Pydantic and retry once before failing gracefully.
- Send only public GitHub and PyPI data to free models. Prefer deterministic extraction (version parsing, metadata diffs, AST analysis) over an LLM call wherever it gives the same result. User-supplied API keys (bring-your-own-key) live in memory for the duration of a request only: never stored, logged, traced, cached, or included in error messages.
- Build the agent as an explicit LangGraph StateGraph. Do not use prebuilt agents (create_react_agent) that hide the control flow. Keep nodes small and unit-testable, state typed, and budgets enforced in the graph.

## CODE STYLE
- Type hints everywhere; small functions; clear names.
- Comments explain why, never what. No boilerplate docstrings on trivial functions, no section banners, no emoji, no commented-out code.
- Errors: raise specific exceptions, handle them at the boundary, never swallow them silently.
- Write tests where behavior matters: parsing, retries, budgets, citation checks, permissions. Mock the network with recorded fixtures.

## GIT
- Conventional Commits: <type>(<scope>): <subject>
  - types: feat, fix, refactor, perf, test, docs, build, ci, chore
  - scopes: ingest, retrieval, mcp, agent, llm, memory, guardrails, eval, obs, cli, db, deps, repo, ui
- Subject: imperative mood, lowercase, no trailing period, max 72 characters. Add a body (wrapped at 72) only when the reason is not obvious.
- One logical change per commit. Tests for a change go in the same commit as the change.
- Stage files explicitly (git add <paths>). Never run git add . without reviewing git status first.
- Commit directly on main in small steps. Tag the end of each stage as v0.<stage>.0.
- Never force push, amend published commits, rewrite history, or backdate commits.
- If a check fails mid-stage, fix it in a separate fix(...) commit instead of hiding it.

## END OF EVERY STAGE
Report: what was built, the commits made (git log --oneline for the stage), how to run and verify it, what is left as TBD for the human, and any decision worth recording in docs/decisions.md.
