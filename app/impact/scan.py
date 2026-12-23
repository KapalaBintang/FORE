import ast
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from packaging.requirements import Requirement

from app.impact.models import (
    IMPACT_LIMITS_NOTE,
    DependencyMatch,
    ImpactHit,
    ImpactResult,
    ImpactScanCoverage,
    ImpactScanError,
    ImpactScanLimits,
)
from app.impact.requirements import (
    check_target_dependency,
    parse_pyproject_toml_text,
    parse_requirements_txt_text,
)
from app.ingestion.exceptions import GitHubAPIError
from app.ingestion.github_client import GitHubClient
from app.ingestion.repo_resolver import parse_github_repo_url

if TYPE_CHECKING:
    from app.report.schema import Finding

SKIPPED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        ".env",
        "node_modules",
        "__pycache__",
        "build",
        "dist",
        ".eggs",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        "site-packages",
    }
)

_REMOVED_PARAM_RE = re.compile(r"Removed parameter `([A-Za-z_][A-Za-z0-9_]*)`")
_DEFAULT_PARAM_RE = re.compile(r"Default value of parameter `([A-Za-z_][A-Za-z0-9_]*)`")
_CHANGED_PARAM_RE = re.compile(r"Parameter `([A-Za-z_][A-Za-z0-9_]*)` of")
_NEW_REQ_PARAM_RE = re.compile(r"Added new required parameter `([A-Za-z_][A-Za-z0-9_]*)`")
_BACKTICK_PARAM_BEFORE_RE = re.compile(
    r"`([A-Za-z_][A-Za-z0-9_]*)`\s+(?:argument|parameter|param|kwarg|keyword\s+argument)s?\b",
    re.IGNORECASE,
)
_BACKTICK_PARAM_AFTER_RE = re.compile(
    r"\b(?:argument|parameter|param|kwarg)\s+`([A-Za-z_][A-Za-z0-9_]*)`",
    re.IGNORECASE,
)

_REMOTE_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


@dataclass(slots=True)
class _FindingTarget:
    finding_id: str
    category: str
    symbols: list[str]
    param_name: str | None = None
    param_mode: str | None = None


def _is_ignored_dir_name(name: str) -> bool:
    lower = name.lower()
    return lower in SKIPPED_DIRS or lower.endswith(".egg-info")


def _is_requirements_filename(rel_posix: str) -> bool:
    name = rel_posix.rsplit("/", 1)[-1].lower()
    if name == "pyproject.toml":
        return True
    if name == "requirements.txt":
        return True
    return name.startswith("requirements") and name.endswith(".txt")


def is_remote_scan_target(raw: str) -> bool:
    cleaned = raw.strip()
    return bool(_REMOTE_SCHEME_RE.match(cleaned)) or cleaned.startswith("git@")


def _is_remote_target(raw: str) -> bool:
    return is_remote_scan_target(raw)


def _validate_local_target(raw: str | Path) -> Path:
    text = str(raw).strip()
    if not text:
        raise ImpactScanError("Scan target path must not be empty.")
    path = Path(text)
    if os.path.islink(path) or path.is_symlink():
        raise ImpactScanError("Symlink scan targets are not allowed.")
    resolved = path.resolve()
    if not resolved.exists():
        raise ImpactScanError(f"Scan target does not exist: {resolved.name}")
    return resolved


def _extract_finding_targets(findings: "Sequence[Finding]") -> list[_FindingTarget]:
    targets: list[_FindingTarget] = []
    for finding in findings:
        symbols = [s.strip() for s in finding.affected_symbols if s.strip()]
        if not symbols:
            continue
        desc = finding.description
        param_name: str | None = None
        param_mode: str | None = None
        if finding.parameter_name:
            param_name = finding.parameter_name.strip()
            kind = (finding.change_kind or "").strip().lower()
            if kind == "param_removed":
                param_mode = "removed"
            elif kind == "param_default":
                param_mode = "default"
            elif kind == "param_new_required":
                param_mode = "new_required"
            else:
                param_mode = "changed"
        elif (finding.change_kind or "").strip().lower() == "vararg_removed":
            param_mode = "vararg"
        elif (finding.change_kind or "").strip().lower() == "varkw_removed":
            param_mode = "varkw"
        elif m := _REMOVED_PARAM_RE.search(desc):
            param_name = m.group(1)
            param_mode = "removed"
        elif m := _DEFAULT_PARAM_RE.search(desc):
            param_name = m.group(1)
            param_mode = "default"
        elif m := _CHANGED_PARAM_RE.search(desc):
            param_name = m.group(1)
            param_mode = "changed"
        elif m := _NEW_REQ_PARAM_RE.search(desc):
            param_name = m.group(1)
            param_mode = "new_required"
        elif (m := _BACKTICK_PARAM_BEFORE_RE.search(desc)) or (
            m := _BACKTICK_PARAM_AFTER_RE.search(desc)
        ):
            param_name = m.group(1)
            param_mode = "removed" if "remov" in desc.lower() else "changed"
        elif "(*args)" in desc:
            param_mode = "vararg"
        elif "(**kwargs)" in desc:
            param_mode = "varkw"

        targets.append(
            _FindingTarget(
                finding_id=finding.id,
                category=finding.category,
                symbols=symbols,
                param_name=param_name,
                param_mode=param_mode,
            )
        )
    return targets


def _resolve_expr(
    node: ast.AST,
    *,
    module_aliases: dict[str, str],
    symbol_aliases: dict[str, str],
    instance_types: dict[str, str],
    depth: int = 0,
) -> str | None:
    if depth > 8:
        return None
    if isinstance(node, ast.Name):
        if node.id in symbol_aliases:
            return symbol_aliases[node.id]
        if node.id in module_aliases:
            return module_aliases[node.id]
        return None
    if isinstance(node, ast.Attribute):
        if isinstance(node.value, ast.Name) and node.value.id in instance_types:
            return f"{instance_types[node.value.id]}.{node.attr}"
        base = _resolve_expr(
            node.value,
            module_aliases=module_aliases,
            symbol_aliases=symbol_aliases,
            instance_types=instance_types,
            depth=depth + 1,
        )
        if base:
            return f"{base}.{node.attr}"
    return None


def scan_python_source(
    source: str,
    *,
    rel_path: str,
    targets: Sequence[_FindingTarget],
) -> tuple[list[ImpactHit], list[ImpactHit], list[ImpactHit], set[str]]:
    """Scan one Python module via ast; return (affects, symbol_only, manual, matched_ids)."""
    tree = ast.parse(source)
    if not targets:
        return [], [], [], set()

    module_aliases: dict[str, str] = {}
    symbol_aliases: dict[str, str] = {}
    instance_types: dict[str, str] = {}
    affects_hits: list[ImpactHit] = []
    symbol_hits: list[ImpactHit] = []
    manual_hits: list[ImpactHit] = []
    matched_finding_ids: set[str] = set()
    seen_affects: set[tuple[str, str, int, str]] = set()
    seen_symbol: set[tuple[str, str, int, str]] = set()
    seen_manual: set[tuple[str, str, int, str]] = set()
    # Import-only candidates keyed by (rel_path, symbol): (first_finding_id, first_line).
    import_only_candidates: dict[tuple[str, str], tuple[str, int]] = {}
    non_import_symbols: set[str] = set()

    def _is_arg_specific(target: _FindingTarget) -> bool:
        return bool(target.param_name and target.param_mode in ("removed", "default", "changed"))

    def _record_affect(finding_id: str, line: int, symbol: str, reason: str) -> None:
        matched_finding_ids.add(finding_id)
        non_import_symbols.add(symbol)
        key = (finding_id, rel_path, line, symbol)
        if key in seen_affects:
            return
        seen_affects.add(key)
        affects_hits.append(
            ImpactHit(
                finding_id=finding_id,
                file_path=rel_path,
                line=max(1, line),
                symbol=symbol,
                reason=reason,
            )
        )

    def _record_symbol(finding_id: str, line: int, symbol: str, reason: str) -> None:
        matched_finding_ids.add(finding_id)
        non_import_symbols.add(symbol)
        key = (finding_id, rel_path, line, symbol)
        if key in seen_symbol:
            return
        seen_symbol.add(key)
        symbol_hits.append(
            ImpactHit(
                finding_id=finding_id,
                file_path=rel_path,
                line=max(1, line),
                symbol=symbol,
                reason=reason,
            )
        )

    def _record_manual(finding_id: str, line: int, symbol: str, reason: str) -> None:
        matched_finding_ids.add(finding_id)
        key = (finding_id, rel_path, line, symbol)
        if key in seen_manual:
            return
        seen_manual.add(key)
        manual_hits.append(
            ImpactHit(
                finding_id=finding_id,
                file_path=rel_path,
                line=max(1, line),
                symbol=symbol,
                reason=reason,
            )
        )

    # Pass 1: collect imports, simple module-local aliases, and simple instance bindings.
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".", 1)[0]
                if alias.asname:
                    module_aliases[bound] = alias.name
                else:
                    module_aliases[bound] = bound
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for alias in node.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name
                full_name = f"{node.module}.{alias.name}"
                symbol_aliases[bound] = full_name
                lineno = max(1, getattr(node, "lineno", 1))
                for target in targets:
                    if full_name not in target.symbols:
                        continue
                    if _is_arg_specific(target):
                        continue
                    matched_finding_ids.add(target.finding_id)
                    imp_key = (rel_path, full_name)
                    if imp_key not in import_only_candidates:
                        import_only_candidates[imp_key] = (target.finding_id, lineno)

    # Resolve simple chained local aliases (`Alias = Client`, `Alias = hx.Client`, `c = Client()`).
    for _ in range(3):
        changed = False
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign) or len(node.targets) != 1:
                continue
            lhs = node.targets[0]
            if not isinstance(lhs, ast.Name):
                continue
            if isinstance(node.value, (ast.Name, ast.Attribute)):
                resolved = _resolve_expr(
                    node.value,
                    module_aliases=module_aliases,
                    symbol_aliases=symbol_aliases,
                    instance_types=instance_types,
                )
                if resolved and symbol_aliases.get(lhs.id) != resolved:
                    symbol_aliases[lhs.id] = resolved
                    changed = True
            elif isinstance(node.value, ast.Call):
                callee = _resolve_expr(
                    node.value.func,
                    module_aliases=module_aliases,
                    symbol_aliases=symbol_aliases,
                    instance_types=instance_types,
                )
                if callee and instance_types.get(lhs.id) != callee:
                    instance_types[lhs.id] = callee
                    changed = True
        if not changed:
            break

    # Track nodes already matched as Call.func or ClassDef.bases to avoid duplicate hits.
    call_func_ids: set[int] = set()
    class_base_ids: set[int] = set()

    # Pass 2: inspect subclassing, calls (including keyword arguments), and attribute references.
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for base in node.bases:
                class_base_ids.add(id(base))
                resolved_base = _resolve_expr(
                    base,
                    module_aliases=module_aliases,
                    symbol_aliases=symbol_aliases,
                    instance_types=instance_types,
                )
                if not resolved_base:
                    continue
                for target in targets:
                    for sym in target.symbols:
                        if sym == resolved_base or sym.startswith(f"{resolved_base}."):
                            _record_manual(
                                target.finding_id,
                                getattr(node, "lineno", 1),
                                sym,
                                "subclasses affected class",
                            )

        elif isinstance(node, ast.Call):
            call_func_ids.add(id(node.func))
            callee = _resolve_expr(
                node.func,
                module_aliases=module_aliases,
                symbol_aliases=symbol_aliases,
                instance_types=instance_types,
            )
            if not callee:
                continue
            candidates = {callee, f"{callee}.__init__"}
            kw_names = {kw.arg for kw in node.keywords if kw.arg is not None}
            has_kw_unpack = any(kw.arg is None for kw in node.keywords)
            lineno = getattr(node, "lineno", 1)

            for target in targets:
                matched_sym = next((s for s in target.symbols if s in candidates), None)
                if matched_sym is None:
                    continue
                if _is_arg_specific(target):
                    if target.param_name in kw_names:
                        _record_affect(
                            target.finding_id,
                            lineno,
                            matched_sym,
                            f"call passes affected keyword argument '{target.param_name}'",
                        )
                    elif has_kw_unpack:
                        _record_manual(
                            target.finding_id,
                            lineno,
                            matched_sym,
                            (
                                f"call uses **kwargs with affected symbol "
                                f"(check '{target.param_name}')"
                            ),
                        )
                else:
                    _record_symbol(
                        target.finding_id,
                        lineno,
                        matched_sym,
                        "calls affected symbol",
                    )

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and id(node) not in call_func_ids:
            if id(node) in class_base_ids:
                continue
            resolved = _resolve_expr(
                node,
                module_aliases=module_aliases,
                symbol_aliases=symbol_aliases,
                instance_types=instance_types,
            )
            if not resolved:
                continue
            for target in targets:
                if resolved not in target.symbols:
                    continue
                if _is_arg_specific(target):
                    continue
                _record_symbol(
                    target.finding_id,
                    getattr(node, "lineno", 1),
                    resolved,
                    "references affected symbol",
                )

    # Emit import-only hits at most once per (file_path, symbol) when no call/reference occurred.
    for (_, sym), (fid, lineno) in sorted(import_only_candidates.items()):
        if sym in non_import_symbols:
            continue
        symbol_hits.append(
            ImpactHit(
                finding_id=fid,
                file_path=rel_path,
                line=lineno,
                symbol=sym,
                reason="imported affected symbol",
            )
        )

    return affects_hits, symbol_hits, manual_hits, matched_finding_ids


def _bump_skip(coverage: ImpactScanCoverage, reason: str) -> None:
    coverage.files_skipped += 1
    coverage.skipped_reasons[reason] = coverage.skipped_reasons.get(reason, 0) + 1


def _finalize_impact_result(
    *,
    target_label: str,
    dependency: DependencyMatch | None,
    hits: list[ImpactHit],
    symbol_hits: list[ImpactHit],
    manual_hits: list[ImpactHit],
    matched_finding_ids: set[str],
    findings: "Sequence[Finding]",
    coverage: ImpactScanCoverage,
) -> ImpactResult:
    ordered_hits = sorted(
        hits,
        key=lambda h: (h.finding_id, h.file_path, h.line, h.symbol),
    )
    ordered_symbol = sorted(
        symbol_hits,
        key=lambda h: (h.finding_id, h.file_path, h.line, h.symbol),
    )
    ordered_manual = sorted(
        manual_hits,
        key=lambda h: (h.finding_id, h.file_path, h.line, h.symbol),
    )
    seen_ids = (
        {h.finding_id for h in ordered_hits}
        | {h.finding_id for h in ordered_symbol}
        | {h.finding_id for h in ordered_manual}
        | set(matched_finding_ids)
    )
    no_usage = [f.id for f in findings if f.id not in seen_ids]

    incomplete_reasons: list[str] = list(coverage.incomplete_reasons)
    if coverage.capped:
        reason = coverage.cap_reason or "scan hit configured limits"
        if reason not in incomplete_reasons:
            incomplete_reasons.append(reason)
    if syn_count := coverage.skipped_reasons.get("syntax_error", 0):
        incomplete_reasons.append(f"{syn_count} Python file(s) skipped due to SyntaxError")
    if fetch_count := coverage.skipped_reasons.get("fetch_failed", 0):
        incomplete_reasons.append(f"{fetch_count} remote file(s) failed to fetch")
    if unavail_count := coverage.skipped_reasons.get("unavailable", 0):
        incomplete_reasons.append(f"{unavail_count} remote file(s) unavailable")

    coverage.incomplete = bool(incomplete_reasons)
    coverage.incomplete_reasons = incomplete_reasons
    no_usage_incomplete_note: str | None = None
    if coverage.incomplete:
        joined = "; ".join(incomplete_reasons)
        no_usage_incomplete_note = (
            f"Scan was incomplete ({joined}); 'found in the release, no usage found' "
            "is incomplete and may miss usages in skipped files."
        )

    return ImpactResult(
        target=target_label,
        dependency=dependency,
        affects_project=ordered_hits,
        uses_affected_symbol=ordered_symbol,
        check_manually=ordered_manual,
        no_usage_found=no_usage,
        no_usage_incomplete_note=no_usage_incomplete_note,
        limits_note=IMPACT_LIMITS_NOTE,
        coverage=coverage,
    )


def scan_local_project(
    target_path: str | Path,
    *,
    package: str,
    to_version: str,
    findings: "Sequence[Finding]",
    requirements_path: str | Path | None = None,
    limits: ImpactScanLimits | None = None,
) -> ImpactResult:
    """Deterministically scan a local requirements file and/or Python project directory."""
    resolved_limits = limits or ImpactScanLimits()
    root_path = _validate_local_target(target_path)
    root_resolved = root_path.resolve()
    coverage = ImpactScanCoverage()
    targets = _extract_finding_targets(findings)

    reqs_merged: dict[str, Requirement] = {}
    req_source: str | None = None

    def _merge_req_file(path: Path, rel_label: str) -> None:
        nonlocal req_source
        size = path.stat().st_size
        if size > resolved_limits.max_bytes_per_file:
            _bump_skip(coverage, "req_too_large")
            return
        text = path.read_text(encoding="utf-8", errors="replace")
        parsed = (
            parse_pyproject_toml_text(text)
            if path.name.lower() == "pyproject.toml"
            else parse_requirements_txt_text(text)
        )
        for k, v in parsed.items():
            if k not in reqs_merged:
                reqs_merged[k] = v
                if req_source is None:
                    req_source = rel_label
        if req_source is None and parsed:
            req_source = rel_label

    if requirements_path is not None:
        req_file = _validate_local_target(requirements_path)
        if not req_file.is_file():
            raise ImpactScanError("Requirements target must be a file.")
        _merge_req_file(req_file, req_file.name)

    hits: list[ImpactHit] = []
    symbol_hits: list[ImpactHit] = []
    manual_hits: list[ImpactHit] = []
    matched_finding_ids: set[str] = set()

    if root_path.is_file():
        if _is_requirements_filename(root_path.name):
            _merge_req_file(root_path, root_path.name)
        elif root_path.suffix.lower() == ".py":
            size = root_path.stat().st_size
            if size > resolved_limits.max_bytes_per_file:
                coverage.capped = True
                coverage.cap_reason = (
                    f"file exceeds max_bytes_per_file ({resolved_limits.max_bytes_per_file})"
                )
                _bump_skip(coverage, "too_large")
            else:
                text = root_path.read_text(encoding="utf-8", errors="replace")
                try:
                    file_hits, file_sym, file_manual, file_ids = scan_python_source(
                        text, rel_path=root_path.name, targets=targets
                    )
                except SyntaxError:
                    # Never log SyntaxError.text (contains user source line).
                    _bump_skip(coverage, "syntax_error")
                else:
                    coverage.files_scanned = 1
                    coverage.bytes_scanned = len(text.encode("utf-8"))
                    hits.extend(file_hits)
                    symbol_hits.extend(file_sym)
                    manual_hits.extend(file_manual)
                    matched_finding_ids.update(file_ids)
        else:
            _bump_skip(coverage, "non_py")

        dependency = (
            check_target_dependency(
                reqs_merged,
                package=package,
                to_version=to_version,
                source_file=req_source,
            )
            if req_source is not None
            else None
        )
        return _finalize_impact_result(
            target_label=root_path.name,
            dependency=dependency,
            hits=hits,
            symbol_hits=symbol_hits,
            manual_hits=manual_hits,
            matched_finding_ids=matched_finding_ids,
            findings=findings,
            coverage=coverage,
        )

    # Walk local directory deterministically without following symlinks.
    for dirpath, dirnames, filenames in os.walk(root_resolved, followlinks=False):
        dirnames.sort()
        filenames.sort()
        kept_dirs: list[str] = []
        for dname in dirnames:
            dpath = Path(dirpath) / dname
            if dpath.is_symlink():
                _bump_skip(coverage, "symlink")
                continue
            if _is_ignored_dir_name(dname):
                _bump_skip(coverage, "ignored_dir")
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in filenames:
            fpath = Path(dirpath) / fname
            if fpath.is_symlink():
                _bump_skip(coverage, "symlink")
                continue
            try:
                rel_posix = fpath.resolve().relative_to(root_resolved).as_posix()
            except ValueError:
                _bump_skip(coverage, "outside_root")
                continue

            if _is_requirements_filename(rel_posix):
                _merge_req_file(fpath, rel_posix)
                continue

            if not fname.lower().endswith(".py"):
                _bump_skip(coverage, "non_py")
                continue

            if coverage.files_scanned >= resolved_limits.max_files:
                coverage.capped = True
                coverage.cap_reason = f"reached max_files={resolved_limits.max_files}"
                _bump_skip(coverage, "max_files")
                continue

            file_size = fpath.stat().st_size
            if file_size > resolved_limits.max_bytes_per_file:
                coverage.capped = True
                coverage.cap_reason = (
                    "skipped file exceeding max_bytes_per_file="
                    f"{resolved_limits.max_bytes_per_file}"
                )
                _bump_skip(coverage, "too_large")
                continue

            if coverage.bytes_scanned + file_size > resolved_limits.max_total_bytes:
                coverage.capped = True
                coverage.cap_reason = f"reached max_total_bytes={resolved_limits.max_total_bytes}"
                _bump_skip(coverage, "max_total_bytes")
                continue

            text = fpath.read_text(encoding="utf-8", errors="replace")
            try:
                file_hits, file_sym, file_manual, file_ids = scan_python_source(
                    text, rel_path=rel_posix, targets=targets
                )
            except SyntaxError:
                # Never log SyntaxError.text (contains user source line).
                _bump_skip(coverage, "syntax_error")
            else:
                coverage.files_scanned += 1
                coverage.bytes_scanned += len(text.encode("utf-8"))
                hits.extend(file_hits)
                symbol_hits.extend(file_sym)
                manual_hits.extend(file_manual)
                matched_finding_ids.update(file_ids)

    dependency = (
        check_target_dependency(
            reqs_merged,
            package=package,
            to_version=to_version,
            source_file=req_source,
        )
        if req_source is not None
        else None
    )
    return _finalize_impact_result(
        target_label=root_path.name,
        dependency=dependency,
        hits=hits,
        symbol_hits=symbol_hits,
        manual_hits=manual_hits,
        matched_finding_ids=matched_finding_ids,
        findings=findings,
        coverage=coverage,
    )


async def scan_github_repo(
    repo_url: str,
    *,
    package: str,
    to_version: str,
    findings: "Sequence[Finding]",
    github: GitHubClient,
    limits: ImpactScanLimits | None = None,
) -> ImpactResult:
    """Scan an allowlisted public GitHub repo via GitHubClient under strict file/byte caps."""
    parsed = parse_github_repo_url(repo_url)
    if parsed is None:
        raise ImpactScanError(
            "Only allowlisted public GitHub repository URLs (https://github.com/owner/repo) "
            "may be scanned remotely."
        )
    owner, repo = parsed
    resolved_limits = limits or ImpactScanLimits()
    coverage = ImpactScanCoverage()
    targets = _extract_finding_targets(findings)

    default_branch = await github.get_default_branch(owner, repo)
    tree_entries, tree_truncated = await github.get_repo_tree(owner, repo, ref=default_branch)
    if tree_truncated:
        coverage.capped = True
        coverage.cap_reason = "GitHub repository tree truncated at entry cap"

    reqs_merged: dict[str, Requirement] = {}
    req_source: str | None = None
    hits: list[ImpactHit] = []
    symbol_hits: list[ImpactHit] = []
    manual_hits: list[ImpactHit] = []
    matched_finding_ids: set[str] = set()

    for entry in sorted(tree_entries, key=lambda e: str(e.get("path", ""))):
        if entry.get("type") != "blob":
            continue
        rel_posix = str(entry.get("path", "")).strip().strip("/")
        if not rel_posix or ".." in rel_posix.split("/"):
            _bump_skip(coverage, "invalid_path")
            continue
        parts = rel_posix.split("/")
        if any(_is_ignored_dir_name(p) for p in parts[:-1]):
            _bump_skip(coverage, "ignored_dir")
            continue

        entry_size = int(entry.get("size") or 0)

        if _is_requirements_filename(rel_posix):
            if entry_size > resolved_limits.max_bytes_per_file:
                _bump_skip(coverage, "req_too_large")
                continue
            try:
                fetched = await github.get_file_at_tag(
                    owner,
                    repo,
                    rel_posix,
                    ref=default_branch,
                    max_bytes=resolved_limits.max_bytes_per_file,
                )
            except GitHubAPIError:
                _bump_skip(coverage, "fetch_failed")
                continue
            if fetched is None:
                _bump_skip(coverage, "unavailable")
                continue
            text, _ = fetched
            parsed_reqs = (
                parse_pyproject_toml_text(text)
                if parts[-1].lower() == "pyproject.toml"
                else parse_requirements_txt_text(text)
            )
            for k, v in parsed_reqs.items():
                if k not in reqs_merged:
                    reqs_merged[k] = v
            if req_source is None and parsed_reqs:
                req_source = rel_posix
            continue

        if not rel_posix.lower().endswith(".py"):
            _bump_skip(coverage, "non_py")
            continue

        if coverage.files_scanned >= resolved_limits.max_files:
            coverage.capped = True
            coverage.cap_reason = f"reached max_files={resolved_limits.max_files}"
            _bump_skip(coverage, "max_files")
            continue

        if entry_size > resolved_limits.max_bytes_per_file:
            coverage.capped = True
            coverage.cap_reason = (
                f"skipped file exceeding max_bytes_per_file={resolved_limits.max_bytes_per_file}"
            )
            _bump_skip(coverage, "too_large")
            continue

        if coverage.bytes_scanned + entry_size > resolved_limits.max_total_bytes:
            coverage.capped = True
            coverage.cap_reason = f"reached max_total_bytes={resolved_limits.max_total_bytes}"
            _bump_skip(coverage, "max_total_bytes")
            continue

        try:
            fetched = await github.get_file_at_tag(
                owner,
                repo,
                rel_posix,
                ref=default_branch,
                max_bytes=resolved_limits.max_bytes_per_file,
            )
        except GitHubAPIError:
            _bump_skip(coverage, "fetch_failed")
            continue
        if fetched is None:
            _bump_skip(coverage, "unavailable")
            continue
        text, _ = fetched
        try:
            file_hits, file_sym, file_manual, file_ids = scan_python_source(
                text, rel_path=rel_posix, targets=targets
            )
        except SyntaxError:
            _bump_skip(coverage, "syntax_error")
        else:
            coverage.files_scanned += 1
            coverage.bytes_scanned += len(text.encode("utf-8"))
            hits.extend(file_hits)
            symbol_hits.extend(file_sym)
            manual_hits.extend(file_manual)
            matched_finding_ids.update(file_ids)

    dependency = (
        check_target_dependency(
            reqs_merged,
            package=package,
            to_version=to_version,
            source_file=req_source,
        )
        if req_source is not None
        else None
    )
    return _finalize_impact_result(
        target_label=f"github:{owner}/{repo}",
        dependency=dependency,
        hits=hits,
        symbol_hits=symbol_hits,
        manual_hits=manual_hits,
        matched_finding_ids=matched_finding_ids,
        findings=findings,
        coverage=coverage,
    )


async def scan_impact(
    target: str,
    *,
    package: str,
    to_version: str,
    findings: "Sequence[Finding]",
    requirements_path: str | Path | None = None,
    github: GitHubClient | None = None,
    limits: ImpactScanLimits | None = None,
) -> ImpactResult:
    """Scan a local project/requirements path or allowlisted public GitHub repo URL."""
    cleaned = target.strip()
    if _is_remote_target(cleaned):
        if parse_github_repo_url(cleaned) is None:
            raise ImpactScanError(
                "Only allowlisted public GitHub repository URLs (https://github.com/owner/repo) "
                "may be scanned remotely."
            )
        if github is None:
            async with GitHubClient() as client:
                return await scan_github_repo(
                    cleaned,
                    package=package,
                    to_version=to_version,
                    findings=findings,
                    github=client,
                    limits=limits,
                )
        return await scan_github_repo(
            cleaned,
            package=package,
            to_version=to_version,
            findings=findings,
            github=github,
            limits=limits,
        )

    return scan_local_project(
        cleaned,
        package=package,
        to_version=to_version,
        findings=findings,
        requirements_path=requirements_path,
        limits=limits,
    )
