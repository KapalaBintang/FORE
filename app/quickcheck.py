"""Lightweight zero-DB, zero-LLM deterministic upgrade risk quickcheck."""

from __future__ import annotations

import time
from collections.abc import Sequence
from datetime import UTC, datetime

import httpx
from pydantic import BaseModel, Field

from app.db.repository import InMemoryIngestionStore
from app.guardrails.policy import DEFAULT_POLICY, PolicyViolationError
from app.ingestion.exceptions import (
    GitHubAPIError,
    GitHubRequestBudgetExceeded,
    InvalidInputError,
    RepoResolutionError,
)
from app.ingestion.github_client import GitHubClient
from app.ingestion.models import CompareResult, IngestedCase, SnapshotFileContent, SyncState
from app.ingestion.pypi_client import PyPIClient
from app.ingestion.repo_resolver import resolve_github_repo
from app.ingestion.snapshot import (
    SnapshotFileCaps,
    discover_public_init_paths,
    is_package_python_path,
    is_public_python_module_path,
)
from app.ingestion.sync import _to_compare_model
from app.ingestion.version_mapper import map_version_to_tag
from app.report.schema import Coverage, Finding, UpgradeReport
from app.report.signals_only import (
    SIGNALS_ONLY_NOT_ANALYZED_NOTE,
    build_signals_only_report,
    split_signals_only_sources,
)
from app.signals.api_diff import diff_public_api
from app.signals.metadata_diff import diff_package_metadata
from app.signals.symbol_map import discover_reexport_target_paths

DEFAULT_PYTHON_VERSIONS: tuple[str, ...] = (
    "3.7",
    "3.8",
    "3.9",
    "3.10",
    "3.11",
    "3.12",
    "3.13",
    "3.14",
    "3.15",
)


class QuickcheckLimits(BaseModel):
    max_github_requests: int = Field(default=30, ge=1)
    max_files: int = Field(default=15, ge=1)
    max_bytes_per_file: int = Field(default=262_144, ge=1024)
    max_total_bytes: int = Field(default=512_000, ge=1024)
    max_tags: int = Field(default=200, ge=10)


class QuickcheckResult(BaseModel):
    report: UpgradeReport
    pypi_requests: int = Field(default=0, ge=0)
    github_requests: int = Field(default=0, ge=0)
    total_requests: int = Field(default=0, ge=0)
    elapsed_seconds: float = Field(default=0.0, ge=0.0)
    rate_limited: bool = False
    request_budget_hit: bool = False
    repo: str | None = None
    from_tag: str | None = None
    to_tag: str | None = None
    files_analyzed: int = Field(default=0, ge=0)


def _is_rate_limit_error(exc: GitHubAPIError) -> bool:
    if isinstance(exc, GitHubRequestBudgetExceeded):
        return False
    if exc.status_code == 429:
        return True
    return exc.status_code == 403 and "rate limit" in str(exc).lower()


async def _fetch_bounded_py_files(
    case: IngestedCase,
    github: GitHubClient,
    *,
    caps: SnapshotFileCaps,
    max_reexport_depth: int = 5,
) -> tuple[list[SnapshotFileContent], bool, bool, bool, str | None]:
    """Fetch changed public .py pairs while gracefully keeping partial results on cap/rate limit."""
    state = case.sync_state
    comp = case.compare_result
    if comp is None or not (state.repo_owner and state.repo_name):
        return [], False, False, False, None

    changed_pkg_py = {
        f.filename.strip().strip("/").replace("\\", "/")
        for f in comp.files
        if is_package_python_path(f.filename)
    }
    if not changed_pkg_py:
        return [], False, False, False, None

    changed_public_py = {p for p in changed_pkg_py if is_public_python_module_path(p)}
    public_init_paths = discover_public_init_paths(sorted(changed_pkg_py))
    raw_cache: dict[str, tuple[str | None, str | None, str | None, str | None]] = {}

    async def _fetch_pair(path: str) -> tuple[str | None, str | None, str | None, str | None]:
        if path in raw_cache:
            return raw_cache[path]
        from_pair = await github.get_file_at_tag(
            state.repo_owner or "",
            state.repo_name or "",
            path,
            ref=comp.base_tag,
            max_bytes=caps.max_bytes_per_file,
        )
        to_pair = await github.get_file_at_tag(
            state.repo_owner or "",
            state.repo_name or "",
            path,
            ref=comp.head_tag,
            max_bytes=caps.max_bytes_per_file,
        )
        from_text, from_url = from_pair if from_pair is not None else (None, None)
        to_text, to_url = to_pair if to_pair is not None else (None, None)
        result = (from_text, from_url, to_text, to_url)
        raw_cache[path] = result
        return result

    existing_init_paths: set[str] = set()
    defining_changed_paths: set[str] = set()
    visited_inits: set[str] = set()
    queue: list[tuple[str, int]] = [(p, 0) for p in public_init_paths]

    rate_limited = False
    budget_hit = False
    stop_note: str | None = None

    while queue:
        init_path, depth = queue.pop(0)
        if init_path in visited_inits or depth > max_reexport_depth:
            continue
        visited_inits.add(init_path)
        try:
            from_text, _, to_text, _ = await _fetch_pair(init_path)
        except GitHubRequestBudgetExceeded:
            budget_hit = True
            stop_note = (
                f"Stopped fetching files after reaching the GitHub request budget "
                f"({github.requests_made} requests); AST diff is partial."
            )
            break
        except GitHubAPIError as exc:
            if _is_rate_limit_error(exc):
                rate_limited = True
                stop_note = (
                    "GitHub API rate limit reached while fetching Python source files "
                    "(set GITHUB_TOKEN to raise the 60 req/hr unauthenticated limit); "
                    "AST diff is partial."
                )
                break
            raise

        if from_text is None and to_text is None:
            continue
        existing_init_paths.add(init_path)
        from_targets = (
            set(discover_reexport_target_paths(init_path, from_text)[0]) if from_text else set()
        )
        to_targets = (
            set(discover_reexport_target_paths(init_path, to_text)[0]) if to_text else set()
        )
        for target_path in sorted(from_targets | to_targets):
            if target_path in changed_pkg_py:
                defining_changed_paths.add(target_path)
            if (
                target_path.endswith("/__init__.py")
                and target_path not in visited_inits
                and depth < max_reexport_depth
            ):
                sub_prefix = target_path[: -len("__init__.py")]
                if target_path in changed_pkg_py or any(
                    p.startswith(sub_prefix) for p in changed_pkg_py
                ):
                    queue.append((target_path, depth + 1))

    ordered_paths: list[str] = []
    seen_ordered: set[str] = set()
    for group in (
        sorted(existing_init_paths),
        sorted(defining_changed_paths),
        sorted(changed_public_py),
    ):
        for p in group:
            if p not in seen_ordered:
                seen_ordered.add(p)
                ordered_paths.append(p)

    fetched: list[SnapshotFileContent] = []
    used_bytes = 0
    skipped = 0
    truncated = False

    for path in ordered_paths:
        if len(fetched) >= caps.max_files:
            skipped += 1
            truncated = True
            continue

        if path not in raw_cache and (rate_limited or budget_hit):
            skipped += 1
            truncated = True
            continue

        try:
            from_text, from_url, to_text, to_url = await _fetch_pair(path)
        except GitHubRequestBudgetExceeded:
            budget_hit = True
            truncated = True
            skipped += 1
            stop_note = (
                f"Stopped fetching files after reaching the GitHub request budget "
                f"({github.requests_made} requests); AST diff is partial."
            )
            continue
        except GitHubAPIError as exc:
            if _is_rate_limit_error(exc):
                rate_limited = True
                truncated = True
                skipped += 1
                stop_note = (
                    "GitHub API rate limit reached while fetching Python source files "
                    "(set GITHUB_TOKEN to raise the 60 req/hr unauthenticated limit); "
                    "AST diff is partial."
                )
                continue
            raise

        if from_text is None and to_text is None:
            skipped += 1
            truncated = True
            continue

        pair_bytes = len((from_text or "").encode("utf-8")) + len((to_text or "").encode("utf-8"))
        if used_bytes + pair_bytes > caps.max_total_bytes:
            skipped += 1
            truncated = True
            continue

        used_bytes += pair_bytes
        fetched.append(
            SnapshotFileContent(
                path=path,
                from_ref=comp.base_tag,
                to_ref=comp.head_tag,
                from_content=from_text,
                to_content=to_text,
                from_url=from_url,
                to_url=to_url,
            )
        )

    note = stop_note
    if note is None and truncated:
        note = (
            f"Fetched {len(fetched)} .py file(s) ({used_bytes} bytes); "
            f"skipped {skipped} file(s) due to quickcheck file/size caps."
        )
    return fetched, truncated or rate_limited or budget_hit, rate_limited, budget_hit, note


async def run_quickcheck(
    package: str,
    from_version: str,
    to_version: str,
    *,
    repo_override: str | None = None,
    github_token: str | None = None,
    limits: QuickcheckLimits | None = None,
    python_versions: Sequence[str] = DEFAULT_PYTHON_VERSIONS,
    pypi_http_client: httpx.AsyncClient | None = None,
    github_http_client: httpx.AsyncClient | None = None,
) -> QuickcheckResult:
    """Run deterministic PyPI metadata + static AST API quickcheck with zero DB and zero LLM."""
    started = time.perf_counter()
    resolved_limits = limits or QuickcheckLimits()

    try:
        pkg = DEFAULT_POLICY.validate_package_name(package)
    except PolicyViolationError as exc:
        raise InvalidInputError(exc.detail) from exc
    from_v = from_version.strip()
    to_v = to_version.strip()
    if not from_v or not to_v:
        raise InvalidInputError("Both FROM and TO versions are required.")
    if from_v == to_v:
        raise InvalidInputError("FROM and TO versions must be different.")

    window = f"{from_v}..{to_v}"
    store = InMemoryIngestionStore()
    truncation_notes: list[str] = []
    extra_not_found: list[str] = []
    findings: list[Finding] = []
    rate_limited = False
    request_budget_hit = False
    repo_slug: str | None = None
    from_tag: str | None = None
    to_tag: str | None = None
    compare_result: CompareResult | None = None
    fetched_files: list[SnapshotFileContent] = []
    tags_mapped = False

    pypi = PyPIClient(http_client=pypi_http_client)
    github = GitHubClient(
        token=github_token,
        http_client=github_http_client,
        max_retries=0 if github_http_client is not None else 1,
        max_rate_limit_wait=0.0,
        max_requests=resolved_limits.max_github_requests,
    )

    try:
        async with pypi, github:
            from_meta = await pypi.fetch_version(pkg, from_v)
            to_meta = await pypi.fetch_version(pkg, to_v)
            store.upsert_version(from_meta, window)
            store.upsert_version(to_meta, window)

            meta_batch = diff_package_metadata(
                from_meta,
                to_meta,
                version_window=window,
                python_versions=python_versions,
            )
            findings.extend(meta_batch.findings)

            repo_ref = None
            try:
                repo_ref = resolve_github_repo(to_meta, repo_override=repo_override)
            except RepoResolutionError:
                try:
                    repo_ref = resolve_github_repo(from_meta, repo_override=repo_override)
                except RepoResolutionError as exc:
                    extra_not_found.append(str(exc))

            if repo_ref is not None:
                repo_slug = repo_ref.full_name
                store.upsert_package(pkg, repo_ref)
                try:
                    tag_names, _tags_trunc = await github.list_tags(
                        repo_ref.owner,
                        repo_ref.name,
                        max_tags=resolved_limits.max_tags,
                    )
                    from_match = map_version_to_tag(pkg, from_v, tag_names)
                    to_match = map_version_to_tag(pkg, to_v, tag_names)
                    from_tag = from_match.tag
                    to_tag = to_match.tag

                    if from_tag and to_tag:
                        tags_mapped = True
                        comp_res = await github.compare_tags(
                            repo_ref.owner,
                            repo_ref.name,
                            from_tag,
                            to_tag,
                        )
                        if comp_res.data is not None:
                            compare_result = _to_compare_model(
                                comp_res.data,
                                package=pkg,
                                version_window=window,
                                base_tag=from_tag,
                                head_tag=to_tag,
                                commits_truncated=comp_res.commits_truncated,
                                files_truncated=comp_res.files_truncated,
                            )
                            store.upsert_compare_result(compare_result)
                            sync_state = SyncState(
                                package=pkg,
                                version_window=window,
                                from_version=from_v,
                                to_version=to_v,
                                repo_owner=repo_ref.owner,
                                repo_name=repo_ref.name,
                                from_tag=from_tag,
                                to_tag=to_tag,
                                status="partial",
                                synced_at=datetime.now(UTC),
                            )
                            store.upsert_sync_state(sync_state)
                            case = store.load_case_data(pkg, window)
                            if case is not None:
                                caps = SnapshotFileCaps(
                                    max_files=resolved_limits.max_files,
                                    max_bytes_per_file=resolved_limits.max_bytes_per_file,
                                    max_total_bytes=resolved_limits.max_total_bytes,
                                )
                                (
                                    fetched_files,
                                    _files_trunc,
                                    files_rate_limited,
                                    files_budget_hit,
                                    file_note,
                                ) = await _fetch_bounded_py_files(case, github, caps=caps)
                                if files_rate_limited:
                                    rate_limited = True
                                    extra_not_found.append(
                                        "GitHub API rate limit reached; set GITHUB_TOKEN for "
                                        "higher limits (60 req/hr unauthenticated)."
                                    )
                                if files_budget_hit:
                                    request_budget_hit = True
                                if file_note:
                                    truncation_notes.append(file_note)
                                api_batch = diff_public_api(
                                    fetched_files,
                                    version_window=window,
                                    compare_result=compare_result,
                                )
                                findings.extend(api_batch.findings)
                    else:
                        extra_not_found.append(
                            f"Could not map versions {from_v!r} / {to_v!r} to GitHub tags in "
                            f"{repo_ref.full_name}; skipped GitHub AST API diff."
                        )
                except GitHubRequestBudgetExceeded as exc:
                    request_budget_hit = True
                    truncation_notes.append(str(exc))
                    extra_not_found.append(
                        f"GitHub request budget ({resolved_limits.max_github_requests}) reached "
                        "before completing GitHub comparison; showing partial results."
                    )
                except GitHubAPIError as exc:
                    if _is_rate_limit_error(exc):
                        rate_limited = True
                        truncation_notes.append(
                            "GitHub API rate limit exceeded; AST diff skipped or partial."
                        )
                        extra_not_found.append(
                            "GitHub API rate limit reached; set GITHUB_TOKEN to raise the "
                            "60 req/hr unauthenticated limit and rerun."
                        )
                    else:
                        truncation_notes.append(
                            f"GitHub API error ({exc.status_code or 'network'}): "
                            "AST diff skipped or partial."
                        )
                        extra_not_found.append(
                            f"Could not read GitHub data for {repo_ref.full_name}; "
                            "showing PyPI metadata diff only."
                        )
    finally:
        pypi_reqs = pypi.requests_made
        gh_reqs = github.requests_made

    sources_found: list[str] = ["compare"] if (tags_mapped and compare_result is not None) else []
    sources_missing: list[str] = ["releases", "changelog", "prs", "issues"]
    if "compare" not in sources_found:
        sources_missing.insert(0, "compare")

    coverage = Coverage(
        sources_found=sources_found,
        sources_missing=sources_missing,
        truncation_notes=truncation_notes,
        low_coverage=True,
    )
    report = build_signals_only_report(
        package=pkg,
        from_version=from_v,
        to_version=to_v,
        findings=findings,
        coverage=coverage,
        extra_not_found=extra_not_found,
    )
    elapsed = round(time.perf_counter() - started, 3)
    return QuickcheckResult(
        report=report,
        pypi_requests=pypi_reqs,
        github_requests=gh_reqs,
        total_requests=pypi_reqs + gh_reqs,
        elapsed_seconds=elapsed,
        rate_limited=rate_limited,
        request_budget_hit=request_budget_hit,
        repo=repo_slug,
        from_tag=from_tag,
        to_tag=to_tag,
        files_analyzed=len(fetched_files),
    )


def render_quickcheck_text(result: QuickcheckResult) -> str:
    """Render a QuickcheckResult as clean, readable terminal text."""
    report = result.report
    lines: list[str] = [
        f"Upgrade Risk Quickcheck: {report.package} {report.from_version} -> {report.to_version}",
        f"Verdict: {report.verdict.upper()} (signals-only)",
        f"Note: {SIGNALS_ONLY_NOT_ANALYZED_NOTE}",
    ]
    if result.repo:
        tag_part = (
            f" ({result.from_tag} -> {result.to_tag})"
            if result.from_tag and result.to_tag
            else " (tags unmapped)"
        )
        lines.append(f"Repository: {result.repo}{tag_part}")
    lines.append("")

    if report.findings:
        lines.append(f"Findings ({len(report.findings)}):")
        severity_rank = {"high": 0, "medium": 1, "low": 2}
        ordered = sorted(report.findings, key=lambda f: (severity_rank.get(f.severity, 9), f.id))
        for finding in ordered:
            lines.append(
                f"  [{finding.severity.upper()}] ({finding.category}) {finding.description}"
            )
            if finding.affected_symbols:
                lines.append(f"    Symbols: {', '.join(finding.affected_symbols)}")
            for ev_url in finding.evidence[:3]:
                lines.append(f"    Source: {ev_url}")
    else:
        lines.append(
            "Findings (0): No deterministic PyPI metadata or static AST public API breaks detected."
        )
        lines.append(
            "  Because changelog, PR, and issue text were not analyzed, verdict stays UNKNOWN."
        )

    lines.append("")
    analyzed, _, not_collected = split_signals_only_sources(report.coverage)
    lines.append(f"Analyzed sources: {', '.join(analyzed)}")
    lines.append(f"Not analyzed / not collected: {', '.join(not_collected)}")
    if report.coverage.truncation_notes:
        lines.append("Coverage notes:")
        for note in report.coverage.truncation_notes:
            lines.append(f"  - {note}")
    if report.not_found:
        lines.append("Not found / limitations:")
        for item in report.not_found:
            lines.append(f"  - {item}")
    lines.append("")
    lines.append(
        f"Requests: {result.total_requests} "
        f"(PyPI: {result.pypi_requests}, GitHub: {result.github_requests}) | "
        f"Files analyzed: {result.files_analyzed} | Elapsed: {result.elapsed_seconds:.2f}s"
    )
    return "\n".join(lines)
