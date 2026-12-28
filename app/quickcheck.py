"""Lightweight zero-DB, zero-LLM deterministic upgrade risk quickcheck."""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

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
from app.signals.api_diff import diff_public_api, extract_module_api
from app.signals.metadata_diff import diff_package_metadata
from app.signals.symbol_map import build_public_symbol_map, discover_reexport_target_paths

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


def default_quickcheck_limits(*, has_github_token: bool) -> QuickcheckLimits:
    """Return higher default GitHub budgets when GITHUB_TOKEN is configured."""
    if has_github_token:
        return QuickcheckLimits(max_github_requests=100, max_files=30)
    return QuickcheckLimits(max_github_requests=30, max_files=15)


class QuickcheckResult(BaseModel):
    report: UpgradeReport
    pypi_requests: int = Field(default=0, ge=0)
    github_requests: int = Field(default=0, ge=0)
    github_cache_hits: int = Field(default=0, ge=0)
    total_requests: int = Field(default=0, ge=0)
    elapsed_seconds: float = Field(default=0.0, ge=0.0)
    rate_limited: bool = False
    request_budget_hit: bool = False
    ast_diff_complete: bool = False
    incomplete_reason: str | None = None
    repo: str | None = None
    from_tag: str | None = None
    to_tag: str | None = None
    files_analyzed: int = Field(default=0, ge=0)
    symbol_sources: dict[str, list[str]] = Field(default_factory=dict)


def default_quickcheck_cache_dir() -> Path:
    """Return the user-level disk cache directory for public GitHub file contents."""
    override = os.environ.get("REPO_ANALYST_CACHE_DIR", "").strip()
    if override:
        return Path(override) / "quickcheck"
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", "").strip()
        if base:
            return Path(base) / "repo-analyst" / "quickcheck"
    return Path.home() / ".cache" / "repo-analyst" / "quickcheck"


class _GitHubFileDiskCache:
    """Simple disk cache for public GitHub files, compare payloads, and short-TTL tags."""

    def __init__(self, root: Path | None) -> None:
        self._root = root
        self.hits: int = 0

    def _entry_path(self, kind: str, raw_key: str) -> Path | None:
        if self._root is None:
            return None
        key = hashlib.sha256(raw_key.encode()).hexdigest()
        return self._root / kind / key[:2] / f"{key}.json"

    def get(
        self, owner: str, repo: str, ref: str, path: str
    ) -> tuple[bool, tuple[str, str] | None]:
        entry = self._entry_path("files", f"{owner}/{repo}@{ref}:{path}")
        if entry is None or not entry.is_file():
            return False, None
        try:
            payload = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False, None
        self.hits += 1
        if not payload.get("found"):
            return True, None
        content = payload.get("content")
        url = payload.get("url")
        if isinstance(content, str) and isinstance(url, str):
            return True, (content, url)
        return False, None

    def put(
        self,
        owner: str,
        repo: str,
        ref: str,
        path: str,
        value: tuple[str, str] | None,
    ) -> None:
        entry = self._entry_path("files", f"{owner}/{repo}@{ref}:{path}")
        if entry is None:
            return
        try:
            entry.parent.mkdir(parents=True, exist_ok=True)
            data = (
                {"found": True, "content": value[0], "url": value[1]}
                if value is not None
                else {"found": False}
            )
            entry.write_text(json.dumps(data), encoding="utf-8")
        except OSError:
            pass

    def get_json(
        self, kind: str, raw_key: str, *, ttl_seconds: float | None = None
    ) -> tuple[bool, object]:
        entry = self._entry_path(kind, raw_key)
        if entry is None or not entry.is_file():
            return False, None
        try:
            if ttl_seconds is not None:
                age = time.time() - entry.stat().st_mtime
                if age > ttl_seconds:
                    return False, None
            payload = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False, None
        self.hits += 1
        return True, payload

    def put_json(self, kind: str, raw_key: str, payload: object) -> None:
        entry = self._entry_path(kind, raw_key)
        if entry is None:
            return
        try:
            entry.parent.mkdir(parents=True, exist_ok=True)
            entry.write_text(json.dumps(payload), encoding="utf-8")
        except OSError:
            pass


def _is_rate_limit_error(exc: GitHubAPIError) -> bool:
    if isinstance(exc, GitHubRequestBudgetExceeded):
        return False
    if exc.status_code == 429:
        return True
    return exc.status_code == 403 and "rate limit" in str(exc).lower()


def _github_token_hint(*, has_token: bool) -> str:
    if has_token:
        return "Pass --max-requests to raise the per-run cap."
    return (
        "Set GITHUB_TOKEN to raise the 60 req/hr unauthenticated limit "
        "and unlock a higher default request budget."
    )


async def _fetch_bounded_py_files(
    case: IngestedCase,
    github: GitHubClient,
    *,
    caps: SnapshotFileCaps,
    disk_cache: _GitHubFileDiskCache,
    has_github_token: bool,
    max_reexport_depth: int = 5,
) -> tuple[list[SnapshotFileContent], bool, bool, bool, str | None]:
    """Fetch changed public .py pairs while reusing disk cache and skipping wasted 404s."""
    state = case.sync_state
    comp = case.compare_result
    if comp is None or not (state.repo_owner and state.repo_name):
        return [], False, False, False, None

    owner = state.repo_owner or ""
    repo = state.repo_name or ""

    file_status: dict[str, str] = {}
    changed_pkg_py: set[str] = set()
    for f in comp.files:
        norm = f.filename.strip().strip("/").replace("\\", "/")
        if is_package_python_path(norm):
            changed_pkg_py.add(norm)
            file_status[norm] = (f.status or "modified").lower()
    if not changed_pkg_py:
        return [], False, False, False, None

    changed_public_py = {p for p in changed_pkg_py if is_public_python_module_path(p)}
    public_init_paths = discover_public_init_paths(sorted(changed_pkg_py))
    raw_cache: dict[str, tuple[str | None, str | None, str | None, str | None]] = {}

    async def _fetch_one(path: str, ref: str) -> tuple[str, str] | None:
        cached, value = disk_cache.get(owner, repo, ref, path)
        if cached:
            return value
        value = await github.get_file_at_tag(
            owner,
            repo,
            path,
            ref=ref,
            max_bytes=caps.max_bytes_per_file,
        )
        disk_cache.put(owner, repo, ref, path, value)
        return value

    async def _fetch_pair(path: str) -> tuple[str | None, str | None, str | None, str | None]:
        if path in raw_cache:
            return raw_cache[path]
        status = file_status.get(path, "modified")
        from_pair = None if status == "added" else await _fetch_one(path, comp.base_tag)
        to_pair = None if status == "removed" else await _fetch_one(path, comp.head_tag)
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
    token_hint = _github_token_hint(has_token=has_github_token)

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
                f"({github.requests_made} requests); AST diff is partial. {token_hint}"
            )
            break
        except GitHubAPIError as exc:
            if _is_rate_limit_error(exc):
                rate_limited = True
                stop_note = (
                    "GitHub API rate limit reached while fetching Python source files; "
                    f"AST diff is partial. {token_hint}"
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
                f"({github.requests_made} requests); AST diff is partial. {token_hint}"
            )
            continue
        except GitHubAPIError as exc:
            if _is_rate_limit_error(exc):
                rate_limited = True
                truncated = True
                skipped += 1
                stop_note = (
                    "GitHub API rate limit reached while fetching Python source files; "
                    f"AST diff is partial. {token_hint}"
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


def _build_symbol_line_index(
    fetched_files: Sequence[SnapshotFileContent],
) -> tuple[dict[str, str], dict[str, str]]:
    """Map public symbol names (including Class.method) to line-anchored old/new GitHub URLs."""
    from_files: dict[str, str] = {}
    to_files: dict[str, str] = {}
    from_urls: dict[str, str] = {}
    to_urls: dict[str, str] = {}
    for fc in fetched_files:
        norm = fc.path.strip().strip("/").replace("\\", "/")
        if fc.from_content is not None and fc.from_url:
            from_files[norm] = fc.from_content
            from_urls[norm] = fc.from_url
        if fc.to_content is not None and fc.to_url:
            to_files[norm] = fc.to_content
            to_urls[norm] = fc.to_url

    def _side_index(files: dict[str, str], urls: dict[str, str]) -> dict[str, str]:
        apis = {}
        for p, src in files.items():
            try:
                apis[p] = extract_module_api(src)
            except SyntaxError:
                continue
        sym_map = build_public_symbol_map(files)
        index: dict[str, str] = {}

        for pub_name, target in sym_map.symbols.items():
            api = apis.get(target.defining_path)
            base_url = urls.get(target.defining_path)
            if api is None or not base_url:
                continue
            fn = api.functions.get(target.defining_symbol)
            if fn is not None and fn.lineno:
                index[pub_name] = f"{base_url}#L{fn.lineno}"
                continue
            cls = api.classes.get(target.defining_symbol)
            if cls is not None:
                cls_lineno = getattr(cls, "lineno", None)
                if cls_lineno:
                    index[pub_name] = f"{base_url}#L{cls_lineno}"
                for meth_name, meth in cls.methods.items():
                    if getattr(meth, "lineno", None):
                        index[f"{pub_name}.{meth_name}"] = f"{base_url}#L{meth.lineno}"
        return index

    return _side_index(from_files, from_urls), _side_index(to_files, to_urls)


def _enrich_removed_param_citations(
    findings: Sequence[Finding],
    fetched_files: Sequence[SnapshotFileContent],
    *,
    line_indices: tuple[dict[str, str], dict[str, str]] | None = None,
) -> list[Finding]:
    """Ensure removed-parameter findings cite both old and new versions with line anchors."""
    if not fetched_files or not any(f.change_kind == "param_removed" for f in findings):
        return list(findings)

    old_index, new_index = (
        line_indices if line_indices is not None else _build_symbol_line_index(fetched_files)
    )
    enriched: list[Finding] = []
    for finding in findings:
        if finding.change_kind != "param_removed":
            enriched.append(finding)
            continue

        paired_urls: list[str] = []
        seen: set[str] = set()
        for sym in finding.affected_symbols:
            old_anchor = old_index.get(sym)
            new_anchor = new_index.get(sym)
            for candidate in (old_anchor, new_anchor):
                if candidate and candidate not in seen:
                    seen.add(candidate)
                    paired_urls.append(candidate)

        for existing in finding.evidence:
            if existing not in seen:
                seen.add(existing)
                paired_urls.append(existing)

        enriched.append(finding.model_copy(update={"evidence": paired_urls}))
    return enriched


def _build_symbol_sources(
    findings: Sequence[Finding],
    old_index: dict[str, str],
    new_index: dict[str, str],
) -> dict[str, list[str]]:
    """Map each affected symbol to its old and new line-anchored GitHub source URLs."""
    mapping: dict[str, list[str]] = {}
    for finding in findings:
        compare_url = next((u for u in finding.evidence if "/compare/" in u), None)
        for sym in finding.affected_symbols:
            if sym in mapping:
                continue
            urls: list[str] = []
            for candidate in (old_index.get(sym), new_index.get(sym)):
                if candidate and candidate not in urls:
                    urls.append(candidate)
            if len(urls) == 1 and compare_url and compare_url not in urls:
                urls.append(compare_url)
            if urls:
                mapping[sym] = urls
    return mapping


def resolve_hit_sources(
    result: QuickcheckResult,
    finding: Finding | None,
    symbol: str,
) -> list[str]:
    """Return old/new source URLs for the specific matched symbol, falling back to finding URLs."""
    cleaned = symbol.strip()
    if cleaned and result.symbol_sources:
        candidates = [cleaned]
        if cleaned.endswith(".__init__"):
            candidates.append(cleaned[: -len(".__init__")])
        else:
            candidates.append(f"{cleaned}.__init__")
        for key in candidates:
            urls = result.symbol_sources.get(key)
            if urls:
                return list(urls)
    if finding is not None:
        return list(finding.evidence)
    return []


async def run_quickcheck(
    package: str,
    from_version: str,
    to_version: str,
    *,
    repo_override: str | None = None,
    github_token: str | None = None,
    limits: QuickcheckLimits | None = None,
    cache_dir: Path | None = None,
    use_cache: bool = True,
    python_versions: Sequence[str] = DEFAULT_PYTHON_VERSIONS,
    pypi_http_client: httpx.AsyncClient | None = None,
    github_http_client: httpx.AsyncClient | None = None,
) -> QuickcheckResult:
    """Run deterministic PyPI metadata + static AST API quickcheck with zero DB and zero LLM."""
    started = time.perf_counter()
    has_token = bool(github_token and github_token.strip())
    resolved_limits = limits or default_quickcheck_limits(has_github_token=has_token)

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

    # When callers inject a mocked GitHub client without an explicit cache_dir, keep tests isolated.
    effective_cache_dir: Path | None = None
    if use_cache:
        if cache_dir is not None:
            effective_cache_dir = cache_dir
        elif github_http_client is None:
            effective_cache_dir = default_quickcheck_cache_dir()
    disk_cache = _GitHubFileDiskCache(effective_cache_dir)

    window = f"{from_v}..{to_v}"
    store = InMemoryIngestionStore()
    truncation_notes: list[str] = []
    extra_not_found: list[str] = []
    findings: list[Finding] = []
    rate_limited = False
    request_budget_hit = False
    ast_diff_complete = False
    incomplete_reason: str | None = None
    repo_slug: str | None = None
    from_tag: str | None = None
    to_tag: str | None = None
    compare_result: CompareResult | None = None
    fetched_files: list[SnapshotFileContent] = []
    symbol_sources: dict[str, list[str]] = {}
    tags_mapped = False

    pypi = PyPIClient(http_client=pypi_http_client)
    github = GitHubClient(
        token=github_token if has_token else None,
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

            if repo_ref is None:
                incomplete_reason = "no GitHub repository resolved from PyPI metadata"
            else:
                repo_slug = repo_ref.full_name
                store.upsert_package(pkg, repo_ref)
                try:
                    tags_key = f"{repo_ref.owner}/{repo_ref.name}:max={resolved_limits.max_tags}"
                    tags_hit, cached_tags = disk_cache.get_json("tags", tags_key, ttl_seconds=900.0)
                    if tags_hit and isinstance(cached_tags, list):
                        tag_names = [str(t) for t in cached_tags]
                    else:
                        tag_names, _tags_trunc = await github.list_tags(
                            repo_ref.owner,
                            repo_ref.name,
                            max_tags=resolved_limits.max_tags,
                        )
                        disk_cache.put_json("tags", tags_key, tag_names)
                    from_match = map_version_to_tag(pkg, from_v, tag_names)
                    to_match = map_version_to_tag(pkg, to_v, tag_names)
                    from_tag = from_match.tag
                    to_tag = to_match.tag

                    if from_tag and to_tag:
                        tags_mapped = True
                        comp_key = f"{repo_ref.owner}/{repo_ref.name}@{from_tag}...{to_tag}"
                        comp_hit, cached_comp = disk_cache.get_json("compare", comp_key)
                        if comp_hit and isinstance(cached_comp, dict):
                            comp_data = cached_comp.get("data")
                            comp_commits_trunc = bool(cached_comp.get("commits_truncated", False))
                            comp_files_trunc = bool(cached_comp.get("files_truncated", False))
                        else:
                            comp_res = await github.compare_tags(
                                repo_ref.owner,
                                repo_ref.name,
                                from_tag,
                                to_tag,
                            )
                            comp_data = comp_res.data
                            comp_commits_trunc = comp_res.commits_truncated
                            comp_files_trunc = comp_res.files_truncated
                            if comp_data is not None:
                                disk_cache.put_json(
                                    "compare",
                                    comp_key,
                                    {
                                        "data": comp_data,
                                        "commits_truncated": comp_commits_trunc,
                                        "files_truncated": comp_files_trunc,
                                    },
                                )
                        if comp_data is not None:
                            compare_result = _to_compare_model(
                                comp_data,
                                package=pkg,
                                version_window=window,
                                base_tag=from_tag,
                                head_tag=to_tag,
                                commits_truncated=comp_commits_trunc,
                                files_truncated=comp_files_trunc,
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
                                    files_trunc,
                                    files_rate_limited,
                                    files_budget_hit,
                                    file_note,
                                ) = await _fetch_bounded_py_files(
                                    case,
                                    github,
                                    caps=caps,
                                    disk_cache=disk_cache,
                                    has_github_token=has_token,
                                )
                                if files_rate_limited:
                                    rate_limited = True
                                    incomplete_reason = "GitHub API rate limit reached"
                                    extra_not_found.append(
                                        "GitHub API rate limit reached; "
                                        f"{_github_token_hint(has_token=has_token)}"
                                    )
                                if files_budget_hit:
                                    request_budget_hit = True
                                    if incomplete_reason is None:
                                        incomplete_reason = "GitHub request cap reached"
                                    if not has_token:
                                        extra_not_found.append(
                                            "Partial AST coverage due to anonymous GitHub "
                                            "request cap; set GITHUB_TOKEN for higher limits."
                                        )
                                if file_note:
                                    truncation_notes.append(file_note)
                                api_batch = diff_public_api(
                                    fetched_files,
                                    version_window=window,
                                    compare_result=compare_result,
                                )
                                line_indices = (
                                    _build_symbol_line_index(fetched_files)
                                    if fetched_files
                                    else ({}, {})
                                )
                                enriched_api = _enrich_removed_param_citations(
                                    api_batch.findings,
                                    fetched_files,
                                    line_indices=line_indices,
                                )
                                symbol_sources = _build_symbol_sources(
                                    enriched_api,
                                    line_indices[0],
                                    line_indices[1],
                                )
                                findings.extend(enriched_api)
                                if (
                                    not files_trunc
                                    and not comp_files_trunc
                                    and not files_rate_limited
                                    and not files_budget_hit
                                ):
                                    ast_diff_complete = True
                                elif incomplete_reason is None:
                                    incomplete_reason = (
                                        "GitHub compare file list was truncated"
                                        if comp_files_trunc
                                        else "file or byte cap truncated changed Python files"
                                    )
                            else:
                                incomplete_reason = "could not load compared repository state"
                        else:
                            incomplete_reason = "GitHub tag comparison returned no data"
                            extra_not_found.append(
                                f"GitHub comparison for {repo_ref.full_name} "
                                f"({from_tag}...{to_tag}) returned no data; skipped AST API diff."
                            )
                    else:
                        incomplete_reason = f"could not map {from_v} / {to_v} to GitHub tags"
                        extra_not_found.append(
                            f"Could not map versions {from_v!r} / {to_v!r} to GitHub tags in "
                            f"{repo_ref.full_name}; skipped GitHub AST API diff."
                        )
                except GitHubRequestBudgetExceeded as exc:
                    request_budget_hit = True
                    ast_diff_complete = False
                    incomplete_reason = "GitHub request cap reached"
                    truncation_notes.append(str(exc))
                    extra_not_found.append(
                        f"GitHub request budget ({resolved_limits.max_github_requests}) reached "
                        f"before completing GitHub comparison. "
                        f"{_github_token_hint(has_token=has_token)}"
                    )
                except GitHubAPIError as exc:
                    ast_diff_complete = False
                    if _is_rate_limit_error(exc):
                        rate_limited = True
                        incomplete_reason = "GitHub API rate limit reached"
                        truncation_notes.append(
                            "GitHub API rate limit exceeded; AST diff skipped or partial."
                        )
                        extra_not_found.append(
                            "GitHub API rate limit reached; "
                            f"{_github_token_hint(has_token=has_token)}"
                        )
                    else:
                        err_label = f"HTTP {exc.status_code}" if exc.status_code else "network"
                        incomplete_reason = f"GitHub API error ({err_label})"
                        truncation_notes.append(
                            f"GitHub API error ({exc.status_code or 'network'}): "
                            "AST diff skipped or partial."
                        )
                        extra_not_found.append(
                            f"Could not read GitHub data for {repo_ref.full_name}; "
                            "showing PyPI metadata diff only."
                        )
                except httpx.HTTPError:
                    ast_diff_complete = False
                    incomplete_reason = "GitHub network error"
                    truncation_notes.append("GitHub network error: AST diff skipped or partial.")
                    extra_not_found.append(
                        f"Could not reach GitHub for {repo_ref.full_name}; "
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
        github_cache_hits=disk_cache.hits,
        total_requests=pypi_reqs + gh_reqs,
        elapsed_seconds=elapsed,
        rate_limited=rate_limited,
        request_budget_hit=request_budget_hit,
        ast_diff_complete=ast_diff_complete,
        incomplete_reason=None if ast_diff_complete else incomplete_reason,
        repo=repo_slug,
        from_tag=from_tag,
        to_tag=to_tag,
        files_analyzed=len(fetched_files),
        symbol_sources=symbol_sources,
    )


def is_partial_coverage(result: QuickcheckResult) -> bool:
    """Return True whenever the GitHub AST diff did not run to completion."""
    return bool(not result.ast_diff_complete or result.rate_limited or result.request_budget_hit)


def partial_coverage_reason(result: QuickcheckResult) -> str | None:
    """Describe why AST coverage is incomplete, or None when the AST diff completed."""
    if not is_partial_coverage(result):
        return None
    if result.incomplete_reason:
        return result.incomplete_reason
    reasons: list[str] = []
    if result.rate_limited:
        reasons.append("GitHub API rate limit reached")
    if result.request_budget_hit:
        reasons.append("GitHub request cap reached")
    if reasons:
        return " and ".join(reasons)
    return "GitHub AST diff did not complete"


def partial_coverage_warning(result: QuickcheckResult) -> str | None:
    """Return a top-level warning banner whenever the GitHub AST diff did not complete."""
    reason = partial_coverage_reason(result)
    if reason is None:
        return None
    hint = (
        " Set GITHUB_TOKEN or raise --max-requests."
        if (result.rate_limited or result.request_budget_hit)
        else ""
    )
    return (
        f"WARNING: PARTIAL COVERAGE - analysis incomplete ({reason}); "
        f"GitHub AST diff did not fully run, do not treat missing findings as clean.{hint}"
    )


def render_quickcheck_markdown(result: QuickcheckResult) -> str:
    """Render a QuickcheckResult as Markdown, placing any partial-coverage warning at the top."""
    from app.report.render import render_report_markdown

    rendered = render_report_markdown(result.report)
    warning = partial_coverage_warning(result)
    if not warning:
        return rendered
    lines = rendered.splitlines()
    if lines and lines[0].startswith("#"):
        return "\n".join([lines[0], "", f"> **{warning}**", *lines[1:]])
    return f"> **{warning}**\n\n{rendered}"


def render_quickcheck_text(result: QuickcheckResult) -> str:
    """Render a QuickcheckResult as clean, readable terminal text."""
    report = result.report
    warning = partial_coverage_warning(result)
    partial = is_partial_coverage(result)
    partial_reason = partial_coverage_reason(result)
    lines: list[str] = [
        f"Upgrade Risk Quickcheck: {report.package} {report.from_version} -> {report.to_version}",
    ]
    if warning:
        lines.append(warning)
    lines.extend(
        [
            f"Verdict: {report.verdict.upper()} (signals-only)",
            f"Note: {SIGNALS_ONLY_NOT_ANALYZED_NOTE}",
        ]
    )
    if result.repo:
        tag_part = (
            f" ({result.from_tag} -> {result.to_tag})"
            if result.from_tag and result.to_tag
            else " (tags unmapped)"
        )
        lines.append(f"Repository: {result.repo}{tag_part}")
    lines.append("")

    if report.findings:
        header = (
            f"Findings ({len(report.findings)} found so far - analysis incomplete):"
            if partial
            else f"Findings ({len(report.findings)}):"
        )
        lines.append(header)
        severity_rank = {"high": 0, "medium": 1, "low": 2}
        ordered = sorted(report.findings, key=lambda f: (severity_rank.get(f.severity, 9), f.id))
        for finding in ordered:
            lines.append(
                f"  [{finding.severity.upper()}] ({finding.category}) {finding.description}"
            )
            if finding.affected_symbols:
                lines.append(f"    Symbols: {', '.join(finding.affected_symbols)}")
            max_sources = 4 if finding.change_kind == "param_removed" else 3
            for ev_url in finding.evidence[:max_sources]:
                lines.append(f"    Source: {ev_url}")
    elif partial:
        reason_detail = f" ({partial_reason})" if partial_reason else ""
        lines.append(
            f"Findings (0 found so far - analysis incomplete): "
            f"GitHub AST diff did not fully run{reason_detail}; do not treat as clean."
        )
        lines.append(
            "  Because coverage is incomplete and changelog/PR/issue text were not analyzed, "
            "verdict stays UNKNOWN."
        )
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
    cache_part = (
        f" (cache hits: {result.github_cache_hits})" if result.github_cache_hits > 0 else ""
    )
    lines.append(
        f"Requests: {result.total_requests} "
        f"(PyPI: {result.pypi_requests}, GitHub: {result.github_requests}{cache_part}) | "
        f"Files analyzed: {result.files_analyzed} | Elapsed: {result.elapsed_seconds:.2f}s"
    )
    return "\n".join(lines)
