"""Local project upgrade risk scanner combining quickcheck signals with local AST impact scan."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Literal

import httpx
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from pydantic import BaseModel, Field

from app.impact.models import IMPACT_LIMITS_NOTE, ImpactResult
from app.impact.requirements import _extract_pinned_version, parse_requirements_file
from app.impact.scan import scan_impact
from app.ingestion.exceptions import IngestionError, InvalidInputError
from app.ingestion.pypi_client import PyPIClient
from app.quickcheck import (
    DEFAULT_PYTHON_VERSIONS,
    QuickcheckLimits,
    QuickcheckResult,
    default_quickcheck_limits,
    is_partial_coverage,
    partial_coverage_reason,
    resolve_hit_sources,
    run_quickcheck,
)
from app.report.signals_only import SIGNALS_ONLY_NOT_ANALYZED_NOTE

PackageScanStatus = Literal["checked", "unpinned", "unresolvable", "up_to_date", "error"]


class PackageScanEntry(BaseModel):
    package: str
    source_file: str | None = None
    specifier: str | None = None
    from_version: str | None = None
    to_version: str | None = None
    to_version_source: Literal["explicit", "pypi_latest"] | None = None
    status: PackageScanStatus
    note: str | None = None
    quickcheck: QuickcheckResult | None = None
    impact: ImpactResult | None = None


class ProjectScanResult(BaseModel):
    project_path: str
    requirements_sources: list[str] = Field(default_factory=list)
    max_packages: int = Field(default=5, ge=1)
    packages: list[PackageScanEntry] = Field(default_factory=list)
    skipped_packages: list[str] = Field(default_factory=list)
    limits_note: str = IMPACT_LIMITS_NOTE
    not_analyzed_note: str = SIGNALS_ONLY_NOT_ANALYZED_NOTE


def parse_target_spec(raw: str) -> tuple[str, str]:
    """Parse a strict PACKAGE==VERSION specification without guessing."""
    cleaned = raw.strip()
    if not cleaned:
        raise InvalidInputError(
            "Empty --to specification; expected PACKAGE==VERSION (e.g. httpx==0.28.0)."
        )
    try:
        req = Requirement(cleaned)
    except InvalidRequirement as exc:
        raise InvalidInputError(
            f"Invalid --to specification {raw!r}; expected PACKAGE==VERSION (e.g. httpx==0.28.0)."
        ) from exc
    pinned = _extract_pinned_version(req.specifier)
    if pinned is None:
        raise InvalidInputError(
            f"--to specification {raw!r} must pin an exact target version with '==' "
            "(e.g. httpx==0.28.0)."
        )
    return canonicalize_name(req.name), pinned


def _load_project_dependencies(
    project_path: Path,
    requirements_file: Path | None,
) -> tuple[dict[str, tuple[Requirement, str]], list[str]]:
    """Load requirements from an explicit file or project requirements.txt + pyproject.toml."""
    deps: dict[str, tuple[Requirement, str]] = {}
    sources: list[str] = []

    if requirements_file is not None:
        if not requirements_file.is_file():
            raise InvalidInputError(f"Requirements file not found: {requirements_file}")
        label = requirements_file.name
        sources.append(label)
        for pkg, req in parse_requirements_file(requirements_file).items():
            deps[pkg] = (req, label)
        return deps, sources

    for candidate_name in ("requirements.txt", "pyproject.toml"):
        candidate = project_path / candidate_name
        if not candidate.is_file():
            continue
        sources.append(candidate_name)
        for pkg, req in parse_requirements_file(candidate).items():
            existing = deps.get(pkg)
            if existing is None or (
                _extract_pinned_version(existing[0].specifier) is None
                and _extract_pinned_version(req.specifier) is not None
            ):
                deps[pkg] = (req, candidate_name)
    return deps, sources


async def run_project_scan(
    project_path: Path,
    *,
    to_specs: Sequence[str] = (),
    requirements_file: Path | None = None,
    max_packages: int = 5,
    github_token: str | None = None,
    limits: QuickcheckLimits | None = None,
    cache_dir: Path | None = None,
    use_cache: bool = True,
    python_versions: Sequence[str] = DEFAULT_PYTHON_VERSIONS,
    pypi_http_client: httpx.AsyncClient | None = None,
    github_http_client: httpx.AsyncClient | None = None,
) -> ProjectScanResult:
    """Scan local project dependencies and Python source without uploading any user code."""
    resolved_path = project_path.resolve()
    if not resolved_path.is_dir():
        raise InvalidInputError(f"Scan target directory does not exist: {project_path}")
    if max_packages < 1:
        raise InvalidInputError("max_packages must be >= 1.")

    deps, sources = _load_project_dependencies(resolved_path, requirements_file)
    has_token = bool(github_token and github_token.strip())
    resolved_limits = limits or default_quickcheck_limits(has_github_token=has_token)

    entries: list[PackageScanEntry] = []
    skipped_packages: list[str] = []
    checked_count = 0

    async def _check_one(
        pkg: str,
        from_ver: str,
        to_ver: str,
        *,
        source_file: str | None,
        specifier: str | None,
        to_version_source: Literal["explicit", "pypi_latest"],
    ) -> PackageScanEntry:
        if from_ver == to_ver:
            suffix = " (latest on PyPI)" if to_version_source == "pypi_latest" else ""
            return PackageScanEntry(
                package=pkg,
                source_file=source_file,
                specifier=specifier,
                from_version=from_ver,
                to_version=to_ver,
                to_version_source=to_version_source,
                status="up_to_date",
                note=f"Already pinned at target version {to_ver}{suffix}.",
            )
        try:
            qc = await run_quickcheck(
                pkg,
                from_ver,
                to_ver,
                github_token=github_token,
                limits=resolved_limits,
                cache_dir=cache_dir,
                use_cache=use_cache,
                python_versions=python_versions,
                pypi_http_client=pypi_http_client,
                github_http_client=github_http_client,
            )
        except IngestionError as exc:
            return PackageScanEntry(
                package=pkg,
                source_file=source_file,
                specifier=specifier,
                from_version=from_ver,
                to_version=to_ver,
                to_version_source=to_version_source,
                status="error",
                note=str(exc),
            )

        # Strictly local static AST scan: user source files NEVER leave this machine.
        impact = await scan_impact(
            str(resolved_path),
            package=pkg,
            to_version=to_ver,
            findings=qc.report.findings,
        )
        return PackageScanEntry(
            package=pkg,
            source_file=source_file,
            specifier=specifier,
            from_version=from_ver,
            to_version=to_ver,
            to_version_source=to_version_source,
            status="checked",
            quickcheck=qc,
            impact=impact,
        )

    if to_specs:
        parsed_targets = [parse_target_spec(spec) for spec in to_specs]
        for pkg, to_ver in parsed_targets:
            found = deps.get(pkg)
            if found is None:
                entries.append(
                    PackageScanEntry(
                        package=pkg,
                        to_version=to_ver,
                        status="unresolvable",
                        note=(
                            f"Package '{pkg}' was not found in "
                            f"{', '.join(sources) or 'project dependency files'}; "
                            "cannot determine FROM version without guessing."
                        ),
                    )
                )
                continue

            req, src_file = found
            spec_str = str(req.specifier) or None
            from_ver = _extract_pinned_version(req.specifier)
            if from_ver is None:
                entries.append(
                    PackageScanEntry(
                        package=pkg,
                        source_file=src_file,
                        specifier=spec_str,
                        to_version=to_ver,
                        status="unpinned",
                        note=(
                            f"Dependency '{pkg}{spec_str or ''}' in {src_file} is unpinned; "
                            "cannot determine FROM version without guessing."
                        ),
                    )
                )
                continue

            if checked_count >= max_packages:
                skipped_packages.append(pkg)
                continue
            checked_count += 1
            entries.append(
                await _check_one(
                    pkg,
                    from_ver,
                    to_ver,
                    source_file=src_file,
                    specifier=spec_str,
                    to_version_source="explicit",
                )
            )
    else:
        if not deps:
            raise InvalidInputError(
                f"No dependencies found in {requirements_file or resolved_path}. "
                "Add requirements.txt / pyproject.toml or pass --requirements FILE."
            )
        async with PyPIClient(http_client=pypi_http_client) as pypi:
            for pkg, (req, src_file) in deps.items():
                spec_str = str(req.specifier) or None
                from_ver = _extract_pinned_version(req.specifier)
                if from_ver is None:
                    entries.append(
                        PackageScanEntry(
                            package=pkg,
                            source_file=src_file,
                            specifier=spec_str,
                            status="unpinned",
                            note=(
                                f"Dependency '{pkg}{spec_str or ''}' in {src_file} is unpinned; "
                                "refusing to guess FROM version."
                            ),
                        )
                    )
                    continue

                if checked_count >= max_packages:
                    skipped_packages.append(pkg)
                    continue
                checked_count += 1

                try:
                    meta = await pypi.fetch_package_metadata(pkg)
                    latest_ver = str((meta.get("info") or {}).get("version") or "").strip()
                except IngestionError as exc:
                    entries.append(
                        PackageScanEntry(
                            package=pkg,
                            source_file=src_file,
                            specifier=spec_str,
                            from_version=from_ver,
                            status="unresolvable",
                            note=f"Could not resolve latest PyPI version: {exc}",
                        )
                    )
                    continue

                if not latest_ver:
                    entries.append(
                        PackageScanEntry(
                            package=pkg,
                            source_file=src_file,
                            specifier=spec_str,
                            from_version=from_ver,
                            status="unresolvable",
                            note="PyPI metadata did not include a latest version; not guessing.",
                        )
                    )
                    continue

                entries.append(
                    await _check_one(
                        pkg,
                        from_ver,
                        latest_ver,
                        source_file=src_file,
                        specifier=spec_str,
                        to_version_source="pypi_latest",
                    )
                )

    return ProjectScanResult(
        project_path=str(resolved_path),
        requirements_sources=sources,
        max_packages=max_packages,
        packages=entries,
        skipped_packages=skipped_packages,
    )


def scan_partial_coverage_warning(result: ProjectScanResult) -> str | None:
    """Return a top-level warning banner when any scanned package's AST diff did not complete."""
    partial_pkgs: list[str] = []
    reasons: list[str] = []
    needs_token_hint = False
    for entry in result.packages:
        if entry.quickcheck is not None and is_partial_coverage(entry.quickcheck):
            partial_pkgs.append(entry.package)
            if entry.quickcheck.rate_limited or entry.quickcheck.request_budget_hit:
                needs_token_hint = True
            reason = partial_coverage_reason(entry.quickcheck)
            if reason and reason not in reasons:
                reasons.append(reason)
    if not partial_pkgs:
        return None
    reason_str = "; ".join(reasons) or "GitHub AST diff did not complete"
    pkg_str = ", ".join(partial_pkgs)
    hint = " Set GITHUB_TOKEN or raise --max-requests." if needs_token_hint else ""
    return (
        f"WARNING: PARTIAL COVERAGE - analysis incomplete ({reason_str} for {pkg_str}); "
        f"0 affected code lines does NOT mean clean.{hint}"
    )


def render_scan_text(result: ProjectScanResult) -> str:
    """Render ProjectScanResult as clear terminal text separating affected lines vs no usage."""
    top_warning = scan_partial_coverage_warning(result)
    lines: list[str] = [
        f"Upgrade Risk Scan: {result.project_path}",
    ]
    if top_warning:
        lines.append(top_warning)
    lines.extend(
        [
            f"Dependency files: {', '.join(result.requirements_sources) or 'none'} "
            f"(package cap: {result.max_packages})",
            f"Note: {result.not_analyzed_note}",
            f"Static analysis limit: {result.limits_note}",
            "",
        ]
    )

    for entry in result.packages:
        if entry.status != "checked" or entry.quickcheck is None or entry.impact is None:
            ver_part = f" ({entry.from_version or '?'} -> {entry.to_version or '?'})"
            lines.append(f"Package: {entry.package}{ver_part} [{entry.status.upper()}]")
            if entry.note:
                lines.append(f"  {entry.note}")
            lines.append("")
            continue

        qc = entry.quickcheck
        report = qc.report
        impact = entry.impact
        findings_by_id = {f.id: f for f in report.findings}
        partial = is_partial_coverage(qc)
        partial_reason = partial_coverage_reason(qc)

        to_label = (
            f"{entry.to_version} (latest on PyPI)"
            if entry.to_version_source == "pypi_latest"
            else str(entry.to_version)
        )
        lines.append(
            f"Package: {entry.package} {entry.from_version} -> {to_label} "
            f"(from {entry.source_file or 'requirements'})"
        )
        if partial and partial_reason:
            lines.append(f"  WARNING: PARTIAL COVERAGE ({partial_reason}) — AST diff incomplete.")
        lines.append(f"  Verdict: {report.verdict.upper()} (signals-only)")
        if qc.repo:
            lines.append(f"  Repository: {qc.repo} ({qc.from_tag or '?'} -> {qc.to_tag or '?'})")

        affected_hits = [
            *impact.affects_project,
            *impact.uses_affected_symbol,
            *impact.check_manually,
        ]
        if affected_hits:
            count_label = (
                f"{len(affected_hits)} found so far - analysis incomplete"
                if partial
                else str(len(affected_hits))
            )
            lines.append(f"  Affected code lines ({count_label}):")
            for hit in affected_hits:
                lines.append(f"    - {hit.file_path}:{hit.line} [{hit.symbol}] {hit.reason}")
                f = findings_by_id.get(hit.finding_id)
                if f is not None:
                    lines.append(f"      Finding [{f.severity.upper()}]: {f.description}")
                    for ev_url in resolve_hit_sources(qc, f, hit.symbol)[:4]:
                        lines.append(f"      Source: {ev_url}")
        elif partial:
            reason_detail = f" ({partial_reason})" if partial_reason else ""
            lines.append(
                f"  Affected code lines (0 found so far - analysis incomplete): "
                f"GitHub AST diff did not fully run{reason_detail}; do not treat as clean."
            )
        else:
            lines.append("  Affected code lines (0): No static matches found in scanned files.")

        lines.append(f"  No usage found ({len(impact.no_usage_found)} finding(s)):")
        if impact.no_usage_found:
            for fid in impact.no_usage_found:
                f = findings_by_id.get(fid)
                if f is not None:
                    lines.append(f"    - [{f.severity.upper()}] {f.description}")
                else:
                    lines.append(f"    - {fid}")
        else:
            lines.append("    - none")

        if impact.no_usage_incomplete_note:
            lines.append(f"  Scan completeness note: {impact.no_usage_incomplete_note}")
        if report.coverage.truncation_notes:
            for note in report.coverage.truncation_notes:
                lines.append(f"  Coverage note: {note}")
        lines.append(
            f"  Local files scanned: {impact.coverage.files_scanned} | "
            f"Network requests: {qc.total_requests} "
            f"(PyPI: {qc.pypi_requests}, GitHub: {qc.github_requests}) | "
            f"Elapsed: {qc.elapsed_seconds:.2f}s"
        )
        lines.append("")

    if result.skipped_packages:
        lines.append(
            f"Skipped packages due to --max-packages={result.max_packages} cap "
            f"({len(result.skipped_packages)}): {', '.join(result.skipped_packages)}"
        )
        lines.append("")

    return "\n".join(lines).rstrip()


def render_scan_markdown(result: ProjectScanResult) -> str:
    """Render ProjectScanResult as GitHub-flavored Markdown."""
    top_warning = scan_partial_coverage_warning(result)
    lines: list[str] = [
        f"# Upgrade Risk Scan: `{result.project_path}`",
        "",
    ]
    if top_warning:
        lines.append(f"> **{top_warning}**")
        lines.append("")
    lines.extend(
        [
            f"> **Signals-only:** {result.not_analyzed_note}",
            f"> **Static AST limit:** {result.limits_note}",
            "",
        ]
    )
    for entry in result.packages:
        if entry.status != "checked" or entry.quickcheck is None or entry.impact is None:
            lines.append(f"## `{entry.package}` — `{entry.status}`")
            if entry.note:
                lines.append(f"- {entry.note}")
            lines.append("")
            continue

        qc = entry.quickcheck
        report = qc.report
        impact = entry.impact
        findings_by_id = {f.id: f for f in report.findings}
        partial = is_partial_coverage(qc)
        partial_reason = partial_coverage_reason(qc)
        to_md_note = " (latest on PyPI)" if entry.to_version_source == "pypi_latest" else ""
        lines.append(
            f"## `{entry.package}` `{entry.from_version}` -> `{entry.to_version}`"
            f"{to_md_note} (`{report.verdict.upper()}`, signals-only)"
        )
        lines.append("")
        if partial and partial_reason:
            lines.append(f"> **Partial coverage ({partial_reason}):** GitHub AST diff incomplete.")
            lines.append("")
        affected_hits = [
            *impact.affects_project,
            *impact.uses_affected_symbol,
            *impact.check_manually,
        ]
        if affected_hits:
            count_label = (
                f"{len(affected_hits)} found so far - analysis incomplete"
                if partial
                else str(len(affected_hits))
            )
            lines.append(f"### Affected code lines ({count_label})")
            for hit in affected_hits:
                f = findings_by_id.get(hit.finding_id)
                hit_urls = resolve_hit_sources(qc, f, hit.symbol)
                if len(hit_urls) == 1:
                    ev_str = f" ([source]({hit_urls[0]}))"
                elif len(hit_urls) >= 2:
                    links = ", ".join(f"[source {i + 1}]({u})" for i, u in enumerate(hit_urls[:2]))
                    ev_str = f" ({links})"
                else:
                    ev_str = ""
                lines.append(
                    f"- `{hit.file_path}:{hit.line}` (`{hit.symbol}`): {hit.reason}{ev_str}"
                )
        elif partial:
            reason_detail = f" ({partial_reason})" if partial_reason else ""
            lines.append("### Affected code lines (0 found so far - analysis incomplete)")
            lines.append(
                f"- 0 found so far - analysis incomplete "
                f"(GitHub AST diff did not fully run{reason_detail}; do not treat as clean)."
            )
        else:
            lines.append("### Affected code lines (0)")
            lines.append("- None found by static AST scan.")
        lines.append("")
        lines.append(f"### No usage found ({len(impact.no_usage_found)})")
        if impact.no_usage_found:
            for fid in impact.no_usage_found:
                f = findings_by_id.get(fid)
                lines.append(f"- {f.description if f is not None else fid}")
        else:
            lines.append("- None.")
        lines.append("")

    if result.skipped_packages:
        lines.append(
            f"**Skipped packages (`--max-packages={result.max_packages}`):** "
            + ", ".join(f"`{p}`" for p in result.skipped_packages)
        )
    return "\n".join(lines).rstrip()
