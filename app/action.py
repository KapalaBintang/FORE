"""GitHub Action runner: diffs PR dependency changes, scans checked-out code, posts PR summary."""

from __future__ import annotations

import asyncio
import html
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

import httpx
from packaging.requirements import Requirement
from pydantic import BaseModel

from app import __version__
from app.guardrails.policy import DEFAULT_POLICY, PolicyViolationError
from app.impact.requirements import (
    _extract_pinned_version,
    parse_pyproject_toml_text,
    parse_requirements_txt_text,
)
from app.impact.scan import scan_impact
from app.ingestion.exceptions import IngestionError
from app.obs.redact import redact_text
from app.quickcheck import (
    QuickcheckLimits,
    default_quickcheck_limits,
    is_partial_coverage,
    partial_coverage_reason,
    resolve_hit_sources,
    run_quickcheck,
)
from app.scan import PackageScanEntry, ProjectScanResult, scan_partial_coverage_warning

COMMENT_MARKER = "<!-- repo-analyst-upgrade-risk-comment -->"
_MAX_COMMENT_CHARS = 60_000
_SAFE_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_GITHUB_API_BASE = "https://api.github.com"


class DependencyUpgrade(BaseModel):
    package: str
    from_version: str
    to_version: str
    source_file: str


class UnpinnedDependencyChange(BaseModel):
    package: str
    old_specifier: str | None = None
    new_specifier: str | None = None
    source_file: str


class CommentOutcome(BaseModel):
    status: Literal["created", "updated", "fallback_summary_only", "skipped"]
    comment_id: int | None = None
    message: str | None = None


def is_dependency_file(rel_path: str) -> bool:
    """Return True for requirements*.txt and pyproject.toml paths."""
    name = Path(rel_path).name.lower()
    if name == "pyproject.toml":
        return True
    return name.endswith(".txt") and "requirements" in name


def _parse_dep_text(rel_path: str, text: str) -> dict[str, Requirement]:
    if Path(rel_path).name.lower() == "pyproject.toml":
        return parse_pyproject_toml_text(text)
    return parse_requirements_txt_text(text)


def diff_dependency_texts(
    old_files: Mapping[str, str],
    new_files: Mapping[str, str],
) -> tuple[list[DependencyUpgrade], list[UnpinnedDependencyChange]]:
    """Compute pinned FROM -> TO dependency changes and unpinned changes across diffed files."""
    upgrades: dict[str, DependencyUpgrade] = {}
    unpinned: dict[str, UnpinnedDependencyChange] = {}

    for rel_path in sorted(set(old_files) & set(new_files)):
        if not is_dependency_file(rel_path):
            continue
        old_reqs = _parse_dep_text(rel_path, old_files[rel_path])
        new_reqs = _parse_dep_text(rel_path, new_files[rel_path])

        for pkg in sorted(set(old_reqs) & set(new_reqs)):
            old_req = old_reqs[pkg]
            new_req = new_reqs[pkg]
            old_spec = str(old_req.specifier) or None
            new_spec = str(new_req.specifier) or None
            if old_spec == new_spec:
                continue

            old_pin = _extract_pinned_version(old_req.specifier)
            new_pin = _extract_pinned_version(new_req.specifier)
            if old_pin and new_pin:
                if old_pin != new_pin and pkg not in upgrades:
                    upgrades[pkg] = DependencyUpgrade(
                        package=pkg,
                        from_version=old_pin,
                        to_version=new_pin,
                        source_file=rel_path,
                    )
            elif pkg not in upgrades and pkg not in unpinned:
                unpinned[pkg] = UnpinnedDependencyChange(
                    package=pkg,
                    old_specifier=old_spec,
                    new_specifier=new_spec,
                    source_file=rel_path,
                )

    return list(upgrades.values()), list(unpinned.values())


def _validate_sha(sha: str, label: str) -> str:
    cleaned = sha.strip()
    if not _SAFE_SHA_RE.match(cleaned):
        raise ValueError(f"Invalid git SHA for {label}: expected 7-40 hex chars.")
    return cleaned


def _git_run(repo_dir: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "git",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            *args,
        ],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def load_git_dependency_diff(
    repo_dir: Path,
    *,
    base_sha: str,
    head_sha: str,
) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """Read changed dependency files at base_sha and head_sha via git (never shell-interpolated)."""
    base = _validate_sha(base_sha, "base_sha")
    head = _validate_sha(head_sha, "head_sha")

    diff_res = _git_run(repo_dir, ["diff", "--name-only", base, head])
    if diff_res.returncode != 0:
        raise RuntimeError(
            f"git diff failed (ensure actions/checkout uses fetch-depth: 0): "
            f"{diff_res.stderr.strip()}"
        )

    changed_paths = [
        line.strip().replace("\\", "/")
        for line in diff_res.stdout.splitlines()
        if line.strip() and is_dependency_file(line.strip())
    ]

    old_files: dict[str, str] = {}
    new_files: dict[str, str] = {}
    for rel_path in sorted(set(changed_paths)):
        old_res = _git_run(repo_dir, ["show", f"{base}:{rel_path}"])
        new_res = _git_run(repo_dir, ["show", f"{head}:{rel_path}"])
        if old_res.returncode == 0 and new_res.returncode == 0:
            old_files[rel_path] = old_res.stdout
            new_files[rel_path] = new_res.stdout

    return old_files, new_files, sorted(set(changed_paths))


async def run_action_on_repo(
    repo_dir: Path,
    *,
    base_sha: str,
    head_sha: str,
    max_packages: int = 5,
    github_token: str | None = None,
    limits: QuickcheckLimits | None = None,
    use_cache: bool = True,
    pypi_http_client: httpx.AsyncClient | None = None,
    github_http_client: httpx.AsyncClient | None = None,
) -> ProjectScanResult:
    """Diff changed dependency pins between base and head SHAs, then scan checked-out code."""
    resolved_dir = repo_dir.resolve()
    old_files, new_files, changed_dep_files = load_git_dependency_diff(
        resolved_dir,
        base_sha=base_sha,
        head_sha=head_sha,
    )
    upgrades, unpinned = diff_dependency_texts(old_files, new_files)

    has_token = bool(github_token and github_token.strip())
    resolved_limits = limits or default_quickcheck_limits(has_github_token=has_token)

    entries: list[PackageScanEntry] = []
    skipped_packages: list[str] = []

    for item in unpinned:
        entries.append(
            PackageScanEntry(
                package=item.package,
                source_file=item.source_file,
                specifier=item.new_specifier,
                status="unpinned",
                note=(
                    f"Constraint changed in {item.source_file} "
                    f"({item.old_specifier or 'unpinned'} -> {item.new_specifier or 'unpinned'}); "
                    "not pinned with '==', refusing to guess versions."
                ),
            )
        )

    for idx, up in enumerate(upgrades):
        if idx >= max_packages:
            skipped_packages.append(up.package)
            continue
        try:
            qc = await run_quickcheck(
                up.package,
                up.from_version,
                up.to_version,
                github_token=github_token,
                limits=resolved_limits,
                use_cache=use_cache,
                pypi_http_client=pypi_http_client,
                github_http_client=github_http_client,
            )
        except IngestionError as exc:
            entries.append(
                PackageScanEntry(
                    package=up.package,
                    source_file=up.source_file,
                    from_version=up.from_version,
                    to_version=up.to_version,
                    to_version_source="explicit",
                    status="error",
                    note=str(exc),
                )
            )
            continue

        # Run local static AST impact scan against the checked-out PR repository.
        impact = await scan_impact(
            str(resolved_dir),
            package=up.package,
            to_version=up.to_version,
            findings=qc.report.findings,
        )
        entries.append(
            PackageScanEntry(
                package=up.package,
                source_file=up.source_file,
                from_version=up.from_version,
                to_version=up.to_version,
                to_version_source="explicit",
                status="checked",
                quickcheck=qc,
                impact=impact,
            )
        )

    return ProjectScanResult(
        project_path=str(resolved_dir),
        requirements_sources=changed_dep_files,
        max_packages=max_packages,
        packages=entries,
        skipped_packages=skipped_packages,
    )


def _escape_untrusted(text: str) -> str:
    """Escape HTML angle brackets and neutralize control characters in untrusted package text."""
    cleaned = text.replace("\r", " ").replace("\n", " ").strip()
    return html.escape(cleaned, quote=False)


def _safe_url(url: str) -> str:
    cleaned = url.strip()
    if cleaned.startswith(("https://", "http://")):
        return cleaned.replace(")", "%29").replace(" ", "%20")
    return ""


def render_pr_comment(result: ProjectScanResult) -> str:
    """Render an untrusted-safe, updatable PR comment + job summary in Markdown."""
    top_warning = scan_partial_coverage_warning(result)
    lines: list[str] = [
        COMMENT_MARKER,
        "## Upgrade Risk Report (Deterministic Signals + Local AST Scan)",
        "",
    ]
    if top_warning:
        lines.append(f"> **{_escape_untrusted(top_warning)}**")
        lines.append("")
    lines.extend(
        [
            f"> **Signals-only:** {_escape_untrusted(result.not_analyzed_note)}",
            f"> **Static AST limit:** {_escape_untrusted(result.limits_note)}",
            "",
        ]
    )

    if not result.packages and not result.skipped_packages:
        lines.append("No pinned dependency version changes were detected in this pull request.")
        return "\n".join(lines)

    for entry in result.packages:
        pkg = _escape_untrusted(entry.package)
        if entry.status != "checked" or entry.quickcheck is None or entry.impact is None:
            lines.append(f"### `{pkg}` — `{entry.status}`")
            if entry.note:
                lines.append(f"- {_escape_untrusted(entry.note)}")
            lines.append("")
            continue

        qc = entry.quickcheck
        report = qc.report
        impact = entry.impact
        findings_by_id = {f.id: f for f in report.findings}
        partial = is_partial_coverage(qc)
        partial_reason = partial_coverage_reason(qc)
        from_v = _escape_untrusted(entry.from_version or "?")
        to_v = _escape_untrusted(entry.to_version or "?")

        lines.append(f"### `{pkg}` `{from_v}` -> `{to_v}` — Verdict: **{report.verdict.upper()}**")
        lines.append("")
        if partial and partial_reason:
            lines.append(
                f"> **Partial coverage ({_escape_untrusted(partial_reason)}):** "
                "GitHub AST diff is incomplete."
            )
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
            lines.append(f"**Affected code lines ({count_label}):**")
            for hit in affected_hits[:30]:
                path_safe = _escape_untrusted(hit.file_path)
                sym_safe = _escape_untrusted(hit.symbol)
                reason_safe = _escape_untrusted(hit.reason)
                finding = findings_by_id.get(hit.finding_id)
                hit_urls = resolve_hit_sources(qc, finding, hit.symbol)
                sources = ""
                if hit_urls:
                    links = [
                        f"[source {i + 1}]({_safe_url(u)})"
                        for i, u in enumerate(hit_urls[:2])
                        if _safe_url(u)
                    ]
                    if links:
                        sources = " (" + ", ".join(links) + ")"
                lines.append(f"- `{path_safe}:{hit.line}` (`{sym_safe}`): {reason_safe}{sources}")
        elif partial:
            reason_detail = f" ({_escape_untrusted(partial_reason)})" if partial_reason else ""
            lines.append("**Affected code lines (0 found so far - analysis incomplete):**")
            lines.append(
                f"- 0 found so far - analysis incomplete "
                f"(GitHub AST diff did not fully run{reason_detail}; do not treat as clean)."
            )
        else:
            lines.append("**Affected code lines (0):**")
            lines.append("- None detected by static AST scan.")
        lines.append("")

        lines.append(f"**No usage found in scanned files ({len(impact.no_usage_found)}):**")
        if impact.no_usage_found:
            for fid in impact.no_usage_found[:20]:
                finding = findings_by_id.get(fid)
                if finding is not None:
                    desc = _escape_untrusted(finding.description)
                    first_url = _safe_url(finding.evidence[0]) if finding.evidence else ""
                    src_part = f" ([source]({first_url}))" if first_url else ""
                    lines.append(f"- **[{finding.severity.upper()}]** {desc}{src_part}")
                else:
                    lines.append(f"- `{_escape_untrusted(fid)}`")
            if len(impact.no_usage_found) > 20:
                lines.append(f"- ... and {len(impact.no_usage_found) - 20} more finding(s).")
        else:
            lines.append("- None.")
        lines.append("")

        if report.coverage.truncation_notes:
            for note in report.coverage.truncation_notes:
                lines.append(f"- _Coverage note:_ {_escape_untrusted(note)}")
            lines.append("")

    if result.skipped_packages:
        skipped_str = ", ".join(f"`{_escape_untrusted(p)}`" for p in result.skipped_packages)
        lines.append(f"**Skipped packages (`max-packages={result.max_packages}`):** {skipped_str}")
        lines.append("")

    rendered = "\n".join(lines).rstrip()
    if len(rendered) > _MAX_COMMENT_CHARS:
        rendered = (
            rendered[: _MAX_COMMENT_CHARS - 80].rstrip()
            + "\n\n_(Truncated to fit GitHub comment size limits.)_"
        )
    return rendered


def write_job_summary(summary_path: Path, markdown: str) -> None:
    """Append the rendered Markdown report to GITHUB_STEP_SUMMARY."""
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    with summary_path.open("a", encoding="utf-8") as fh:
        fh.write(markdown + "\n")


async def post_or_update_pr_comment(
    *,
    repository: str,
    pr_number: int,
    body: str,
    token: str | None,
    http_client: httpx.AsyncClient | None = None,
) -> CommentOutcome:
    """Create or update a single PR comment, falling back cleanly on fork 403/404 permissions."""
    cleaned_token = (token or "").strip()
    if not cleaned_token:
        return CommentOutcome(
            status="fallback_summary_only",
            message="No GITHUB_TOKEN available for PR comment; wrote job summary only.",
        )
    try:
        owner, repo = DEFAULT_POLICY.validate_repo_reference(repository)
    except PolicyViolationError as exc:
        return CommentOutcome(
            status="skipped",
            message=f"Invalid repository reference: {exc.detail}",
        )

    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {cleaned_token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": f"repo-analyst/{__version__}",
    }
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        base_url=_GITHUB_API_BASE,
        headers=headers,
        timeout=20.0,
    )
    list_path = f"/repos/{owner}/{repo}/issues/{pr_number}/comments"

    try:
        list_resp = await client.get(list_path, params={"per_page": 100}, headers=headers)
        if list_resp.status_code in {403, 404}:
            return CommentOutcome(
                status="fallback_summary_only",
                message=(
                    f"Insufficient permission to read/post PR comments (HTTP "
                    f"{list_resp.status_code}, common on fork PRs); wrote job summary only."
                ),
            )
        list_resp.raise_for_status()

        existing_id: int | None = None
        for item in list_resp.json():
            if isinstance(item, dict) and COMMENT_MARKER in str(item.get("body") or ""):
                raw_id = item.get("id")
                if isinstance(raw_id, int):
                    existing_id = raw_id
                    break

        if existing_id is not None:
            patch_resp = await client.patch(
                f"/repos/{owner}/{repo}/issues/comments/{existing_id}",
                json={"body": body},
                headers=headers,
            )
            if patch_resp.status_code in {403, 404}:
                return CommentOutcome(
                    status="fallback_summary_only",
                    message=(
                        f"Insufficient permission to update PR comment (HTTP "
                        f"{patch_resp.status_code}); wrote job summary only."
                    ),
                )
            patch_resp.raise_for_status()
            return CommentOutcome(status="updated", comment_id=existing_id)

        post_resp = await client.post(list_path, json={"body": body}, headers=headers)
        if post_resp.status_code in {403, 404}:
            return CommentOutcome(
                status="fallback_summary_only",
                message=(
                    f"Insufficient permission to create PR comment (HTTP "
                    f"{post_resp.status_code}, common on fork PRs); wrote job summary only."
                ),
            )
        post_resp.raise_for_status()
        created_data: Any = post_resp.json()
        cid = created_data.get("id") if isinstance(created_data, dict) else None
        return CommentOutcome(status="created", comment_id=cid if isinstance(cid, int) else None)
    except httpx.HTTPError as exc:
        safe_err = redact_text(str(exc), secrets=[cleaned_token])
        return CommentOutcome(
            status="fallback_summary_only",
            message=f"Could not post PR comment ({safe_err}); wrote job summary only.",
        )
    finally:
        if owns_client:
            await client.aclose()


def _parse_int_env(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _resolve_repo_dir() -> Path:
    raw_working_dir = (os.environ.get("INPUT_WORKING_DIRECTORY", ".") or ".").strip() or "."
    raw_path = Path(raw_working_dir)
    if raw_path.is_absolute():
        return raw_path
    repo_root = (
        os.environ.get("ACTION_REPO_ROOT", "").strip()
        or os.environ.get("GITHUB_WORKSPACE", "").strip()
    )
    if repo_root:
        return Path(repo_root) / raw_path
    return raw_path


async def _run_from_env() -> int:
    repo_dir = _resolve_repo_dir()
    base_sha = os.environ.get("BASE_SHA", "").strip()
    head_sha = os.environ.get("HEAD_SHA", "").strip()
    if not base_sha or not head_sha:
        print("Error: BASE_SHA and HEAD_SHA environment variables are required.", file=sys.stderr)
        return 1

    token = os.environ.get("GITHUB_TOKEN", "").strip() or None
    max_packages = _parse_int_env("INPUT_MAX_PACKAGES", 5)
    defaults = default_quickcheck_limits(has_github_token=bool(token))
    max_requests = _parse_int_env("INPUT_MAX_REQUESTS", defaults.max_github_requests)
    max_files = _parse_int_env("INPUT_MAX_FILES", defaults.max_files)

    try:
        result = await run_action_on_repo(
            repo_dir,
            base_sha=base_sha,
            head_sha=head_sha,
            max_packages=max_packages,
            github_token=token,
            limits=QuickcheckLimits(max_github_requests=max_requests, max_files=max_files),
        )
    except (RuntimeError, ValueError) as exc:
        safe_err = redact_text(str(exc), secrets=[token] if token else [])
        print(f"Error: {safe_err}", file=sys.stderr)
        return 1
    comment_md = render_pr_comment(result)

    summary_env = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if summary_env:
        write_job_summary(Path(summary_env), comment_md)

    repo_slug = os.environ.get("GITHUB_REPOSITORY", "").strip()
    pr_raw = os.environ.get("PR_NUMBER", "").strip()
    if repo_slug and pr_raw.isdigit():
        outcome = await post_or_update_pr_comment(
            repository=repo_slug,
            pr_number=int(pr_raw),
            body=comment_md,
            token=token,
        )
        print(f"PR comment status: {outcome.status}")
        if outcome.message:
            print(outcome.message)
    else:
        print("PR metadata not present; wrote report to job summary / stdout.")

    return 0


def main() -> int:
    return asyncio.run(_run_from_env())


if __name__ == "__main__":
    raise SystemExit(main())
