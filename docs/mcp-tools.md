# Upgrade Risk Analyst MCP Server Tools

The `repo-analyst` MCP server exposes **11 read-only tools** over `stdio` transport for inspecting Python package upgrade evidence from PyPI, GitHub, and the local retrieval index. No LLM runs inside any MCP tool, and no mutation operations exist.

## Running the Server

```bash
# Default: read from ingested Postgres cases (DATA_SOURCE=db)
uv run repo-analyst mcp

# Reproducible offline evaluation over frozen JSONL snapshots
uv run repo-analyst mcp --data-source snapshot --snapshot-dir path/to/snapshots

# Live read-only mode (fetches strictly from https://pypi.org and https://api.github.com)
uv run repo-analyst mcp --data-source live
```

### Configuration Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `DATA_SOURCE` | `db` | Evidence backend: `db`, `snapshot`, or `live` |
| `MCP_ALLOW_LIVE_FALLBACK` | `false` | When `DATA_SOURCE=db`, allow falling back to `live` if a case is not ingested |
| `MCP_SNAPSHOT_DIR` | *(empty)* | Directory of frozen `.jsonl` snapshots for `DATA_SOURCE=snapshot` |
| `MCP_RETRIEVAL_MODE` | `hybrid` | Retriever used by `search_code_context`: `hybrid`, `vector`, or `keyword` |
| `MCP_INDEX_NAME` | `default` | Named retrieval index queried by `search_code_context` |
| `MCP_EMBEDDING_MODEL` | `BAAI/bge-small-en-v1.5` | Embedding model used for vector / hybrid retrieval |
| `MCP_RERANKER_ENABLED` | `false` | Optional CPU cross-encoder reranking inside `search_code_context` |
| `MCP_RERANKER_MODEL` | `BAAI/bge-reranker-v2-m3` | Cross-encoder reranker model when enabled |
| `MCP_RERANKER_TOP_N` | `20` | Candidate count passed to the reranker |
| `MCP_MAX_RESPONSE_TOKENS` | `2500` | Hard cap on tool response size in conservative estimated tokens |

## Shared Guarantees

- **Evidence IDs & Provenance:** Every returned evidence item includes a deterministic `evidence_id` (`ev_` + first 16 hex chars of SHA-256 over `source_type|normalized_url|version_window`), normalized `url`, `source_type`, short `snippet`, and `untrusted: true` for all text originating from GitHub or PyPI.
- **Bounded Output & Pagination:** Every tool accepts `limit` and `cursor`, enforces `MCP_MAX_RESPONSE_TOKENS` using the conservative token estimator, and returns `truncated`, `next_cursor`, `next_page_hint`, and `estimated_tokens`.
- **Security:** Read-only (`readOnlyHint=true`, `destructiveHint=false`), host allowlist (`pypi.org`, `api.github.com`), strict validation rejecting URLs in place of names, path traversal (`..`), absolute paths, and backslashes; raw upstream HTML is replaced with `[raw upstream HTML omitted]`.
- **Structured Errors:** Every failure returns `isError=true` with a single JSON shape (never stack traces, secrets, or raw HTML):

```json
{
  "ok": false,
  "code": "not_found | invalid_input | rate_limited | upstream_error | truncated | not_allowed",
  "message": "Sanitized human-readable explanation.",
  "retryable": false,
  "hint": "Actionable next step for the caller."
}
```

---

## Tools Reference

### 1. `resolve_package`

- **When to use:** Call first at the start of any upgrade analysis to verify versions, resolve the GitHub repository, inspect tag mapping confidence, check `requires_python` changes, and view dependency diffs.
- **When NOT to use:** Do not use to read release notes, changelog text, code diffs, or post-release bug reports.
- **Inputs:** `package` (required), `from_version` (required), `to_version` (required), `repo_override` (optional `owner/repo`), `limit` (1–50, default 25), `cursor` (optional).
- **Size cap:** Bounded by `limit` (dependency diff items) and `MCP_MAX_RESPONSE_TOKENS` (default 2500).
- **Example call:**

```json
{
  "name": "resolve_package",
  "arguments": {
    "package": "httpx",
    "from_version": "0.27.0",
    "to_version": "0.28.0"
  }
}
```

### 2. `list_releases`

- **When to use:** Read GitHub release summaries and tags published in the upgrade window.
- **When NOT to use:** Do not use for `CHANGELOG.md` / migration guides (`get_changelog_section`), file diffs (`compare_versions`), or user regression reports (`search_issues`).
- **Inputs:** `package`, `from_version`, `to_version`, `include_prereleases` (default `false`), `repo_override`, `limit` (1–50, default 10), `cursor`.
- **Size cap:** Per-release body capped at 450 estimated tokens; full response capped at `MCP_MAX_RESPONSE_TOKENS`.
- **Example call:**

```json
{
  "name": "list_releases",
  "arguments": {
    "package": "httpx",
    "from_version": "0.27.0",
    "to_version": "0.28.0",
    "limit": 5
  }
}
```

### 3. `get_changelog_section`

- **When to use:** Read sliced `CHANGELOG.md`, `HISTORY.rst`, or migration guide sections between `from_version` and `to_version`.
- **When NOT to use:** Do not use for GitHub Releases (`list_releases`), code diffs (`compare_versions`), or undocumented PR/issue changes (`search_prs` / `search_issues`).
- **Inputs:** `package`, `from_version`, `to_version`, `version_filter` (optional), `source_path` (optional repo-relative path), `repo_override`, `limit` (1–50, default 5), `cursor`.
- **Size cap:** Per-section body capped at 600 estimated tokens; full response capped at `MCP_MAX_RESPONSE_TOKENS`.
- **Example call:**

```json
{
  "name": "get_changelog_section",
  "arguments": {
    "package": "httpx",
    "from_version": "0.27.0",
    "to_version": "0.28.0",
    "version_filter": "0.28"
  }
}
```

### 4. `compare_versions`

- **When to use:** Inspect tag-to-tag changes between `from_version` and `to_version`. Call with `view="summary"` or `"files"` first to see changed file stats without full patches, `view="commits"` for commit summaries, and `view="file_diff"` with `file_path` to fetch bounded per-file diff chunks on request.
- **When NOT to use:** Do not use to read a full source file at a tag (`get_file_at_tag`) or to run topic searches across all evidence types (`search_code_context`).
- **Inputs:** `package`, `from_version`, `to_version`, `view` (`"summary" | "files" | "commits" | "file_diff"`, default `"summary"`), `file_path` (optional repo-relative path), `repo_override`, `limit` (1–50, default 15), `cursor`.
- **Size cap:** Summary omits raw patches; `file_diff` slices patches into 40-line chunks bounded by `limit` and `MCP_MAX_RESPONSE_TOKENS`.
- **Example calls:**

```json
{
  "name": "compare_versions",
  "arguments": {
    "package": "httpx",
    "from_version": "0.27.0",
    "to_version": "0.28.0",
    "view": "summary",
    "limit": 15
  }
}
```

```json
{
  "name": "compare_versions",
  "arguments": {
    "package": "httpx",
    "from_version": "0.27.0",
    "to_version": "0.28.0",
    "view": "file_diff",
    "file_path": "httpx/_client.py",
    "limit": 2
  }
}
```

### 5. `search_prs`

- **When to use:** Search merged pull requests in the upgrade window by keyword or label to find breaking changes missing from release notes or changelogs.
- **When NOT to use:** Do not use for post-release user bug reports (`search_issues`), official release notes (`list_releases`), or cross-source semantic search (`search_code_context`).
- **Inputs:** `package`, `from_version`, `to_version`, `query` (optional), `label` (optional), `repo_override`, `limit` (1–50, default 10), `cursor`.
- **Size cap:** Per-PR body capped at 320 estimated tokens; full response capped at `MCP_MAX_RESPONSE_TOKENS`.
- **Example call:**

```json
{
  "name": "search_prs",
  "arguments": {
    "package": "httpx",
    "from_version": "0.27.0",
    "to_version": "0.28.0",
    "query": "proxies",
    "label": "breaking",
    "limit": 5
  }
}
```

### 6. `search_issues`

- **When to use:** Search GitHub issues opened after the target release (`after_release_only=true` by default) to detect post-release regressions and user-reported breakage.
- **When NOT to use:** Do not use for merged code changes prior to release (`search_prs` or `compare_versions`) or release notes (`list_releases`).
- **Inputs:** `package`, `from_version`, `to_version`, `query` (optional), `label` (optional), `state` (`"all" | "open" | "closed"`, default `"all"`), `since` (optional ISO-8601 UTC timestamp), `after_release_only` (default `true`), `repo_override`, `limit` (1–50, default 10), `cursor`.
- **Size cap:** Per-issue body capped at 320 estimated tokens; full response capped at `MCP_MAX_RESPONSE_TOKENS`.
- **Example call:**

```json
{
  "name": "search_issues",
  "arguments": {
    "package": "httpx",
    "from_version": "0.27.0",
    "to_version": "0.28.0",
    "query": "TypeError proxies",
    "state": "all",
    "limit": 5
  }
}
```

### 7. `search_code_context`

- **When to use:** Run retrieval-backed search (default: hybrid dense + Postgres `'simple'` FTS with RRF, optionally reranked) across all indexed evidence chunks filtered strictly to `package` and `from_version..to_version`.
- **When NOT to use:** Do not use to resolve package metadata/tags (`resolve_package`), list changed files (`compare_versions`), or read an exact source file at a tag (`get_file_at_tag`).
- **Inputs:** `package`, `from_version`, `to_version`, `query` (required), `source_types` (optional subset of `release`, `changelog`, `compare`, `pr`, `issue`), `limit` (1–30, default 8), `cursor`.
- **Size cap:** Per-chunk content capped at 350 estimated tokens; max 100 candidate fetch depth; full response capped at `MCP_MAX_RESPONSE_TOKENS`.
- **Example call:**

```json
{
  "name": "search_code_context",
  "arguments": {
    "package": "httpx",
    "from_version": "0.27.0",
    "to_version": "0.28.0",
    "query": "Client proxies removed",
    "source_types": ["changelog", "pr", "issue"],
    "limit": 5
  }
}
```

### 8. `get_file_at_tag`

- **When to use:** Read a repository-relative file (or locally cached changelog/patch slice in `db`/`snapshot` mode) at a specific git tag or ref to inspect exact public signatures or config files.
- **When NOT to use:** Do not use to list which files changed (`compare_versions`) or to search across evidence by topic (`search_code_context`).
- **Inputs:** `package`, `from_version`, `to_version`, `path` (repo-relative path, no leading `/` or `..`), `ref` (git tag/branch/SHA), `repo_override`, `limit` (1–300 lines, default 120), `cursor`.
- **Size cap:** Paginated by line `limit` and hard-capped at `MCP_MAX_RESPONSE_TOKENS`.
- **Example call:**

```json
{
  "name": "get_file_at_tag",
  "arguments": {
    "package": "httpx",
    "from_version": "0.27.0",
    "to_version": "0.28.0",
    "path": "httpx/_client.py",
    "ref": "0.28.0",
    "limit": 80
  }
}
```

### 9. `get_upgrade_signals`

- **When to use:** Run deterministic, zero-LLM upgrade signals: PyPI metadata diff (`requires_python` drops and base `requires_dist` changes) and Python AST public API diff resolved through package `__init__.py` re-exports and changed defining `.py` modules.
- **When NOT to use:** Do not use for prose release notes (`list_releases`), changelogs (`get_changelog_section`), or user-reported regressions (`search_issues`).
- **Inputs:** `package`, `from_version`, `to_version`, `include_metadata` (default `true`), `include_api_diff` (default `true`), `repo_override`, `limit` (1–50, default 25), `cursor`.
- **Size cap:** Bounded by `limit`, AST/snapshot file caps (`SNAPSHOT_MAX_FILES=25`, `SNAPSHOT_MAX_BYTES_PER_FILE=262144` / 256 KB per file side, `SNAPSHOT_MAX_TOTAL_BYTES=512000`), and `MCP_MAX_RESPONSE_TOKENS`.
- **Example call:**

```json
{
  "name": "get_upgrade_signals",
  "arguments": {
    "package": "httpx",
    "from_version": "0.27.0",
    "to_version": "0.28.0"
  }
}
```

### 10. `get_evidence_bundle`

- **When to use:** Retrieve a single size-bounded, cited overview across compare summary, changelog sections, GitHub releases, merged PRs, and post-release issues, together with deterministic `coverage` (`sources_found`, `sources_missing`, `is_low_coverage`, `truncation_notes`).
- **When NOT to use:** Do not use for full file diffs (`compare_versions` with `view="file_diff"`), full source files (`get_file_at_tag`), or targeted keyword filtering (`search_prs` / `search_issues`).
- **Inputs:** `package`, `from_version`, `to_version`, `include_sources` (optional subset of `["releases", "changelog", "compare", "prs", "issues"]`), `repo_override`, `limit` (1–50, default 15), `cursor`.
- **Size cap:** Per-item snippet capped and total response hard-bounded to `MCP_MAX_RESPONSE_TOKENS`. Every upstream item carries `evidence_id`, normalized `url`, and `untrusted: true`.
- **Example call:**

```json
{
  "name": "get_evidence_bundle",
  "arguments": {
    "package": "httpx",
    "from_version": "0.27.0",
    "to_version": "0.28.0",
    "limit": 12
  }
}
```

### 11. `scan_impact`

- **When to use:** Run a deterministic local Python AST and requirements impact scan against deterministic upgrade signals for a package upgrade window, splitting matches into `affects_you` and `no_usage_found` without echoing user source code.
- **When NOT to use:** Do not use to read upstream changelogs or issues (`get_evidence_bundle`); never pass remote git/HTTP URLs as `target_path` (rejected with `not_allowed`).
- **Inputs:** `package`, `from_version`, `to_version`, plus at least one of `requirements_text` (max 64 KiB), `source_files` (max 20 `.py` files / 128 KiB total), or `target_path` (local file or directory; symlinks and remote URLs rejected), `repo_override`, `limit` (1–100, default 25), `cursor`.
- **Size cap:** Output returns only file paths, line numbers, matched symbols, finding IDs, and scan coverage (`files_scanned`, `files_skipped`, `skipped_reasons`, `limits_note`), bounded to `MCP_MAX_RESPONSE_TOKENS`.
- **Example call:**

```json
{
  "name": "scan_impact",
  "arguments": {
    "package": "httpx",
    "from_version": "0.27.0",
    "to_version": "0.28.0",
    "requirements_text": "httpx>=0.27,<0.28\n",
    "source_files": {
      "app/client.py": "import httpx\nc = httpx.Client(proxies='http://127.0.0.1:8080')\n"
    }
  }
}
```
