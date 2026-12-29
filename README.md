<div align="center">

English · [Bahasa Indonesia](https://github.com/KapalaBintang/FORE/blob/main/docs/readme/README_id.md)

<br />

<img src="https://raw.githubusercontent.com/KapalaBintang/FORE/main/docs/assets/prometheus-logo.jpg" alt="Upgrade Risk Analyst logo" width="160" />

# Upgrade Risk Analyst

**FORE: Find Out Risks Early**

See what breaks before you upgrade a Python package — with citations.

Check breaking changes between two versions of any Python library, map them directly to your local `file:line` call sites, and inspect the exact upstream source lines — without installing the package, running Docker, or sending your code to an LLM.

[![CI](https://github.com/KapalaBintang/FORE/actions/workflows/ci.yml/badge.svg)](https://github.com/KapalaBintang/FORE/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-E8651A?style=flat-square)](https://github.com/KapalaBintang/FORE/blob/main/LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-111111?style=flat-square)](https://github.com/KapalaBintang/FORE/blob/main/pyproject.toml)

<br />

<img src="https://raw.githubusercontent.com/KapalaBintang/FORE/main/docs/assets/hero-scan.png" alt="Real terminal output of repo-analyst scan examples/sample-httpx-app --to httpx==0.28.0 flagging client.py:5 with four line-anchored GitHub source URLs" width="1000" />

<sub>Unedited real output from running <code>repo-analyst scan</code> on <a href="https://github.com/KapalaBintang/FORE/tree/main/examples/sample-httpx-app">examples/sample-httpx-app</a>, rendered with <a href="https://github.com/KapalaBintang/FORE/blob/main/scripts/render_readme_hero.py">scripts/render_readme_hero.py</a>.</sub>

</div>

---

## What it does

Upgrade Risk Analyst compares two versions of a Python package using PyPI metadata and static Python AST diffs across GitHub tags, without installing or executing the package. It scans your local codebase with Python's `ast` module and points to the exact `file:line` affected by removed parameters, functions, or classes — keeping your source code strictly on your machine. When you need deeper context, an optional full mode (CLI, web UI, or 11-tool read-only MCP server) also reads changelogs, releases, merged PRs, and post-release issues and verifies every citation against its sources. Whenever coverage is partial or only deterministic checks ran, it warns at the top and never claims an upgrade is safe (`low`).

---

## Get started

The lightweight CLI needs **no Docker, no Postgres, and no LLM key** (no `torch` or database driver required). Install from PyPI (Python 3.12+):

```bash
pip install repo-analyst
repo-analyst quickcheck httpx 0.27.0 0.28.0
repo-analyst scan ./your-project --to httpx==0.28.0
```

Set `GITHUB_TOKEN` (optional) to raise GitHub's 60 requests/hour anonymous limit.

Optional extras add the MCP server (`pip install "repo-analyst[mcp]"`), the FastAPI web server (`pip install "repo-analyst[server]"`), or the full Postgres + agent stack (`pip install "repo-analyst[all]"`). You can also install directly from GitHub with `pip install git+https://github.com/KapalaBintang/FORE.git`. For full setup details, see [`docs/reference.md`](https://github.com/KapalaBintang/FORE/blob/main/docs/reference.md#full-setup-agent-postgres-web-ui-mcp).

---

## GitHub Action

> **Status: verified on a live same-repo pull request** ([bintang25272552-web/fore-test#1](https://github.com/bintang25272552-web/fore-test/pull/1): comment posted, `client.py:3` flagged for `proxies`, check passed, full coverage). Updating the existing comment on a second push and pull requests from forks (summary-only fallback) are **still untested on live PRs** (tested offline only); see [testing steps](https://github.com/KapalaBintang/FORE/blob/main/docs/reference.md#testing-the-github-action-on-a-throwaway-repo).

Add `.github/workflows/upgrade-risk.yml` to run deterministic upgrade checks and post one updatable PR comment whenever `requirements*.txt` or `pyproject.toml` pins change (no LLM or extra secrets required):

```yaml
name: Upgrade Risk Check

on:
  pull_request:
    paths:
      - "**/requirements*.txt"
      - "**/pyproject.toml"

permissions:
  contents: read
  pull-requests: write

jobs:
  upgrade-risk:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0

      # Pin the release tag (or a full commit SHA)
      - uses: KapalaBintang/FORE@v0.13.0
        with:
          max-packages: "5"
```

---

## Examples

Both examples below are real runs executed with zero LLM calls (Example 1 ran with `GITHUB_TOKEN` for full GitHub AST coverage; Example 2 ran anonymously with no token).

### 1. Scan a local project before upgrading `httpx` (`0.27.0` -> `0.28.0`)

```bash
repo-analyst scan examples/sample-httpx-app --to httpx==0.28.0
```

- **Result:** `Verdict: HIGH (signals-only)` — flagged `client.py:5 [httpx.Client.__init__] call passes affected keyword argument 'proxies'` (`Affected code lines (1)`, `7` unaffected findings separated under `No usage found`; full AST coverage in `40` requests — `2` PyPI, `38` GitHub — in `36.23s`).
- **Cited sources:** [`httpx/_client.py#L1363` (0.27.0)](https://github.com/encode/httpx/blob/0.27.0/httpx/_client.py#L1363) -> [`httpx/_client.py#L1355` (0.28.0)](https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py#L1355), and [`httpx/_client.py#L618` (0.27.0)](https://github.com/encode/httpx/blob/0.27.0/httpx/_client.py#L618) -> [`httpx/_client.py#L641` (0.28.0)](https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py#L641).

### 2. Quickcheck a package upgrade (`iniconfig` `1.1.1` -> `2.0.0`)

```bash
repo-analyst quickcheck iniconfig 1.1.1 2.0.0
```

- **Result:** `Verdict: HIGH (signals-only)` — 2 deterministic findings with full GitHub AST coverage (9 requests, 4 files analyzed, 7.49s):
  - `[HIGH]` Removed public function `setup.main`.
  - `[MEDIUM]` Default value of parameter `convert` in `iniconfig.IniConfig.get` changed from `str` to `None`.
- **Cited sources:** [`src/iniconfig/__init__.py` (v1.1.1)](https://github.com/pytest-dev/iniconfig/blob/v1.1.1/src/iniconfig/__init__.py), [`src/iniconfig/__init__.py` (v2.0.0)](https://github.com/pytest-dev/iniconfig/blob/v2.0.0/src/iniconfig/__init__.py), and [`v1.1.1...v2.0.0` compare](https://github.com/pytest-dev/iniconfig/compare/v1.1.1...v2.0.0).

---

## Web UI

Prefer a browser over the CLI? The React + TypeScript frontend (`web/`) serves a 16-package precomputed gallery with zero keys, live SSE progress with memory-only BYOK keys, and an optional impact check. Code pasted for the Web UI impact check is **sent to the API server** (`POST /v1/reports`) for in-memory Python AST scanning — it is **never sent to an LLM** and **raw source is never stored** (only `file:line` match locations are attached if you opt in to `store_impact`; self-hosting via `repo-analyst serve` keeps that server on `127.0.0.1`, and CLI `repo-analyst scan` never sends code off your machine).

<div align="center">

<img src="https://raw.githubusercontent.com/KapalaBintang/FORE/main/docs/assets/web-showcase.gif" alt="Animated showcase of the Upgrade Risk Analyst web UI featuring the GSAP-animated Prometheus torch, floating AST signal diff and coverage gate cards, and dark obsidian interface" width="780" />

<sub>Recorded live from <code>web/dist</code> with <a href="https://github.com/KapalaBintang/FORE/blob/main/scripts/render_web_showcase.py">scripts/render_web_showcase.py</a>. Run locally via <a href="https://github.com/KapalaBintang/FORE/blob/main/docs/reference.md#full-setup-agent-postgres-web-ui-mcp"><code>repo-analyst serve</code></a> or Docker.</sub>

</div>

---

## How it works

The default CLI (`quickcheck`, `scan`) and GitHub Action run deterministic checks only: they fetch PyPI release metadata and changed `.py` files across GitHub tags, diff public AST signatures, and match affected symbols against your local repository without uploading your code. Optional full mode adds a Postgres + pgvector hybrid index, an 11-tool read-only MCP server, and a LangGraph agent that reads changelogs, merged PRs, and post-release issues and checks every claim against its citations.

```text
Package + FROM..TO
  ├──> Deterministic Signals (PyPI metadata + static Python AST diff)
  │      └──> Local AST Impact Scan (user code stays local)
  │             └──> Cited Risk Report (CLI, Markdown, JSON, PR comment)
  └──> Optional Full Mode: 11 MCP Tools + LangGraph Agent (Changelogs, PRs, Issues)
         └──> Verified Citations ──> Cited Risk Report
```

---

## Results

We tested whether reading PRs, issues, and AST diffs beats a changelog-only baseline on breaking changes that are missing from changelogs. **The hypothesis was not supported on either split:**
- **Dev (`n=6`):** `agent` and `agent+signals` improved overall finding recall (`0.5533` vs `0.3867`), but tied `baseline-a` on hidden recall (`0.3000` vs `0.3000`) with lower precision (`0.2236` vs `0.2923`) and lower verdict match (`4/6` vs `5/6`).
- **Test (`n=4`):** `baseline-a` outperformed `agent` and `agent+signals` on overall recall (`0.8750` vs `0.6250`), hidden recall (`0.7500` vs `0.5000`), precision (`0.2649` vs `0.1906`), and verdict match (`3/4` vs `2/4`), while `agent` and `agent+signals` achieved higher citation accuracy (`1.0000` / `0.9333` vs `0.7500`) and groundedness (`1.0000` / `0.8833` vs `0.7500`) at ~6.5–6.75× more LLM requests.

### Dev split (`evals/datasets/cases.jsonl`, `n=6`, `nvidia/nemotron-3.5-super-vl:free`)

| Mode | Recall | Precision | Hidden recall | Citation acc | Groundedness | Unjudged | Verdict match | Reqs / report |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline-a` (changelog-only) | 0.3867 | 0.2923 | 0.3000 | 1.0000 | 1.0000 | 0* | 0.8333 (5/6) | 1.00 |
| `baseline-b` (single-pass RAG) | 0.3067 | 0.2177 | 0.1000 | 0.9000 | 0.9000 | 0 | 0.5000 (3/6) | 1.00 |
| `agent` (LangGraph, no signals) | 0.5533 | 0.2317 | 0.3000 | 1.0000 | 1.0000 | 0 | 0.6667 (4/6) | 6.67 |
| `agent+signals` (LangGraph + AST/PyPI signals) | 0.5533 | 0.2236 | 0.3000 | 0.9821 | 0.9527 | 0* | 0.6667 (4/6) | 6.50 |
| `skill` (MCP bundle + `SKILL.md`) | TBD | TBD | TBD | TBD | TBD | TBD | TBD | TBD |

### Test split (`evals/datasets/cases.jsonl`, `n=4`, `nvidia/nemotron-3.5-super-vl:free`)

| Mode | Recall | Precision | Hidden recall | Citation acc | Groundedness | Unjudged | Verdict match | Reqs / report |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline-a` (changelog-only) | 0.8750 | 0.2649 | 0.7500 | 0.7500 | 0.7500 | 0 | 0.7500 (3/4) | 1.00 |
| `baseline-b` (single-pass RAG) | 0.3333 | 0.3000 | 0.0000 | 0.6500 | 0.6500 | 0 | 0.2500 (1/4) | 1.00 |
| `agent` (LangGraph, no signals) | 0.6250 | 0.1938 | 0.5000 | 1.0000 | 1.0000 | 0 | 0.5000 (2/4) | 6.50 |
| `agent+signals` (LangGraph + AST/PyPI signals) | 0.6250 | 0.1906 | 0.5000 | 0.9333 | 0.8833 | 0 | 0.5000 (2/4) | 6.75 |
| `skill` (MCP bundle + `SKILL.md`) | TBD | TBD | TBD | TBD | TBD | TBD | TBD | TBD |

**Important caveats & unverified items** (source JSON filenames and details in [`docs/launch.md`](https://github.com/KapalaBintang/FORE/blob/main/docs/launch.md) and [`docs/decisions.md`](https://github.com/KapalaBintang/FORE/blob/main/docs/decisions.md)):
- **Sample size:** `n=6` on `dev`, `n=4` on `test` (`10` cases total); `control_pass_count` was `0/1` across all modes on both splits.
- **Test cases were seen before two fixes** (AST inheritance/re-export resolution and citation-judge passage batching), so test-split results are not strictly blind.
- **Gold labels are self-authored** across the dataset.
- **`skill` mode is unmeasured** (`TBD`; verified offline with a fake LLM only).
- **MCP client installs are unverified** (client configs in [`docs/install.md`](https://github.com/KapalaBintang/FORE/blob/main/docs/install.md) have not been tested end to end in live external clients).
- **Langfuse tracing covers the CLI `check` command only**, not `eval` runs or the FastAPI web API.
- **The GitHub Action is verified on a live same-repo pull request** ([bintang25272552-web/fore-test#1](https://github.com/bintang25272552-web/fore-test/pull/1)); updating the comment on a second push and PRs from forks are still untested live (offline-tested only).
- *\*Dev `baseline-a` and `agent+signals` were recorded before `total_unjudged_citations` was added; all judge batches succeeded with 0 unjudged findings.*

---

## Limitations

- **Signals-only mode skips prose sources:** `quickcheck`, `scan`, and the GitHub Action do not read changelogs, PRs, or issues, so they miss behavioral changes without signature changes and never emit `low`.
- **Static AST misses dynamic Python patterns:** module `__getattr__` removals (such as `flask.escape` and `flask.Markup` in Flask 2.3.3 -> 3.0.0), runtime monkey-patching, dynamic imports, and `getattr`/`eval`/`exec` usage are not detected.
- **Exact pins only:** `scan` and the Action read only `requirements*.txt` and `pyproject.toml` with `==` pins; lock files (`uv.lock`, `poetry.lock`, `Pipfile.lock`) are not parsed.
- **Anonymous GitHub rate limits:** without `GITHUB_TOKEN`, GitHub's 60 requests/hour limit causes partial AST coverage (flagged at the top of the output).
- **GitHub Action live test scope:** verified on a live same-repo PR; updating the comment on a second push and PRs from forks are still untested live.

---

## Documentation

- [Full Reference & Setup Guide](https://github.com/KapalaBintang/FORE/blob/main/docs/reference.md) — full agent/Postgres/web setup, 11 MCP tools, tech stack, project layout, CI gate, failure handling, Action test guide, and roadmap
- [Install Guide](https://github.com/KapalaBintang/FORE/blob/main/docs/install.md) — local CLI, Docker self-host, MCP clients, and `skills/upgrade-risk/SKILL.md`
- [MCP Tool Reference](https://github.com/KapalaBintang/FORE/blob/main/docs/mcp-tools.md) — schemas and limits for all 11 read-only MCP tools
- [Agent Graph](https://github.com/KapalaBintang/FORE/blob/main/docs/agent-graph.md) — compiled LangGraph workflow diagram
- [Public API & BYOK Spec](https://github.com/KapalaBintang/FORE/blob/main/docs/api.md) — FastAPI endpoints, SSE streaming, gallery, and key-handling rules
- [Observability](https://github.com/KapalaBintang/FORE/blob/main/docs/observability.md) — optional self-hosted Langfuse tracing, redaction, and cost tracking
- [Memory & Privacy](https://github.com/KapalaBintang/FORE/blob/main/docs/memory.md) — repo cache TTL and local source privacy guarantees
- [Design Decisions](https://github.com/KapalaBintang/FORE/blob/main/docs/decisions.md) — recorded architecture and evaluation trade-offs
- [Launch & Mode Comparison](https://github.com/KapalaBintang/FORE/blob/main/docs/launch.md) — three-mode comparison and demo walkthrough
- [Contributing Guide](https://github.com/KapalaBintang/FORE/blob/main/CONTRIBUTING.md) — local setup, test commands, safety rules, and PR checklist

---

## License

MIT — see [LICENSE](https://github.com/KapalaBintang/FORE/blob/main/LICENSE).
