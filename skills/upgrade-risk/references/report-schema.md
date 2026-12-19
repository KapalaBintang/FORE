# Report schema and rubric

## Fields
- verdict: low | medium | high | unknown
- summary: short rationale
- findings: list of
  - id
  - category
  - severity: low | medium | high
  - description
  - affected_symbols: list of strings
  - evidence: list of URLs or evidence ids
  - confidence: low | medium | high
- regressions: issues opened after the target release that report breakage (URL, summary, status)
- recommended_steps: list of strings
- coverage: sources found, sources missing, truncation notes
- not_found: things searched for but not found

## Categories
- api_removed: a public function, class, or module was removed
- signature_changed: parameters were removed, renamed, reordered, or defaults changed
- behavior_changed: same API, different behavior
- dependency_changed: dependency bounds or requirements changed
- python_support_dropped: a Python version is no longer supported
- config_changed: configuration keys or formats changed
- deprecation: still works but is scheduled for removal
- other

## Severity rubric
- high: breaks import or common calls at runtime, or drops a supported Python version
- medium: behavior change or deprecation that may need code or config changes
- low: minor or cosmetic change with a simple fix

## Coverage guidance
Coverage is low when two or more of these are missing: mapped tags, release notes, changelog or migration docs, compare results. With low coverage the verdict is unknown.
