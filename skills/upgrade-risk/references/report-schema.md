# Report schema, tool map, and rubric

## MCP tools exposed by `repo-analyst` (all read-only, zero LLM inside)

| Tool | Purpose |
| --- | --- |
| `resolve_package` | Verify PyPI versions, resolve GitHub repo, inspect tag mapping and dependency changes |
| `get_upgrade_signals` | Deterministic PyPI metadata diff + AST public API diff with stable `evidence_id`s |
| `get_evidence_bundle` | Single size-bounded cited bundle (compare, changelog, releases, PRs, post-release issues) + `coverage` |
| `scan_impact` | Deterministic local AST + requirements impact scan (`affects_you` vs `no_usage_found`; never echoes raw code) |
| `list_releases` | Paginated GitHub release notes in the version window |
| `get_changelog_section` | Paginated `CHANGELOG.md` / `HISTORY.rst` / migration guide sections |
| `compare_versions` | Tag-to-tag summary, changed file stats, commit summaries, or bounded `file_diff` chunks |
| `search_prs` | Filtered merged PRs in the version window |
| `search_issues` | Filtered issues (defaults to `after_release_only=true` for post-release regressions) |
| `search_code_context` | Hybrid retrieval over ingested chunks (`db` / `snapshot` modes) |
| `get_file_at_tag` | Bounded line window of a specific repo file at a tag |

## Report fields

- `verdict`: `low` | `medium` | `high` | `unknown`
- `summary`: concise rationale citing the primary risk drivers or low-coverage reason
- `findings`: ordered highest severity first (`high` -> `medium` -> `low`), each containing:
  - `id`: stable identifier (preserve `SIG-*` IDs for deterministic signals)
  - `category`: one of the 8 categories below
  - `severity`: `low` | `medium` | `high`
  - `description`: concise explanation of what breaks and why
  - `affected_symbols`: list of fully qualified Python symbols or dependency names
  - `evidence`: list of upstream URLs returned by tools
  - `evidence_ids`: matching `ev_*` IDs from tool responses
  - `confidence`: `low` | `medium` | `high`
- `regressions`: post-release issues reporting breakage (`url`, `summary`, `status`)
- `recommended_steps`: actionable migration checklist (`- [ ] ...`)
- `coverage`: `sources_found`, `sources_missing`, `is_low_coverage`, `low_coverage_reason`, `truncation_notes`
- `not_found`: sources or topics checked with no results (or explicitly not analyzed)
- `impact` (optional, when `scan_impact` ran): `dependency`, `affects_you`, `no_usage_found`, `coverage`, and `limits_note`

## Categories

- `api_removed`: public function, class, method, attribute, or module was removed
- `signature_changed`: parameters removed, renamed, reordered, made required, or defaults changed
- `behavior_changed`: same API surface with incompatible runtime behavior
- `dependency_changed`: base dependency added, removed, or version bound tightened
- `python_support_dropped`: minimum supported Python version raised
- `config_changed`: configuration keys, env vars, or formats changed
- `deprecation`: still works now but emits deprecation warnings or is scheduled for removal
- `other`: breaking change not covered above

## Severity rubric

- `high`: breaks imports or common calls at runtime, drops a supported Python version, or has confirmed post-release regressions in common usage
- `medium`: behavior change, deprecation, or dependency tightening that may require code or config changes
- `low`: minor, edge-case, or cosmetic change with a straightforward workaround

## Coverage honesty rule

Core sources are `mapped_tags`, `releases`, `changelog`, and `compare`.
Coverage is low when tags fail to map OR two or more core sources are missing.
When coverage is low, the verdict **must** be `unknown` (never `low`), and the summary must explain which sources were missing.

## Output layout for human-readable Markdown reports

1. **Verdict & summary** (one paragraph rationale).
2. **Findings** (most severe first: severity, category, description, affected symbols, evidence links).
3. **Post-release regressions** (URL, summary, status; or explicitly note if issues were missing/not analyzed).
4. **Recommended steps** (Markdown checklist `- [ ] ...`).
5. **Impact scan** (optional: **Affects you** vs **No usage found**, plus static AST limits).
6. **Coverage & Not found** (found vs missing sources, truncation notes, what was not found, and public-sources disclaimer).
