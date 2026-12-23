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
