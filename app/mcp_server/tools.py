from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.agent.context import estimate_tokens_conservative
from app.mcp_server.data_source import DataSourceMode
from app.mcp_server.models import (
    EvidenceItem,
    clip_text_to_tokens,
    decode_cursor,
    make_evidence_id,
    make_snippet,
    pack_bounded_items,
)
from app.mcp_server.security import sanitize_upstream_text
from app.mcp_server.server import MCPServerContext, ToolSpec
from app.retrieval.urls import normalize_url

_MAX_RELEASE_BODY_TOKENS = 450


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


def build_all_tools(context: MCPServerContext) -> list[ToolSpec]:
    return [
        _make_resolve_package_spec(context),
        _make_list_releases_spec(context),
    ]
