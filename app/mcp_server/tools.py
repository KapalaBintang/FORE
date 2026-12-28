from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.agent.context import estimate_tokens_conservative
from app.impact.models import (
    DependencyMatch,
    ImpactResult,
    ImpactScanCoverage,
    ImpactScanError,
)
from app.impact.requirements import check_target_dependency, parse_requirements_txt_text
from app.impact.scan import (
    _extract_finding_targets,
    _finalize_impact_result,
    is_remote_scan_target,
    scan_local_project,
    scan_python_source,
)
from app.mcp_server.data_source import DataSourceMode, RetrievalMode
from app.mcp_server.errors import MCPToolError
from app.mcp_server.models import (
    EvidenceItem,
    clip_text_to_tokens,
    decode_cursor,
    encode_cursor,
    make_evidence_id,
    make_snippet,
    pack_bounded_items,
)
from app.mcp_server.security import sanitize_upstream_text, validate_repo_file_path
from app.mcp_server.server import MCPServerContext, ToolSpec
from app.report.schema import (
    Confidence,
    Coverage,
    FindingCategory,
    Severity,
    compute_coverage,
)
from app.retrieval.models import SourceType
from app.retrieval.urls import normalize_url

_MAX_RELEASE_BODY_TOKENS = 450
_MAX_CHANGELOG_BODY_TOKENS = 600
_MAX_PR_ISSUE_BODY_TOKENS = 320
_MAX_BUNDLE_SNIPPET_TOKENS = 180
_MAX_SCAN_REQUIREMENTS_BYTES = 65_536
_MAX_SCAN_SOURCE_FILES = 20
_MAX_SCAN_SOURCE_BYTES = 131_072
_MAX_CHUNK_CONTENT_TOKENS = 350
_MAX_RETRIEVAL_FETCH = 100
_DIFF_CHUNK_LINES = 40


class ResolvePackageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package: str = Field(description="Bare PyPI package name (e.g. 'httpx').")
    from_version: str = Field(description="Current installed version (e.g. '0.27.0').")
    to_version: str = Field(description="Target version to upgrade to (e.g. '0.28.0').")
    repo_override: str | None = Field(
        default=None,
        description="Optional bare GitHub 'owner/repo' slug if PyPI metadata lacks a repo link.",
    )
    limit: int = Field(
        default=25,
        ge=1,
        le=50,
        description="Maximum number of metadata/dependency diff items to return per page.",
    )
    cursor: str | None = Field(
        default=None,
        description="Opaque pagination cursor returned in next_cursor from a previous call.",
    )


class DependencyChangeItem(BaseModel):
    change: Literal["added", "removed"]
    requirement: str


class ResolvePackageOutput(BaseModel):
    ok: Literal[True] = True
    package: str
    from_version: str
    to_version: str
    version_window: str
    source_mode: DataSourceMode
    repo_full_name: str | None = None
    repo_url: str | None = None
    from_tag: str | None = None
    from_tag_confidence: str
    to_tag: str | None = None
    to_tag_confidence: str
    from_requires_python: str | None = None
    to_requires_python: str | None = None
    from_yanked: bool = False
    to_yanked: bool = False
    dependency_changes: list[DependencyChangeItem] = Field(default_factory=list)
    evidence: list[EvidenceItem] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    total_items: int = Field(default=0, ge=0)
    truncated: bool = False
    next_cursor: str | None = None
    next_page_hint: str | None = None
    estimated_tokens: int = Field(default=0, ge=0)


class ListReleasesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package: str = Field(description="Bare PyPI package name.")
    from_version: str = Field(description="Start version of the upgrade window.")
    to_version: str = Field(description="Target version of the upgrade window.")
    include_prereleases: bool = Field(
        default=False,
        description="Whether to include prerelease entries in the returned list.",
    )
    repo_override: str | None = Field(
        default=None,
        description="Optional bare GitHub 'owner/repo' slug for live mode.",
    )
    limit: int = Field(
        default=10,
        ge=1,
        le=50,
        description="Maximum number of release items to return per page.",
    )
    cursor: str | None = Field(
        default=None,
        description="Opaque pagination cursor returned in next_cursor from a previous call.",
    )


class ReleaseEvidenceItem(EvidenceItem):
    source_type: Literal["release"] = "release"
    tag_name: str
    name: str | None = None
    published_at: datetime | None = None
    prerelease: bool = False
    body: str = ""


class ListReleasesOutput(BaseModel):
    ok: Literal[True] = True
    package: str
    version_window: str
    source_mode: DataSourceMode
    items: list[ReleaseEvidenceItem] = Field(default_factory=list)
    total_items: int = Field(default=0, ge=0)
    truncated: bool = False
    next_cursor: str | None = None
    next_page_hint: str | None = None
    estimated_tokens: int = Field(default=0, ge=0)


RESOLVE_PACKAGE_DESCRIPTION = (
    "Resolve a PyPI package version window to PyPI metadata, the canonical GitHub repository, "
    "exact tag mappings for both versions, requires_python changes, and dependency diffs.\n"
    "When to use: Call this FIRST at the start of any upgrade analysis to verify versions, "
    "check tag mapping confidence, inspect Python version drops, and learn the repository slug.\n"
    "When NOT to use: Do not use this to read full release notes, changelog bodies, code diffs, "
    "or post-release bug reports (use list_releases, get_changelog_section, compare_versions, or "
    "search_issues instead).\n"
    "Output fields: repo_full_name, from_tag/to_tag with confidence levels, from_requires_python/"
    "to_requires_python, paginated dependency_changes, evidence items (with stable evidence_id, "
    "normalized url, source_type='pypi_metadata', untrusted=true), plus truncated/next_cursor."
)

LIST_RELEASES_DESCRIPTION = (
    "List GitHub releases stored or fetched for a package upgrade version window.\n"
    "When to use: Use after resolve_package to read release summaries, highlights, and release "
    "tags published between from_version and to_version.\n"
    "When NOT to use: Do not use this for detailed CHANGELOG.md / migration guide files "
    "(use get_changelog_section), commit-level file diffs (use compare_versions), or post-release "
    "regression issues (use search_issues).\n"
    "Output fields: paginated items (each with evidence_id, source_type='release', normalized url, "
    "snippet, untrusted=true, tag_name, published_at, bounded body), total_items, truncated, "
    "next_cursor, and next_page_hint."
)


def _make_resolve_package_spec(context: MCPServerContext) -> ToolSpec:
    async def _handler(raw: BaseModel) -> ResolvePackageOutput:
        assert isinstance(raw, ResolvePackageInput)
        offset = decode_cursor(raw.cursor)
        resolved = await context.data_source.resolve_package(
            raw.package,
            raw.from_version,
            raw.to_version,
            repo_override=raw.repo_override,
        )

        from_deps = set(resolved.from_meta.requires_dist) if resolved.from_meta else set()
        to_deps = set(resolved.to_meta.requires_dist) if resolved.to_meta else set()
        dep_changes: list[DependencyChangeItem] = [
            DependencyChangeItem(change="added", requirement=sanitize_upstream_text(req))
            for req in sorted(to_deps - from_deps)
        ] + [
            DependencyChangeItem(change="removed", requirement=sanitize_upstream_text(req))
            for req in sorted(from_deps - to_deps)
        ]

        evidence: list[EvidenceItem] = []
        for meta in (resolved.from_meta, resolved.to_meta):
            if meta is None:
                continue
            norm_url = normalize_url(meta.pypi_url)
            summary = (
                f"{meta.package} {meta.version}: requires_python={meta.requires_python or 'any'}, "
                f"yanked={meta.yanked}, dependencies={len(meta.requires_dist)}"
            )
            evidence.append(
                EvidenceItem(
                    evidence_id=make_evidence_id(
                        "pypi_metadata", norm_url, resolved.version_window
                    ),
                    source_type="pypi_metadata",
                    url=norm_url,
                    snippet=make_snippet(summary),
                    untrusted=True,
                )
            )

        selected_deps, truncated, next_cursor, next_hint, _ = pack_bounded_items(
            dep_changes,
            limit=raw.limit,
            offset=offset,
            max_tokens=max(200, context.max_response_tokens - 250),
        )

        out = ResolvePackageOutput(
            package=resolved.package,
            from_version=resolved.from_version,
            to_version=resolved.to_version,
            version_window=resolved.version_window,
            source_mode=resolved.source_mode_used,
            repo_full_name=resolved.repo.full_name if resolved.repo else None,
            repo_url=normalize_url(resolved.repo.url) if resolved.repo else None,
            from_tag=resolved.from_tag.tag,
            from_tag_confidence=resolved.from_tag.confidence,
            to_tag=resolved.to_tag.tag,
            to_tag_confidence=resolved.to_tag.confidence,
            from_requires_python=(
                sanitize_upstream_text(resolved.from_meta.requires_python)
                if resolved.from_meta and resolved.from_meta.requires_python
                else None
            ),
            to_requires_python=(
                sanitize_upstream_text(resolved.to_meta.requires_python)
                if resolved.to_meta and resolved.to_meta.requires_python
                else None
            ),
            from_yanked=bool(resolved.from_meta.yanked) if resolved.from_meta else False,
            to_yanked=bool(resolved.to_meta.yanked) if resolved.to_meta else False,
            dependency_changes=selected_deps,
            evidence=evidence,
            notes=[sanitize_upstream_text(n) for n in resolved.notes],
            total_items=len(dep_changes),
            truncated=truncated,
            next_cursor=next_cursor,
            next_page_hint=next_hint,
        )
        out.estimated_tokens = estimate_tokens_conservative(out.model_dump_json())
        return out

    return ToolSpec(
        name="resolve_package",
        description=RESOLVE_PACKAGE_DESCRIPTION,
        input_model=ResolvePackageInput,
        handler=_handler,
    )


def _clip_release_item(item: ReleaseEvidenceItem, budget_tokens: int) -> ReleaseEvidenceItem:
    body_budget = max(40, budget_tokens - 120)
    clipped_body, _ = clip_text_to_tokens(item.body, body_budget)
    return item.model_copy(update={"body": clipped_body})


def _make_list_releases_spec(context: MCPServerContext) -> ToolSpec:
    async def _handler(raw: BaseModel) -> ListReleasesOutput:
        assert isinstance(raw, ListReleasesInput)
        offset = decode_cursor(raw.cursor)
        case, used = await context.data_source.get_case(
            raw.package,
            raw.from_version,
            raw.to_version,
            repo_override=raw.repo_override,
        )
        window = case.sync_state.version_window

        ordered_releases = sorted(
            case.releases,
            key=lambda rel: (
                rel.published_at.timestamp() if rel.published_at else 0.0,
                rel.tag_name,
            ),
            reverse=True,
        )
        items: list[ReleaseEvidenceItem] = []
        for rel in ordered_releases:
            if rel.draft:
                continue
            if rel.prerelease and not raw.include_prereleases:
                continue
            norm_url = normalize_url(rel.url)
            clean_body, _ = clip_text_to_tokens(rel.body, _MAX_RELEASE_BODY_TOKENS)
            items.append(
                ReleaseEvidenceItem(
                    evidence_id=make_evidence_id("release", norm_url, window),
                    url=norm_url,
                    snippet=make_snippet(rel.body or rel.name or rel.tag_name),
                    untrusted=True,
                    tag_name=rel.tag_name,
                    name=sanitize_upstream_text(rel.name) if rel.name else None,
                    published_at=rel.published_at,
                    prerelease=rel.prerelease,
                    body=clean_body,
                )
            )

        selected, truncated, next_cursor, next_hint, _ = pack_bounded_items(
            items,
            limit=raw.limit,
            offset=offset,
            max_tokens=context.max_response_tokens,
            clip_oversized_first=_clip_release_item,
        )
        out = ListReleasesOutput(
            package=case.sync_state.package,
            version_window=window,
            source_mode=used,
            items=selected,
            total_items=len(items),
            truncated=truncated,
            next_cursor=next_cursor,
            next_page_hint=next_hint,
        )
        out.estimated_tokens = estimate_tokens_conservative(out.model_dump_json())
        return out

    return ToolSpec(
        name="list_releases",
        description=LIST_RELEASES_DESCRIPTION,
        input_model=ListReleasesInput,
        handler=_handler,
    )


class GetChangelogSectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package: str = Field(description="Bare PyPI package name.")
    from_version: str = Field(description="Start version of the upgrade window.")
    to_version: str = Field(description="Target version of the upgrade window.")
    version_filter: str | None = Field(
        default=None,
        description="Optional version or heading substring to filter changelog sections.",
    )
    source_path: str | None = Field(
        default=None,
        description="Optional repository-relative changelog path (e.g. 'CHANGELOG.md').",
    )
    repo_override: str | None = Field(
        default=None,
        description="Optional bare GitHub 'owner/repo' slug for live mode.",
    )
    limit: int = Field(
        default=5,
        ge=1,
        le=50,
        description="Maximum number of changelog sections to return per page.",
    )
    cursor: str | None = Field(
        default=None,
        description="Opaque pagination cursor returned in next_cursor from a previous call.",
    )


class ChangelogEvidenceItem(EvidenceItem):
    source_type: Literal["changelog"] = "changelog"
    source_path: str
    heading: str
    version: str | None = None
    body: str = ""


class GetChangelogSectionOutput(BaseModel):
    ok: Literal[True] = True
    package: str
    version_window: str
    source_mode: DataSourceMode
    items: list[ChangelogEvidenceItem] = Field(default_factory=list)
    total_items: int = Field(default=0, ge=0)
    truncated: bool = False
    next_cursor: str | None = None
    next_page_hint: str | None = None
    estimated_tokens: int = Field(default=0, ge=0)


class CompareVersionsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package: str = Field(description="Bare PyPI package name.")
    from_version: str = Field(description="Start version of the upgrade window.")
    to_version: str = Field(description="Target version of the upgrade window.")
    view: Literal["summary", "files", "commits", "file_diff"] = Field(
        default="summary",
        description=(
            "Output view: 'summary' or 'files' returns changed file stats without full patches, "
            "'commits' returns paginated commit summaries, and 'file_diff' returns bounded diff "
            "chunks for file_path."
        ),
    )
    file_path: str | None = Field(
        default=None,
        description=(
            "Repository-relative file path to fetch per-file diff chunks on request "
            "(used with view='file_diff' or automatically switches from 'summary')."
        ),
    )
    repo_override: str | None = Field(
        default=None,
        description="Optional bare GitHub 'owner/repo' slug for live mode.",
    )
    limit: int = Field(
        default=15,
        ge=1,
        le=50,
        description="Maximum number of files, commits, or diff chunks to return per page.",
    )
    cursor: str | None = Field(
        default=None,
        description="Opaque pagination cursor returned in next_cursor from a previous call.",
    )


class CompareFileEvidenceItem(EvidenceItem):
    source_type: Literal["compare_file"] = "compare_file"
    filename: str
    status: str
    additions: int = 0
    deletions: int = 0
    changes: int = 0
    has_patch: bool = False


class CompareCommitEvidenceItem(EvidenceItem):
    source_type: Literal["compare_commit"] = "compare_commit"
    sha: str
    message: str
    author: str | None = None
    committed_at: datetime | None = None


class FileDiffChunkItem(EvidenceItem):
    source_type: Literal["compare_file"] = "compare_file"
    filename: str
    chunk_index: int
    start_line: int
    end_line: int
    diff_chunk: str


class CompareVersionsOutput(BaseModel):
    ok: Literal[True] = True
    package: str
    version_window: str
    source_mode: DataSourceMode
    view: Literal["summary", "files", "commits", "file_diff"]
    base_tag: str
    head_tag: str
    compare_url: str
    total_commits: int = 0
    total_files: int = 0
    upstream_commits_truncated: bool = False
    upstream_files_truncated: bool = False
    files: list[CompareFileEvidenceItem] = Field(default_factory=list)
    commits: list[CompareCommitEvidenceItem] = Field(default_factory=list)
    diff_chunks: list[FileDiffChunkItem] = Field(default_factory=list)
    total_items: int = Field(default=0, ge=0)
    truncated: bool = False
    next_cursor: str | None = None
    next_page_hint: str | None = None
    estimated_tokens: int = Field(default=0, ge=0)


class GetFileAtTagInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package: str = Field(description="Bare PyPI package name.")
    from_version: str = Field(description="Start version of the upgrade window.")
    to_version: str = Field(description="Target version of the upgrade window.")
    path: str = Field(description="Repository-relative file path (no leading slash or '..').")
    ref: str = Field(description="Git tag, branch, or commit SHA to read the file from.")
    repo_override: str | None = Field(
        default=None,
        description="Optional bare GitHub 'owner/repo' slug for live mode.",
    )
    limit: int = Field(
        default=120,
        ge=1,
        le=300,
        description="Maximum number of lines to return per page.",
    )
    cursor: str | None = Field(
        default=None,
        description="Opaque pagination cursor returned in next_cursor from a previous call.",
    )


class GetFileAtTagOutput(BaseModel):
    ok: Literal[True] = True
    package: str
    version_window: str
    source_mode: DataSourceMode
    ref: str
    path: str
    evidence: EvidenceItem
    content: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=0)
    total_lines: int = Field(ge=0)
    note: str | None = None
    truncated: bool = False
    next_cursor: str | None = None
    next_page_hint: str | None = None
    estimated_tokens: int = Field(default=0, ge=0)


GET_CHANGELOG_SECTION_DESCRIPTION = (
    "Return sliced CHANGELOG and migration guide sections between from_version and to_version.\n"
    "When to use: Use to read official breaking-change notes, deprecation notices, and migration "
    "instructions maintained in CHANGELOG.md, HISTORY.rst, or docs/migration*.\n"
    "When NOT to use: Do not use this to inspect GitHub Releases (use list_releases), code-level "
    "diffs (use compare_versions), or undocumented regressions (use search_prs / search_issues).\n"
    "Output fields: paginated items (each with evidence_id, source_type='changelog', normalized "
    "url, snippet, untrusted=true, source_path, heading, version, bounded body), total_items, "
    "truncated, next_cursor, and next_page_hint."
)

COMPARE_VERSIONS_DESCRIPTION = (
    "Inspect the GitHub tag-to-tag comparison (changed files, commit summaries, and per-file diff "
    "chunks on request) between from_version and to_version.\n"
    "When to use: Use view='summary' or 'files' first to see which public modules changed, "
    "view='commits' for commit messages, and view='file_diff' with file_path to fetch bounded "
    "per-file patch chunks on request.\n"
    "When NOT to use: Do not use this to read full source files at a tag (use get_file_at_tag) "
    "or to search across all evidence types by topic (use search_code_context).\n"
    "Output fields: base_tag, head_tag, compare_url, total_commits, total_files, paginated files "
    "or commits or diff_chunks (each with evidence_id, source_type, normalized url, snippet, "
    "untrusted=true), truncated, next_cursor, and next_page_hint."
)

GET_FILE_AT_TAG_DESCRIPTION = (
    "Read a repository-relative file (or locally cached changelog/patch slice) at a specific git "
    "tag or ref with line-based pagination and response token capping.\n"
    "When to use: Use when you need to verify an exact public function signature, class "
    "definition, or configuration file at from_tag or to_tag.\n"
    "When NOT to use: Do not use this to list which files changed between tags (use "
    "compare_versions) or to run topic searches across docs and PRs (use search_code_context).\n"
    "Output fields: ref, path, evidence (with evidence_id, source_type='file', normalized url, "
    "snippet, untrusted=true), bounded content, start_line, end_line, total_lines, truncated, "
    "next_cursor, and next_page_hint."
)


def _clip_changelog_item(item: ChangelogEvidenceItem, budget_tokens: int) -> ChangelogEvidenceItem:
    body_budget = max(40, budget_tokens - 120)
    clipped_body, _ = clip_text_to_tokens(item.body, body_budget)
    return item.model_copy(update={"body": clipped_body})


def _make_get_changelog_section_spec(context: MCPServerContext) -> ToolSpec:
    async def _handler(raw: BaseModel) -> GetChangelogSectionOutput:
        assert isinstance(raw, GetChangelogSectionInput)
        offset = decode_cursor(raw.cursor)
        path_filter = validate_repo_file_path(raw.source_path) if raw.source_path else None
        ver_filter = raw.version_filter.strip().lower() if raw.version_filter else None

        case, used = await context.data_source.get_case(
            raw.package,
            raw.from_version,
            raw.to_version,
            repo_override=raw.repo_override,
        )
        window = case.sync_state.version_window

        items: list[ChangelogEvidenceItem] = []
        for idx, sec in enumerate(case.changelog_sections):
            if path_filter and sec.source_path.strip("/").lower() != path_filter.lower():
                continue
            if ver_filter:
                haystack = f"{sec.version or ''} {sec.heading}".lower()
                if ver_filter not in haystack:
                    continue
            norm_url = normalize_url(sec.url)
            # Include heading/index salt in evidence_id only when multiple sections share one URL.
            ev_url_key = f"{norm_url}#{sec.heading.strip() or idx}"
            clean_body, _ = clip_text_to_tokens(sec.body, _MAX_CHANGELOG_BODY_TOKENS)
            items.append(
                ChangelogEvidenceItem(
                    evidence_id=make_evidence_id("changelog", ev_url_key, window),
                    url=norm_url,
                    snippet=make_snippet(f"{sec.heading} {sec.body}"),
                    untrusted=True,
                    source_path=sec.source_path,
                    heading=sanitize_upstream_text(sec.heading),
                    version=sec.version,
                    body=clean_body,
                )
            )

        selected, truncated, next_cursor, next_hint, _ = pack_bounded_items(
            items,
            limit=raw.limit,
            offset=offset,
            max_tokens=context.max_response_tokens,
            clip_oversized_first=_clip_changelog_item,
        )
        out = GetChangelogSectionOutput(
            package=case.sync_state.package,
            version_window=window,
            source_mode=used,
            items=selected,
            total_items=len(items),
            truncated=truncated,
            next_cursor=next_cursor,
            next_page_hint=next_hint,
        )
        out.estimated_tokens = estimate_tokens_conservative(out.model_dump_json())
        return out

    return ToolSpec(
        name="get_changelog_section",
        description=GET_CHANGELOG_SECTION_DESCRIPTION,
        input_model=GetChangelogSectionInput,
        handler=_handler,
    )


def _clip_diff_chunk(item: FileDiffChunkItem, budget_tokens: int) -> FileDiffChunkItem:
    chunk_budget = max(40, budget_tokens - 120)
    clipped, _ = clip_text_to_tokens(item.diff_chunk, chunk_budget)
    return item.model_copy(update={"diff_chunk": clipped})


def _make_compare_versions_spec(context: MCPServerContext) -> ToolSpec:
    async def _handler(raw: BaseModel) -> CompareVersionsOutput:
        assert isinstance(raw, CompareVersionsInput)
        offset = decode_cursor(raw.cursor)
        view = raw.view
        requested_path = validate_repo_file_path(raw.file_path) if raw.file_path else None
        if requested_path is not None and view == "summary":
            view = "file_diff"
        if view == "file_diff" and requested_path is None:
            raise MCPToolError(
                "invalid_input",
                "file_path is required when view='file_diff'.",
                hint="Call compare_versions with view='summary' first to list changed files.",
            )

        case, used = await context.data_source.get_case(
            raw.package,
            raw.from_version,
            raw.to_version,
            repo_override=raw.repo_override,
        )
        comp = case.compare_result
        if comp is None:
            raise MCPToolError(
                "not_found",
                (
                    f"No tag-to-tag compare data is available for {case.sync_state.package} "
                    f"{case.sync_state.version_window}."
                ),
                hint="Check resolve_package to verify both version tags mapped cleanly.",
            )

        window = case.sync_state.version_window
        comp_url = normalize_url(comp.url)
        repo_owner = case.sync_state.repo_owner
        repo_name = case.sync_state.repo_name

        files_out: list[CompareFileEvidenceItem] = []
        commits_out: list[CompareCommitEvidenceItem] = []
        diffs_out: list[FileDiffChunkItem] = []
        total_items = 0
        truncated = False
        next_cursor: str | None = None
        next_hint: str | None = None

        def _file_blob_url(filename: str, status: str) -> str:
            if not (repo_owner and repo_name):
                return comp_url
            ref = comp.base_tag if status == "removed" else comp.head_tag
            if not ref:
                return comp_url
            return normalize_url(
                f"https://github.com/{repo_owner}/{repo_name}/blob/{ref}/{filename}"
            )

        if view in ("summary", "files"):
            all_files: list[CompareFileEvidenceItem] = []
            for f in comp.files:
                file_url = _file_blob_url(f.filename, f.status)
                summary_line = (
                    f"{f.filename} ({f.status}: +{f.additions}/-{f.deletions}, {f.changes} changes)"
                )
                all_files.append(
                    CompareFileEvidenceItem(
                        evidence_id=make_evidence_id(
                            "compare_file", f"{file_url}|{f.filename}", window
                        ),
                        url=file_url,
                        snippet=make_snippet(summary_line),
                        untrusted=True,
                        filename=f.filename,
                        status=f.status,
                        additions=f.additions,
                        deletions=f.deletions,
                        changes=f.changes,
                        has_patch=bool(f.patch),
                    )
                )
            total_items = len(all_files)
            files_out, truncated, next_cursor, next_hint, _ = pack_bounded_items(
                all_files,
                limit=raw.limit,
                offset=offset,
                max_tokens=context.max_response_tokens,
            )
        elif view == "commits":
            all_commits: list[CompareCommitEvidenceItem] = []
            for commit in comp.commits:
                c_url = normalize_url(commit.url)
                msg = sanitize_upstream_text(commit.message)
                all_commits.append(
                    CompareCommitEvidenceItem(
                        evidence_id=make_evidence_id("compare_commit", c_url, window),
                        url=c_url,
                        snippet=make_snippet(msg),
                        untrusted=True,
                        sha=commit.sha,
                        message=msg,
                        author=sanitize_upstream_text(commit.author) if commit.author else None,
                        committed_at=commit.committed_at,
                    )
                )
            total_items = len(all_commits)
            commits_out, truncated, next_cursor, next_hint, _ = pack_bounded_items(
                all_commits,
                limit=raw.limit,
                offset=offset,
                max_tokens=context.max_response_tokens,
            )
        else:
            assert requested_path is not None
            matched = next(
                (f for f in comp.files if f.filename.strip("/").lower() == requested_path.lower()),
                None,
            )
            if matched is None:
                raise MCPToolError(
                    "not_found",
                    (
                        f"File {requested_path!r} was not found in compare "
                        f"{comp.base_tag}..{comp.head_tag}."
                    ),
                    hint="Call compare_versions with view='files' to inspect changed filenames.",
                )
            if not matched.patch:
                raise MCPToolError(
                    "not_found",
                    f"No diff patch is available for {matched.filename!r} (binary or omitted).",
                    hint="Use get_file_at_tag to inspect the file directly at from_tag or to_tag.",
                )
            file_url = _file_blob_url(matched.filename, matched.status)
            patch_lines = sanitize_upstream_text(matched.patch).splitlines()
            all_chunks: list[FileDiffChunkItem] = []
            for chunk_idx, start_i in enumerate(range(0, len(patch_lines), _DIFF_CHUNK_LINES)):
                slice_lines = patch_lines[start_i : start_i + _DIFF_CHUNK_LINES]
                chunk_text = "\n".join(slice_lines)
                all_chunks.append(
                    FileDiffChunkItem(
                        evidence_id=make_evidence_id(
                            "compare_file",
                            f"{file_url}|{matched.filename}|chunk:{chunk_idx}",
                            window,
                        ),
                        url=file_url,
                        snippet=make_snippet(chunk_text),
                        untrusted=True,
                        filename=matched.filename,
                        chunk_index=chunk_idx,
                        start_line=start_i + 1,
                        end_line=start_i + len(slice_lines),
                        diff_chunk=chunk_text,
                    )
                )
            total_items = len(all_chunks)
            diffs_out, truncated, next_cursor, next_hint, _ = pack_bounded_items(
                all_chunks,
                limit=raw.limit,
                offset=offset,
                max_tokens=context.max_response_tokens,
                clip_oversized_first=_clip_diff_chunk,
            )

        out = CompareVersionsOutput(
            package=case.sync_state.package,
            version_window=window,
            source_mode=used,
            view=view,
            base_tag=comp.base_tag,
            head_tag=comp.head_tag,
            compare_url=comp_url,
            total_commits=comp.total_commits,
            total_files=len(comp.files),
            upstream_commits_truncated=comp.commits_truncated,
            upstream_files_truncated=comp.files_truncated,
            files=files_out,
            commits=commits_out,
            diff_chunks=diffs_out,
            total_items=total_items,
            truncated=truncated,
            next_cursor=next_cursor,
            next_page_hint=next_hint,
        )
        out.estimated_tokens = estimate_tokens_conservative(out.model_dump_json())
        return out

    return ToolSpec(
        name="compare_versions",
        description=COMPARE_VERSIONS_DESCRIPTION,
        input_model=CompareVersionsInput,
        handler=_handler,
    )


def _make_get_file_at_tag_spec(context: MCPServerContext) -> ToolSpec:
    async def _handler(raw: BaseModel) -> GetFileAtTagOutput:
        assert isinstance(raw, GetFileAtTagInput)
        offset = decode_cursor(raw.cursor)
        file_data = await context.data_source.get_file_at_tag(
            raw.package,
            raw.from_version,
            raw.to_version,
            path=raw.path,
            ref=raw.ref,
            repo_override=raw.repo_override,
        )
        all_lines = file_data.content.splitlines()
        total_lines = len(all_lines)
        window_lines = all_lines[offset : offset + raw.limit]

        # Enforce hard conservative token cap across selected lines.
        budget = max(120, context.max_response_tokens - 260)
        selected_lines: list[str] = []
        stopped_by_tokens = False
        for line in window_lines:
            candidate = "\n".join([*selected_lines, line])
            if estimate_tokens_conservative(candidate) <= budget:
                selected_lines.append(line)
            else:
                if not selected_lines:
                    clipped, _ = clip_text_to_tokens(line, budget)
                    selected_lines.append(clipped)
                stopped_by_tokens = True
                break

        content = "\n".join(selected_lines)
        next_offset = offset + len(selected_lines)
        truncated = next_offset < total_lines or stopped_by_tokens
        next_cursor = encode_cursor(next_offset) if next_offset < total_lines else None
        next_hint: str | None = None
        if next_cursor is not None:
            reason = "token budget" if stopped_by_tokens else "line limit"
            next_hint = (
                f"Truncated by {reason}. Call get_file_at_tag again with "
                f"cursor={next_cursor!r} (line {next_offset + 1}/{total_lines})."
            )
        elif stopped_by_tokens:
            next_hint = "Line content clipped to stay within the response token cap."

        norm_url = normalize_url(file_data.url)
        ev = EvidenceItem(
            evidence_id=make_evidence_id("file", norm_url, file_data.version_window),
            source_type="file",
            url=norm_url,
            snippet=make_snippet(content or file_data.path),
            untrusted=True,
        )
        out = GetFileAtTagOutput(
            package=file_data.package,
            version_window=file_data.version_window,
            source_mode=file_data.source_mode_used,
            ref=file_data.ref,
            path=file_data.path,
            evidence=ev,
            content=content,
            start_line=offset + 1 if selected_lines else 1,
            end_line=offset + len(selected_lines),
            total_lines=total_lines,
            note=file_data.note,
            truncated=truncated,
            next_cursor=next_cursor,
            next_page_hint=next_hint,
        )
        out.estimated_tokens = estimate_tokens_conservative(out.model_dump_json())
        return out

    return ToolSpec(
        name="get_file_at_tag",
        description=GET_FILE_AT_TAG_DESCRIPTION,
        input_model=GetFileAtTagInput,
        handler=_handler,
    )


class SearchPRsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package: str = Field(description="Bare PyPI package name.")
    from_version: str = Field(description="Start version of the upgrade window.")
    to_version: str = Field(description="Target version of the upgrade window.")
    query: str | None = Field(
        default=None,
        description="Optional keyword filter matched against PR title, body, and labels.",
    )
    label: str | None = Field(
        default=None,
        description="Optional case-insensitive GitHub label filter (e.g. 'breaking').",
    )
    repo_override: str | None = Field(
        default=None,
        description="Optional bare GitHub 'owner/repo' slug for live mode.",
    )
    limit: int = Field(
        default=10,
        ge=1,
        le=50,
        description="Maximum number of merged PR items to return per page.",
    )
    cursor: str | None = Field(
        default=None,
        description="Opaque pagination cursor returned in next_cursor from a previous call.",
    )


class PREvidenceItem(EvidenceItem):
    source_type: Literal["pr"] = "pr"
    number: int
    title: str
    body: str = ""
    merged_at: datetime | None = None
    labels: list[str] = Field(default_factory=list)
    author: str | None = None


class SearchPRsOutput(BaseModel):
    ok: Literal[True] = True
    package: str
    version_window: str
    source_mode: DataSourceMode
    items: list[PREvidenceItem] = Field(default_factory=list)
    total_items: int = Field(default=0, ge=0)
    truncated: bool = False
    next_cursor: str | None = None
    next_page_hint: str | None = None
    estimated_tokens: int = Field(default=0, ge=0)


class SearchIssuesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package: str = Field(description="Bare PyPI package name.")
    from_version: str = Field(description="Start version of the upgrade window.")
    to_version: str = Field(description="Target version of the upgrade window.")
    query: str | None = Field(
        default=None,
        description="Optional keyword filter matched against issue title, body, and labels.",
    )
    label: str | None = Field(
        default=None,
        description="Optional case-insensitive GitHub label filter (e.g. 'regression').",
    )
    state: Literal["all", "open", "closed"] = Field(
        default="all",
        description="Filter issues by GitHub state ('all', 'open', or 'closed').",
    )
    since: datetime | None = Field(
        default=None,
        description="Optional ISO-8601 UTC timestamp cutoff for issue creation time.",
    )
    after_release_only: bool = Field(
        default=True,
        description=(
            "When true and 'since' is omitted, return only issues created on or after the "
            "target release date (if known) to surface post-release regressions."
        ),
    )
    repo_override: str | None = Field(
        default=None,
        description="Optional bare GitHub 'owner/repo' slug for live mode.",
    )
    limit: int = Field(
        default=10,
        ge=1,
        le=50,
        description="Maximum number of issue items to return per page.",
    )
    cursor: str | None = Field(
        default=None,
        description="Opaque pagination cursor returned in next_cursor from a previous call.",
    )


class IssueEvidenceItem(EvidenceItem):
    source_type: Literal["issue"] = "issue"
    number: int
    title: str
    body: str = ""
    state: str
    created_at: datetime | None = None
    labels: list[str] = Field(default_factory=list)
    comments: int = 0


class SearchIssuesOutput(BaseModel):
    ok: Literal[True] = True
    package: str
    version_window: str
    source_mode: DataSourceMode
    release_cutoff: datetime | None = None
    items: list[IssueEvidenceItem] = Field(default_factory=list)
    total_items: int = Field(default=0, ge=0)
    truncated: bool = False
    next_cursor: str | None = None
    next_page_hint: str | None = None
    estimated_tokens: int = Field(default=0, ge=0)


SEARCH_PRS_DESCRIPTION = (
    "Search merged GitHub pull requests within a package upgrade window by optional keywords or "
    "labels.\n"
    "When to use: Use to uncover breaking changes, deprecations, or behavioral changes merged "
    "between from_version and to_version that may be missing from the changelog.\n"
    "When NOT to use: Do not use this for post-release user bug reports (use search_issues), "
    "official release notes (use list_releases), or semantic search across all sources (use "
    "search_code_context).\n"
    "Output fields: paginated items (each with evidence_id, source_type='pr', normalized url, "
    "snippet, untrusted=true, number, title, bounded body, merged_at, labels), total_items, "
    "truncated, next_cursor, and next_page_hint."
)

SEARCH_ISSUES_DESCRIPTION = (
    "Search GitHub issues opened after the target release to detect post-release regressions "
    "and upgrade breakage reported by users.\n"
    "When to use: Use to check for regressions, runtime errors, or compatibility issues reported "
    "after to_version shipped.\n"
    "When NOT to use: Do not use this to inspect merged code changes before the release (use "
    "search_prs or compare_versions) or official release notes (use list_releases).\n"
    "Output fields: release_cutoff, paginated items (each with evidence_id, source_type='issue', "
    "normalized url, snippet, untrusted=true, number, title, bounded body, state, created_at, "
    "labels, comments), total_items, truncated, next_cursor, and next_page_hint."
)


def _keyword_match_score(query: str | None, text: str) -> int:
    if not query or not query.strip():
        return 1
    terms = [t.lower() for t in query.split() if t.strip()]
    if not terms:
        return 1
    haystack = text.lower()
    return sum(1 for term in terms if term in haystack)


def _clip_pr_item(item: PREvidenceItem, budget_tokens: int) -> PREvidenceItem:
    body_budget = max(40, budget_tokens - 120)
    clipped, _ = clip_text_to_tokens(item.body, body_budget)
    return item.model_copy(update={"body": clipped})


def _clip_issue_item(item: IssueEvidenceItem, budget_tokens: int) -> IssueEvidenceItem:
    body_budget = max(40, budget_tokens - 120)
    clipped, _ = clip_text_to_tokens(item.body, body_budget)
    return item.model_copy(update={"body": clipped})


def _make_search_prs_spec(context: MCPServerContext) -> ToolSpec:
    async def _handler(raw: BaseModel) -> SearchPRsOutput:
        assert isinstance(raw, SearchPRsInput)
        offset = decode_cursor(raw.cursor)
        label_filter = raw.label.strip().lower() if raw.label else None

        case, used = await context.data_source.get_case(
            raw.package,
            raw.from_version,
            raw.to_version,
            repo_override=raw.repo_override,
        )
        window = case.sync_state.version_window

        scored: list[tuple[int, float, int, PREvidenceItem]] = []
        for pr in case.pull_requests:
            if label_filter and label_filter not in {lb.lower() for lb in pr.labels}:
                continue
            combined = f"{pr.title} {pr.body} {' '.join(pr.labels)}"
            match_score = _keyword_match_score(raw.query, combined)
            if match_score == 0:
                continue
            norm_url = normalize_url(pr.url)
            clean_body, _ = clip_text_to_tokens(pr.body, _MAX_PR_ISSUE_BODY_TOKENS)
            item = PREvidenceItem(
                evidence_id=make_evidence_id("pr", norm_url, window),
                url=norm_url,
                snippet=make_snippet(f"PR #{pr.number}: {pr.title} {pr.body}"),
                untrusted=True,
                number=pr.number,
                title=sanitize_upstream_text(pr.title),
                body=clean_body,
                merged_at=pr.merged_at,
                labels=[sanitize_upstream_text(lb) for lb in pr.labels],
                author=sanitize_upstream_text(pr.author) if pr.author else None,
            )
            ts = pr.merged_at.timestamp() if pr.merged_at else 0.0
            scored.append((match_score, ts, pr.number, item))

        scored.sort(key=lambda row: (-row[0], -row[1], -row[2]))
        ordered_items = [row[3] for row in scored]

        selected, truncated, next_cursor, next_hint, _ = pack_bounded_items(
            ordered_items,
            limit=raw.limit,
            offset=offset,
            max_tokens=context.max_response_tokens,
            clip_oversized_first=_clip_pr_item,
        )
        out = SearchPRsOutput(
            package=case.sync_state.package,
            version_window=window,
            source_mode=used,
            items=selected,
            total_items=len(ordered_items),
            truncated=truncated,
            next_cursor=next_cursor,
            next_page_hint=next_hint,
        )
        out.estimated_tokens = estimate_tokens_conservative(out.model_dump_json())
        return out

    return ToolSpec(
        name="search_prs",
        description=SEARCH_PRS_DESCRIPTION,
        input_model=SearchPRsInput,
        handler=_handler,
    )


def _make_search_issues_spec(context: MCPServerContext) -> ToolSpec:
    async def _handler(raw: BaseModel) -> SearchIssuesOutput:
        assert isinstance(raw, SearchIssuesInput)
        offset = decode_cursor(raw.cursor)
        label_filter = raw.label.strip().lower() if raw.label else None

        case, used = await context.data_source.get_case(
            raw.package,
            raw.from_version,
            raw.to_version,
            repo_override=raw.repo_override,
        )
        window = case.sync_state.version_window

        cutoff = raw.since
        if cutoff is None and raw.after_release_only:
            to_tag = case.sync_state.to_tag
            for rel in case.releases:
                if to_tag and rel.tag_name == to_tag and rel.published_at is not None:
                    cutoff = rel.published_at
                    break
            if cutoff is None:
                for ver in case.versions:
                    if ver.version == case.sync_state.to_version and ver.upload_time is not None:
                        cutoff = ver.upload_time
                        break

        scored: list[tuple[int, int, float, int, IssueEvidenceItem]] = []
        for issue in case.issues:
            if raw.state != "all" and issue.state.lower() != raw.state:
                continue
            if label_filter and label_filter not in {lb.lower() for lb in issue.labels}:
                continue
            if cutoff is not None and issue.created_at is not None and issue.created_at < cutoff:
                continue
            combined = f"{issue.title} {issue.body} {' '.join(issue.labels)}"
            match_score = _keyword_match_score(raw.query, combined)
            if match_score == 0:
                continue
            norm_url = normalize_url(issue.url)
            clean_body, _ = clip_text_to_tokens(issue.body, _MAX_PR_ISSUE_BODY_TOKENS)
            item = IssueEvidenceItem(
                evidence_id=make_evidence_id("issue", norm_url, window),
                url=norm_url,
                snippet=make_snippet(f"Issue #{issue.number}: {issue.title} {issue.body}"),
                untrusted=True,
                number=issue.number,
                title=sanitize_upstream_text(issue.title),
                body=clean_body,
                state=issue.state,
                created_at=issue.created_at,
                labels=[sanitize_upstream_text(lb) for lb in issue.labels],
                comments=issue.comments,
            )
            ts = issue.created_at.timestamp() if issue.created_at else 0.0
            scored.append((match_score, issue.comments, ts, issue.number, item))

        scored.sort(key=lambda row: (-row[0], -row[1], -row[2], -row[3]))
        ordered_items = [row[4] for row in scored]

        selected, truncated, next_cursor, next_hint, _ = pack_bounded_items(
            ordered_items,
            limit=raw.limit,
            offset=offset,
            max_tokens=context.max_response_tokens,
            clip_oversized_first=_clip_issue_item,
        )
        out = SearchIssuesOutput(
            package=case.sync_state.package,
            version_window=window,
            source_mode=used,
            release_cutoff=cutoff,
            items=selected,
            total_items=len(ordered_items),
            truncated=truncated,
            next_cursor=next_cursor,
            next_page_hint=next_hint,
        )
        out.estimated_tokens = estimate_tokens_conservative(out.model_dump_json())
        return out

    return ToolSpec(
        name="search_issues",
        description=SEARCH_ISSUES_DESCRIPTION,
        input_model=SearchIssuesInput,
        handler=_handler,
    )


class SearchCodeContextInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package: str = Field(description="Bare PyPI package name.")
    from_version: str = Field(description="Start version of the upgrade window.")
    to_version: str = Field(description="Target version of the upgrade window.")
    query: str = Field(
        min_length=1,
        description="Natural-language or symbol query (e.g. 'Client proxies removed').",
    )
    source_types: list[SourceType] | None = Field(
        default=None,
        description=(
            "Optional filter restricting chunk source types "
            "(release, changelog, compare, pr, issue)."
        ),
    )
    limit: int = Field(
        default=8,
        ge=1,
        le=30,
        description="Maximum number of ranked context chunks to return per page.",
    )
    cursor: str | None = Field(
        default=None,
        description="Opaque pagination cursor returned in next_cursor from a previous call.",
    )


class ContextChunkEvidenceItem(EvidenceItem):
    source_type: Literal["chunk"] = "chunk"
    chunk_id: str
    origin_source_type: SourceType
    title: str | None = None
    score: float
    content: str


class SearchCodeContextOutput(BaseModel):
    ok: Literal[True] = True
    package: str
    version_window: str
    retrieval_mode: RetrievalMode
    index_name: str
    items: list[ContextChunkEvidenceItem] = Field(default_factory=list)
    total_items: int = Field(default=0, ge=0)
    truncated: bool = False
    next_cursor: str | None = None
    next_page_hint: str | None = None
    estimated_tokens: int = Field(default=0, ge=0)


SEARCH_CODE_CONTEXT_DESCRIPTION = (
    "Run retrieval-backed search (default: hybrid vector + Postgres simple FTS with RRF, "
    "optionally reranked) over indexed evidence chunks filtered strictly to a package and "
    "version window.\n"
    "When to use: Use when searching across releases, changelogs, compares, PRs, and issues "
    "for a specific symbol, error message, deprecation, or behavioral topic.\n"
    "When NOT to use: Do not use this to resolve package metadata or tag mappings (use "
    "resolve_package), to list every changed file between tags (use compare_versions), or to "
    "read an exact source file at a tag (use get_file_at_tag).\n"
    "Output fields: retrieval_mode, index_name, paginated items (each with evidence_id, "
    "source_type='chunk', origin_source_type, normalized url, snippet, untrusted=true, chunk_id, "
    "score, bounded content), total_items, truncated, next_cursor, and next_page_hint."
)


def _clip_chunk_item(
    item: ContextChunkEvidenceItem,
    budget_tokens: int,
) -> ContextChunkEvidenceItem:
    content_budget = max(40, budget_tokens - 120)
    clipped, _ = clip_text_to_tokens(item.content, content_budget)
    return item.model_copy(update={"content": clipped})


def _make_search_code_context_spec(context: MCPServerContext) -> ToolSpec:
    async def _handler(raw: BaseModel) -> SearchCodeContextOutput:
        assert isinstance(raw, SearchCodeContextInput)
        offset = decode_cursor(raw.cursor)
        fetch_k = min(_MAX_RETRIEVAL_FETCH, max(offset + raw.limit + 1, 20))

        hits = context.data_source.search_code_context(
            raw.query,
            package=raw.package,
            from_version=raw.from_version,
            to_version=raw.to_version,
            top_k=fetch_k,
            source_types=raw.source_types,
        )
        window = f"{raw.from_version.strip()}..{raw.to_version.strip()}"

        items: list[ContextChunkEvidenceItem] = []
        for hit in hits:
            chunk = hit.chunk
            norm_url = normalize_url(chunk.url)
            clean_content, _ = clip_text_to_tokens(chunk.content, _MAX_CHUNK_CONTENT_TOKENS)
            items.append(
                ContextChunkEvidenceItem(
                    evidence_id=make_evidence_id("chunk", norm_url, window),
                    url=norm_url,
                    snippet=make_snippet(chunk.content),
                    untrusted=True,
                    chunk_id=chunk.chunk_id,
                    origin_source_type=chunk.source_type,
                    title=sanitize_upstream_text(chunk.title) if chunk.title else None,
                    score=round(float(hit.score), 6),
                    content=clean_content,
                )
            )

        selected, truncated, next_cursor, next_hint, _ = pack_bounded_items(
            items,
            limit=raw.limit,
            offset=offset,
            max_tokens=context.max_response_tokens,
            clip_oversized_first=_clip_chunk_item,
        )
        out = SearchCodeContextOutput(
            package=raw.package.strip(),
            version_window=window,
            retrieval_mode=context.data_source.retrieval_mode,
            index_name=context.data_source.index_name,
            items=selected,
            total_items=len(items),
            truncated=truncated,
            next_cursor=next_cursor,
            next_page_hint=next_hint,
        )
        out.estimated_tokens = estimate_tokens_conservative(out.model_dump_json())
        return out

    return ToolSpec(
        name="search_code_context",
        description=SEARCH_CODE_CONTEXT_DESCRIPTION,
        input_model=SearchCodeContextInput,
        handler=_handler,
    )


class GetUpgradeSignalsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package: str = Field(description="Bare PyPI package name.")
    from_version: str = Field(description="Start version of the upgrade window.")
    to_version: str = Field(description="Target version of the upgrade window.")
    include_metadata: bool = Field(
        default=True,
        description="Whether to run deterministic requires_python and requires_dist diffs.",
    )
    include_api_diff: bool = Field(
        default=True,
        description="Whether to run deterministic Python AST public API diff on changed .py files.",
    )
    view: Literal["signals", "symbols"] = Field(
        default="signals",
        description=(
            "Output view: 'signals' returns paginated deterministic findings; "
            "'symbols' returns paginated public API symbol names extracted by AST."
        ),
    )
    repo_override: str | None = Field(
        default=None,
        description="Optional bare GitHub 'owner/repo' slug for live mode.",
    )
    limit: int = Field(
        default=25,
        ge=1,
        le=200,
        description="Maximum number of deterministic signal findings or symbols per page.",
    )
    cursor: str | None = Field(
        default=None,
        description="Opaque pagination cursor returned in next_cursor from a previous call.",
    )


class SignalEvidenceItem(EvidenceItem):
    source_type: Literal["signal"] = "signal"
    untrusted: bool = False
    finding_id: str
    category: FindingCategory
    severity: Severity
    confidence: Confidence
    affected_symbols: list[str] = Field(default_factory=list)
    evidence_urls: list[str] = Field(default_factory=list)
    change_kind: str | None = None
    parameter_name: str | None = None
    title: str | None = None
    description: str


class SymbolGroundingEntry(BaseModel):
    symbol: str
    params: list[str] = Field(default_factory=list)
    uncaptured: bool = False


class GetUpgradeSignalsOutput(BaseModel):
    ok: Literal[True] = True
    package: str
    version_window: str
    source_mode: DataSourceMode
    view: Literal["signals", "symbols"] = "signals"
    metadata_complete: bool = True
    api_diff_complete: bool = True
    public_symbols_count: int = Field(default=0, ge=0)
    public_symbols: list[str] = Field(default_factory=list)
    symbol_entries: list[SymbolGroundingEntry] = Field(default_factory=list)
    coverage_notes: list[str] = Field(default_factory=list)
    items: list[SignalEvidenceItem] = Field(default_factory=list)
    total_items: int = Field(default=0, ge=0)
    truncated: bool = False
    next_cursor: str | None = None
    next_page_hint: str | None = None
    estimated_tokens: int = Field(default=0, ge=0)


GET_UPGRADE_SIGNALS_DESCRIPTION = (
    "Run deterministic, zero-LLM upgrade signals: PyPI metadata diff (requires_python drops and "
    "base requires_dist changes) and Python AST public API diff over changed .py files.\n"
    "When to use: Use to obtain high-precision deterministic breaking changes (dropped Python "
    "versions, dependency bound tightening, removed public symbols, parameter removals/renames/"
    "reordering, default changes, sync-to-async changes) with stable evidence_ids.\n"
    "When NOT to use: Do not use this to read prose release notes (use list_releases), changelogs "
    "(use get_changelog_section), or user-reported regressions (use search_issues).\n"
    "Output fields: metadata_complete, api_diff_complete, coverage_notes, paginated items (each "
    "with evidence_id, source_type='signal', normalized url, snippet, finding_id, category, "
    "severity, confidence, affected_symbols, description), total_items, truncated, next_cursor, "
    "and next_page_hint."
)


def _make_get_upgrade_signals_spec(context: MCPServerContext) -> ToolSpec:
    async def _handler(raw: BaseModel) -> GetUpgradeSignalsOutput:
        assert isinstance(raw, GetUpgradeSignalsInput)
        offset = decode_cursor(raw.cursor)
        signals = await context.data_source.get_upgrade_signals(
            raw.package,
            raw.from_version,
            raw.to_version,
            include_metadata=raw.include_metadata,
            include_api_diff=raw.include_api_diff,
            repo_override=raw.repo_override,
        )

        cov_notes: list[str] = []
        for note in (*signals.metadata_batch.coverage_notes, *signals.api_batch.coverage_notes):
            if note not in cov_notes:
                cov_notes.append(note)

        all_symbol_entries: list[SymbolGroundingEntry] = [
            SymbolGroundingEntry(
                symbol=sym,
                params=list(signals.api_batch.symbol_params.get(sym, [])),
                uncaptured=False,
            )
            for sym in signals.api_batch.public_symbols
        ]
        all_symbol_entries.extend(
            SymbolGroundingEntry(symbol=sym, params=[], uncaptured=True)
            for sym in signals.api_batch.uncaptured_symbols
        )

        if raw.view == "symbols":
            sym_budget = max(120, context.max_response_tokens - 320)
            window_entries = all_symbol_entries[offset : offset + raw.limit]
            selected_entries: list[SymbolGroundingEntry] = []
            used_sym_tokens = 0
            stopped_by_tokens = False
            for entry in window_entries:
                entry_tokens = estimate_tokens_conservative(entry.model_dump_json()) + 4
                if selected_entries and used_sym_tokens + entry_tokens > sym_budget:
                    stopped_by_tokens = True
                    break
                selected_entries.append(entry)
                used_sym_tokens += entry_tokens

            next_offset = offset + len(selected_entries)
            has_more = next_offset < len(all_symbol_entries) or stopped_by_tokens
            sym_next_cursor = (
                encode_cursor(next_offset) if next_offset < len(all_symbol_entries) else None
            )
            out = GetUpgradeSignalsOutput(
                package=signals.package,
                version_window=signals.version_window,
                source_mode=signals.source_mode_used,
                view="symbols",
                metadata_complete=signals.metadata_batch.complete,
                api_diff_complete=signals.api_batch.complete,
                public_symbols_count=len(all_symbol_entries),
                public_symbols=[],
                symbol_entries=selected_entries,
                coverage_notes=[],
                items=[],
                total_items=len(all_symbol_entries),
                truncated=has_more,
                next_cursor=sym_next_cursor,
                next_page_hint=(
                    f"More symbols available (offset {next_offset}/{len(all_symbol_entries)})."
                    if sym_next_cursor
                    else None
                ),
            )
            out.estimated_tokens = estimate_tokens_conservative(out.model_dump_json())
            return out

        ev_by_id = {
            ev.evidence_id: ev
            for ev in (*signals.metadata_batch.evidence, *signals.api_batch.evidence)
        }
        items: list[SignalEvidenceItem] = []
        for finding in (*signals.metadata_batch.findings, *signals.api_batch.findings):
            ev_id = finding.evidence_ids[0] if finding.evidence_ids else ""
            stored = ev_by_id.get(ev_id)
            url = (
                stored.url
                if stored is not None
                else (finding.evidence[0] if finding.evidence else "")
            )
            items.append(
                SignalEvidenceItem(
                    evidence_id=ev_id,
                    url=url,
                    snippet=stored.snippet
                    if stored is not None
                    else make_snippet(finding.description),
                    untrusted=False,
                    finding_id=finding.id,
                    category=finding.category,
                    severity=finding.severity,
                    confidence=finding.confidence,
                    affected_symbols=list(finding.affected_symbols),
                    evidence_urls=list(finding.evidence)
                    if finding.evidence
                    else ([url] if url else []),
                    change_kind=finding.change_kind,
                    parameter_name=finding.parameter_name,
                    title=stored.title if stored is not None else None,
                    description=finding.description,
                )
            )

        def _clip_signal_item(item: SignalEvidenceItem, budget: int) -> SignalEvidenceItem:
            # Ensure a grouped signal item with many symbols/URLs always makes forward progress.
            clipped_snippet, _ = clip_text_to_tokens(item.snippet, max(24, budget // 4))
            return item.model_copy(update={"snippet": clipped_snippet})

        page_cov_notes = cov_notes if offset == 0 else []
        cov_overhead = (
            estimate_tokens_conservative("\n".join(page_cov_notes)) if page_cov_notes else 0
        )
        # Reserve space for GetUpgradeSignalsOutput envelope fields + page coverage_notes.
        effective_budget = max(240, context.max_response_tokens - cov_overhead - 60)

        selected, truncated, next_cursor, next_hint, _ = pack_bounded_items(
            items,
            limit=raw.limit,
            offset=offset,
            max_tokens=effective_budget,
            clip_oversized_first=_clip_signal_item,
        )

        out = GetUpgradeSignalsOutput(
            package=signals.package,
            version_window=signals.version_window,
            source_mode=signals.source_mode_used,
            view="signals",
            metadata_complete=signals.metadata_batch.complete,
            api_diff_complete=signals.api_batch.complete,
            public_symbols_count=len(all_symbol_entries),
            public_symbols=[],
            coverage_notes=page_cov_notes,
            items=selected,
            total_items=len(items),
            truncated=truncated or signals.metadata_batch.truncated or signals.api_batch.truncated,
            next_cursor=next_cursor,
            next_page_hint=next_hint,
        )
        out.estimated_tokens = estimate_tokens_conservative(out.model_dump_json())
        return out

    return ToolSpec(
        name="get_upgrade_signals",
        description=GET_UPGRADE_SIGNALS_DESCRIPTION,
        input_model=GetUpgradeSignalsInput,
        handler=_handler,
    )


BundleSourceName = Literal["releases", "changelog", "compare", "prs", "issues"]


class GetEvidenceBundleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package: str = Field(description="Bare PyPI package name.")
    from_version: str = Field(description="Start version of the upgrade window.")
    to_version: str = Field(description="Target version of the upgrade window.")
    include_sources: list[BundleSourceName] | None = Field(
        default=None,
        description=(
            "Optional subset of sources to include "
            "('releases', 'changelog', 'compare', 'prs', 'issues'). Defaults to all."
        ),
    )
    repo_override: str | None = Field(
        default=None,
        description="Optional bare GitHub 'owner/repo' slug for live mode.",
    )
    limit: int = Field(
        default=15,
        ge=1,
        le=50,
        description="Maximum number of evidence bundle items to return per page.",
    )
    cursor: str | None = Field(
        default=None,
        description="Opaque pagination cursor returned in next_cursor from a previous call.",
    )


class BundleEvidenceItem(EvidenceItem):
    section: BundleSourceName
    title: str
    meta: dict[str, str] = Field(default_factory=dict)


class GetEvidenceBundleOutput(BaseModel):
    ok: Literal[True] = True
    package: str
    version_window: str
    source_mode: DataSourceMode
    coverage: Coverage
    counts_by_source: dict[str, int] = Field(default_factory=dict)
    items: list[BundleEvidenceItem] = Field(default_factory=list)
    total_items: int = Field(default=0, ge=0)
    truncated: bool = False
    next_cursor: str | None = None
    next_page_hint: str | None = None
    estimated_tokens: int = Field(default=0, ge=0)


GET_EVIDENCE_BUNDLE_DESCRIPTION = (
    "Return a single size-bounded, cited evidence bundle across compare summary, changelog "
    "sections, GitHub releases, merged PRs, and post-release issues, together with deterministic "
    "coverage metadata.\n"
    "When to use: Use in skill mode right after resolve_package and get_upgrade_signals to gather "
    "a compact overview of available sources with stable evidence_ids and coverage in one call.\n"
    "When NOT to use: Do not use when you need a full file diff (use compare_versions with "
    "view='file_diff'), a full source file (use get_file_at_tag), or targeted keyword search "
    "across PRs/issues (use search_prs / search_issues).\n"
    "Output fields: coverage (sources_found, sources_missing, is_low_coverage, "
    "low_coverage_reason, truncation_notes), counts_by_source, paginated items (each with "
    "section, title, evidence_id, source_type, url, snippet, meta, untrusted=true), total_items, "
    "truncated, next_cursor, and next_page_hint."
)


def _make_get_evidence_bundle_spec(context: MCPServerContext) -> ToolSpec:
    async def _handler(raw: BaseModel) -> GetEvidenceBundleOutput:
        assert isinstance(raw, GetEvidenceBundleInput)
        offset = decode_cursor(raw.cursor)
        case, mode_used = await context.data_source.get_case(
            raw.package,
            raw.from_version,
            raw.to_version,
            repo_override=raw.repo_override,
        )
        window = case.sync_state.version_window
        coverage = compute_coverage(case)
        requested = (
            set(raw.include_sources)
            if raw.include_sources is not None
            else {"compare", "changelog", "releases", "prs", "issues"}
        )

        by_section: dict[BundleSourceName, list[BundleEvidenceItem]] = {
            "compare": [],
            "changelog": [],
            "releases": [],
            "prs": [],
            "issues": [],
        }

        if "compare" in requested and case.compare_result is not None:
            cmp = case.compare_result
            cmp_url = normalize_url(cmp.url)
            top_files = ", ".join(
                f"{f.filename} (+{f.additions}/-{f.deletions})" for f in cmp.files[:8]
            )
            summary_text = (
                f"Compare {cmp.base_tag}...{cmp.head_tag}: "
                f"{cmp.total_commits} commit(s), {len(cmp.files)} changed file(s). "
                f"Top files: {top_files or 'none'}."
            )
            clipped, _ = clip_text_to_tokens(summary_text, _MAX_BUNDLE_SNIPPET_TOKENS)
            by_section["compare"].append(
                BundleEvidenceItem(
                    evidence_id=make_evidence_id("compare", cmp_url, window),
                    source_type="compare",
                    section="compare",
                    title=f"Compare {cmp.base_tag}...{cmp.head_tag}",
                    url=cmp_url,
                    snippet=clipped,
                    meta={
                        "total_commits": str(cmp.total_commits),
                        "changed_files": str(len(cmp.files)),
                    },
                    untrusted=True,
                )
            )

        if "changelog" in requested:
            for sec in case.changelog_sections:
                sec_url = normalize_url(sec.url)
                clean_body = sanitize_upstream_text(sec.body)
                clipped, _ = clip_text_to_tokens(clean_body, _MAX_BUNDLE_SNIPPET_TOKENS)
                by_section["changelog"].append(
                    BundleEvidenceItem(
                        evidence_id=make_evidence_id("changelog", sec_url, window),
                        source_type="changelog",
                        section="changelog",
                        title=f"{sec.source_path}: {sec.heading}",
                        url=sec_url,
                        snippet=clipped or make_snippet(sec.heading),
                        meta={"version_label": sec.version or ""},
                        untrusted=True,
                    )
                )

        if "releases" in requested:
            for rel in case.releases:
                rel_url = normalize_url(rel.url)
                clean_body = sanitize_upstream_text(rel.body)
                clipped, _ = clip_text_to_tokens(clean_body, _MAX_BUNDLE_SNIPPET_TOKENS)
                by_section["releases"].append(
                    BundleEvidenceItem(
                        evidence_id=make_evidence_id("release", rel_url, window),
                        source_type="release",
                        section="releases",
                        title=rel.name or rel.tag_name,
                        url=rel_url,
                        snippet=clipped or make_snippet(rel.name or rel.tag_name),
                        meta={
                            "tag": rel.tag_name,
                            "published_at": rel.published_at.isoformat()
                            if rel.published_at
                            else "",
                        },
                        untrusted=True,
                    )
                )

        if "prs" in requested:
            for pr in case.pull_requests:
                pr_url = normalize_url(pr.url)
                clean_body = sanitize_upstream_text(pr.body)
                clipped, _ = clip_text_to_tokens(
                    f"{pr.title}\n{clean_body}".strip(), _MAX_BUNDLE_SNIPPET_TOKENS
                )
                by_section["prs"].append(
                    BundleEvidenceItem(
                        evidence_id=make_evidence_id("pr", pr_url, window),
                        source_type="pr",
                        section="prs",
                        title=f"PR #{pr.number}: {pr.title}",
                        url=pr_url,
                        snippet=clipped,
                        meta={
                            "number": str(pr.number),
                            "labels": ",".join(pr.labels[:5]),
                        },
                        untrusted=True,
                    )
                )

        if "issues" in requested:
            for issue in case.issues:
                iss_url = normalize_url(issue.url)
                clean_body = sanitize_upstream_text(issue.body)
                clipped, _ = clip_text_to_tokens(
                    f"{issue.title}\n{clean_body}".strip(), _MAX_BUNDLE_SNIPPET_TOKENS
                )
                by_section["issues"].append(
                    BundleEvidenceItem(
                        evidence_id=make_evidence_id("issue", iss_url, window),
                        source_type="issue",
                        section="issues",
                        title=f"Issue #{issue.number}: {issue.title}",
                        url=iss_url,
                        snippet=clipped,
                        meta={
                            "number": str(issue.number),
                            "state": issue.state,
                        },
                        untrusted=True,
                    )
                )

        # Round-robin across sources so page 1 gives balanced visibility across every source type.
        ordered_sections: tuple[BundleSourceName, ...] = (
            "compare",
            "changelog",
            "releases",
            "prs",
            "issues",
        )
        interleaved: list[BundleEvidenceItem] = []
        max_len = max((len(by_section[s]) for s in ordered_sections), default=0)
        for idx in range(max_len):
            for sec_name in ordered_sections:
                bucket = by_section[sec_name]
                if idx < len(bucket):
                    interleaved.append(bucket[idx])

        def _clip_bundle_item(item: BundleEvidenceItem, budget: int) -> BundleEvidenceItem:
            clipped, _ = clip_text_to_tokens(item.snippet, max(24, budget // 2))
            return item.model_copy(update={"snippet": clipped})

        cov_overhead = estimate_tokens_conservative(coverage.model_dump_json())
        effective_budget = max(240, context.max_response_tokens - cov_overhead - 120)
        selected, truncated, next_cursor, next_hint, _ = pack_bounded_items(
            interleaved,
            limit=raw.limit,
            offset=offset,
            max_tokens=effective_budget,
            clip_oversized_first=_clip_bundle_item,
        )

        counts_by_source = {name: len(by_section[name]) for name in ordered_sections}
        out = GetEvidenceBundleOutput(
            package=case.sync_state.package,
            version_window=window,
            source_mode=mode_used,
            coverage=coverage,
            counts_by_source=counts_by_source,
            items=selected,
            total_items=len(interleaved),
            truncated=truncated or coverage.truncated,
            next_cursor=next_cursor,
            next_page_hint=next_hint,
        )
        out.estimated_tokens = estimate_tokens_conservative(out.model_dump_json())
        return out

    return ToolSpec(
        name="get_evidence_bundle",
        description=GET_EVIDENCE_BUNDLE_DESCRIPTION,
        input_model=GetEvidenceBundleInput,
        handler=_handler,
    )


class ScanImpactInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package: str = Field(description="Bare PyPI package name.")
    from_version: str = Field(description="Start version of the upgrade window.")
    to_version: str = Field(description="Target version of the upgrade window.")
    requirements_text: str | None = Field(
        default=None,
        description="Optional requirements.txt text (bounded to 64 KiB) to check version bounds.",
    )
    source_files: dict[str, str] | None = Field(
        default=None,
        description=(
            "Optional mapping of relative Python file paths to source code "
            "(max 20 files, 128 KiB total) for local deterministic AST impact scanning."
        ),
    )
    target_path: str | None = Field(
        default=None,
        description=(
            "Optional local file or directory path to scan deterministically via Python AST. "
            "Remote URLs and symlinks are rejected."
        ),
    )
    repo_override: str | None = Field(
        default=None,
        description="Optional bare GitHub 'owner/repo' slug for live mode.",
    )
    limit: int = Field(
        default=25,
        ge=1,
        le=100,
        description="Maximum number of affected-usage matches to return per page.",
    )
    cursor: str | None = Field(
        default=None,
        description="Opaque pagination cursor returned in next_cursor from a previous call.",
    )


class ImpactMatchItem(BaseModel):
    tier: Literal["affects_project", "uses_affected_symbol", "check_manually"]
    finding_id: str
    file_path: str
    line: int = Field(ge=1)
    symbol: str
    reason: str


class ScanImpactOutput(BaseModel):
    ok: Literal[True] = True
    package: str
    version_window: str
    source_mode: DataSourceMode
    signals_checked: int = Field(default=0, ge=0)
    dependency: DependencyMatch | None = None
    affects_you: list[ImpactMatchItem] = Field(default_factory=list)
    no_usage_found: list[str] = Field(default_factory=list)
    no_usage_incomplete_note: str | None = None
    coverage: ImpactScanCoverage
    limits_note: str
    total_items: int = Field(default=0, ge=0)
    truncated: bool = False
    next_cursor: str | None = None
    next_page_hint: str | None = None
    estimated_tokens: int = Field(default=0, ge=0)


SCAN_IMPACT_DESCRIPTION = (
    "Run a deterministic local AST and requirements impact scan against deterministic upgrade "
    "signals for a package version window, splitting results into affected usage and unaffected "
    "finding IDs without echoing user source code.\n"
    "When to use: Use after get_upgrade_signals when the user supplies requirements.txt text, "
    "Python source snippets, or a local project path to check which breaking API changes touch "
    "their codebase.\n"
    "When NOT to use: Do not use to fetch upstream GitHub docs or changelogs (use "
    "get_evidence_bundle); do not pass remote git/HTTP URLs as target_path.\n"
    "Output fields: signals_checked, dependency, paginated affects_you (tier, finding_id, "
    "file_path, line, symbol, reason), no_usage_found, no_usage_incomplete_note, coverage, "
    "limits_note, total_items, truncated, next_cursor, and next_page_hint."
)


def _scan_inline_impact(
    findings: list,
    *,
    package: str,
    to_version: str,
    requirements_text: str | None,
    source_files: dict[str, str] | None,
) -> ImpactResult:
    targets = _extract_finding_targets(findings)
    coverage = ImpactScanCoverage()
    hits = []
    symbol_hits = []
    manual_hits = []
    matched_ids: set[str] = set()

    dependency: DependencyMatch | None = None
    if requirements_text:
        reqs = parse_requirements_txt_text(requirements_text)
        dependency = check_target_dependency(
            reqs,
            package=package,
            to_version=to_version,
            source_file="requirements.txt",
        )

    for rel_path, content in sorted((source_files or {}).items()):
        if not rel_path.lower().endswith(".py"):
            continue
        try:
            f_hits, f_sym, f_manual, f_ids = scan_python_source(
                content, rel_path=rel_path, targets=targets
            )
        except SyntaxError:
            # Never log or echo SyntaxError.text (contains user source line).
            coverage.files_skipped += 1
            coverage.skipped_reasons["syntax_error"] = (
                coverage.skipped_reasons.get("syntax_error", 0) + 1
            )
            continue
        coverage.files_scanned += 1
        coverage.bytes_scanned += len(content.encode("utf-8"))
        hits.extend(f_hits)
        symbol_hits.extend(f_sym)
        manual_hits.extend(f_manual)
        matched_ids.update(f_ids)

    return _finalize_impact_result(
        target_label="submitted-files",
        dependency=dependency,
        hits=hits,
        symbol_hits=symbol_hits,
        manual_hits=manual_hits,
        matched_finding_ids=matched_ids,
        findings=findings,
        coverage=coverage,
    )


def _make_scan_impact_spec(context: MCPServerContext) -> ToolSpec:
    async def _handler(raw: BaseModel) -> ScanImpactOutput:
        assert isinstance(raw, ScanImpactInput)
        offset = decode_cursor(raw.cursor)
        has_inline = bool(raw.requirements_text or raw.source_files)
        if not has_inline and not raw.target_path:
            raise MCPToolError(
                "invalid_input",
                "Provide at least one of requirements_text, source_files, or target_path.",
                hint="Pass requirements_text, source_files, or a local target_path.",
            )
        if raw.requirements_text is not None:
            req_bytes = len(raw.requirements_text.encode("utf-8"))
            if req_bytes > _MAX_SCAN_REQUIREMENTS_BYTES:
                raise MCPToolError(
                    "invalid_input",
                    f"requirements_text exceeds max size ({_MAX_SCAN_REQUIREMENTS_BYTES} bytes).",
                )
        if raw.source_files is not None:
            if len(raw.source_files) > _MAX_SCAN_SOURCE_FILES:
                raise MCPToolError(
                    "invalid_input",
                    f"source_files exceeds max file count ({_MAX_SCAN_SOURCE_FILES}).",
                )
            total_bytes = sum(len(v.encode("utf-8")) for v in raw.source_files.values())
            if total_bytes > _MAX_SCAN_SOURCE_BYTES:
                raise MCPToolError(
                    "invalid_input",
                    f"source_files exceeds max total size ({_MAX_SCAN_SOURCE_BYTES} bytes).",
                )

        signals = await context.data_source.get_upgrade_signals(
            raw.package,
            raw.from_version,
            raw.to_version,
            repo_override=raw.repo_override,
        )
        all_findings = [*signals.metadata_batch.findings, *signals.api_batch.findings]

        if raw.target_path:
            if is_remote_scan_target(raw.target_path):
                raise MCPToolError(
                    "not_allowed",
                    "Remote URLs are not allowed in scan_impact target_path.",
                    hint="Provide a local directory/file path or inline source_files instead.",
                )
            try:
                result = scan_local_project(
                    raw.target_path,
                    package=raw.package,
                    to_version=raw.to_version,
                    findings=all_findings,
                )
            except ImpactScanError as exc:
                raise MCPToolError("invalid_input", str(exc)) from exc
        else:
            result = _scan_inline_impact(
                all_findings,
                package=raw.package,
                to_version=raw.to_version,
                requirements_text=raw.requirements_text,
                source_files=raw.source_files,
            )

        all_matches: list[ImpactMatchItem] = [
            *(
                ImpactMatchItem(
                    tier="affects_project",
                    finding_id=h.finding_id,
                    file_path=h.file_path,
                    line=h.line,
                    symbol=h.symbol,
                    reason=h.reason,
                )
                for h in result.affects_project
            ),
            *(
                ImpactMatchItem(
                    tier="uses_affected_symbol",
                    finding_id=h.finding_id,
                    file_path=h.file_path,
                    line=h.line,
                    symbol=h.symbol,
                    reason=h.reason,
                )
                for h in result.uses_affected_symbol
            ),
            *(
                ImpactMatchItem(
                    tier="check_manually",
                    finding_id=h.finding_id,
                    file_path=h.file_path,
                    line=h.line,
                    symbol=h.symbol,
                    reason=h.reason,
                )
                for h in result.check_manually
            ),
        ]

        bounded_no_usage = list(result.no_usage_found[:50])
        no_usage_truncated = len(result.no_usage_found) > len(bounded_no_usage)
        envelope_overhead = (
            estimate_tokens_conservative(result.coverage.model_dump_json())
            + estimate_tokens_conservative(result.limits_note)
            + estimate_tokens_conservative(",".join(bounded_no_usage))
            + 140
        )
        effective_budget = max(240, context.max_response_tokens - envelope_overhead)

        selected, truncated, next_cursor, next_hint, _ = pack_bounded_items(
            all_matches,
            limit=raw.limit,
            offset=offset,
            max_tokens=effective_budget,
        )

        out = ScanImpactOutput(
            package=signals.package,
            version_window=signals.version_window,
            source_mode=signals.source_mode_used,
            signals_checked=len(all_findings),
            dependency=result.dependency,
            affects_you=selected,
            no_usage_found=bounded_no_usage,
            no_usage_incomplete_note=result.no_usage_incomplete_note,
            coverage=result.coverage,
            limits_note=result.limits_note,
            total_items=len(all_matches),
            truncated=truncated or no_usage_truncated or result.coverage.capped,
            next_cursor=next_cursor,
            next_page_hint=next_hint,
        )
        out.estimated_tokens = estimate_tokens_conservative(out.model_dump_json())
        return out

    return ToolSpec(
        name="scan_impact",
        description=SCAN_IMPACT_DESCRIPTION,
        input_model=ScanImpactInput,
        handler=_handler,
    )


def build_all_tools(context: MCPServerContext) -> list[ToolSpec]:
    return [
        _make_resolve_package_spec(context),
        _make_list_releases_spec(context),
        _make_get_changelog_section_spec(context),
        _make_compare_versions_spec(context),
        _make_search_prs_spec(context),
        _make_search_issues_spec(context),
        _make_search_code_context_spec(context),
        _make_get_file_at_tag_spec(context),
        _make_get_upgrade_signals_spec(context),
        _make_get_evidence_bundle_spec(context),
        _make_scan_impact_spec(context),
    ]
