# Memory Policy

Upgrade Risk Analyst separates **long-term memory** from **per-session memory** and enforces the write policy in code (`app/memory/policy.py`).

## Core Rule: Unverified Context Only

Memory entries are **never evidence**. Every memory read is wrapped with `unverified_context=True` and `citable_as_evidence=False`. Findings, verdicts, and citations must always come from primary public sources (PyPI metadata, GitHub releases, changelogs, compares, PRs, issues) or deterministic AST signals—never from memory tables.

## What Is Remembered

### 1. Long-Term Memory (`package_repo_cache`)

- **Allowed payload:** Only verified PyPI package name -> GitHub `owner/name` repository mappings (`PackageRepoCacheEntry`), derived from verified PyPI metadata (`project_urls` or `home_page`).
- **Verification & Expiry:** Every entry stores `last_verified_at` and `expires_at` (default TTL: 30 days).
- **Wiring & Re-verification:** `resolve_github_repo_cached` is wired into the **live** package resolution path (`EvidenceDataSource` in `live` mode or `allow_live_fallback`, and `SyncService` when given a `MemoryStore`). Frozen `snapshot` / eval runs never read or write the cache. It returns a cached mapping only while `now < expires_at`; once expired (or missing), the resolver re-verifies from PyPI metadata and refreshes `last_verified_at` and `expires_at`. Ad-hoc `--repo` overrides bypass and never overwrite the long-term cache.

### 2. Per-Session Memory (`session_project_profiles`)

- **Status:** **Not wired yet** into the live CLI or agent workflow. The database table (migration `0007`), Pydantic schema, write policy (`validate_session_write`), `InMemoryMemoryStore` / `PostgresMemoryStore` implementations, and unit/Postgres tests are in place for a future interactive/session workflow, with no fake or speculative wiring in `check` or the agent graph.
- **Allowed payload:** Only `SessionProjectProfile` containing `session_id`, optional `python_version` (short version/specifier string), and `pinned_packages` (canonical package name -> short version/specifier string, capped at 500 entries).
- **Lifecycle:** Strictly per-session. Profiles are cleared at session end via `clear_session_profile(session_id)` / `session_scope(session_id)`.

## What Is Never Stored

The write policy (`validate_long_term_write`, `validate_session_write`) rejects writes containing any of the following, raising `MemoryWriteError`:

- **User source code** (multiline text, `def`/`class`/`import`/`return` statements, code snippets, AST dumps, or local file paths).
- **Secrets or credentials** (API keys, GitHub tokens, Bearer headers, PEM blocks, user-supplied BYOK keys).
- **Upgrade findings, verdicts, or LLM outputs** (must never leak across runs as "remembered facts").
- **Unverified ad-hoc overrides** in long-term memory.

## Storage Schema

Defined in `db/migrations/0007_memory_tables.sql` and accessed synchronously through `PostgresMemoryStore` (or `InMemoryMemoryStore` in tests):

- `package_repo_cache(package, repo_owner, repo_name, repo_url, source, last_verified_at, expires_at)`
- `session_project_profiles(session_id, python_version, pinned_packages, created_at, updated_at)`
