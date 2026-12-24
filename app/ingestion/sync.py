from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, Field

from app.db.repository import IngestionStore
from app.ingestion.changelog import discover_and_slice_changelogs, extract_version_from_heading
from app.ingestion.exceptions import RepoResolutionError
from app.ingestion.github_client import GitHubClient, parse_github_datetime
from app.ingestion.models import (
    ChangedFile,
    CommitSummary,
    CompareResult,
    Issue,
    PackageVersion,
    PullRequest,
    Release,
    RepoRef,
    SyncState,
    TagMatch,
)
from app.ingestion.pypi_client import PyPIClient
from app.ingestion.repo_resolver import resolve_github_repo_cached
from app.ingestion.version_mapper import map_version_window

if TYPE_CHECKING:
    from app.memory.store import MemoryStore


class SyncLimits(BaseModel):
    max_commits: int = Field(default=250, ge=1)
    max_files: int = Field(default=300, ge=1)
    max_prs: int = Field(default=200, ge=1)
    max_issues: int = Field(default=200, ge=1)
    post_release_issue_window_days: int = Field(default=90, ge=1)
    max_issue_pages: int = Field(default=10, ge=1)
    max_releases: int = Field(default=200, ge=1)
    max_tags: int = Field(default=500, ge=1)


class SyncSummary(BaseModel):
    package: str
    from_version: str
    to_version: str
    version_window: str
    repo: RepoRef | None = None
    from_tag: TagMatch
    to_tag: TagMatch
    status: Literal["complete", "partial", "unmapped_tags"]
    releases_count: int = 0
    changelog_sections_count: int = 0
    commits_count: int = 0
    files_count: int = 0
    prs_count: int = 0
    issues_count: int = 0
    truncated: dict[str, bool] = Field(default_factory=dict)
    not_modified_hits: int = 0
    notes: list[str] = Field(default_factory=list)


def _to_release_models(
    raw_releases: list[dict[str, Any]],
    *,
    package: str,
    version_window: str,
    from_version: str,
    to_version: str,
    from_tag: str | None,
    to_tag: str | None,
) -> list[Release]:
    try:
        from_v = Version(from_version)
        to_v = Version(to_version)
        lower_v, upper_v = (from_v, to_v) if from_v <= to_v else (to_v, from_v)
    except InvalidVersion:
        lower_v = None
        upper_v = None

    selected: list[Release] = []
    for item in raw_releases:
        tag_name = str(item.get("tag_name") or "").strip()
        if not tag_name:
            continue
        include = False
        if to_tag and tag_name == to_tag:
            include = True
        elif from_tag and tag_name == from_tag:
            include = False
        elif lower_v is not None and upper_v is not None:
            extracted = extract_version_from_heading(tag_name)
            if extracted is not None:
                try:
                    ver = Version(extracted)
                    include = lower_v < ver <= upper_v
                except InvalidVersion:
                    include = False
        if not include:
            continue

        selected.append(
            Release(
                package=package,
                version_window=version_window,
                tag_name=tag_name,
                name=item.get("name") or None,
                body=item.get("body") or "",
                url=str(item.get("html_url") or ""),
                published_at=parse_github_datetime(
                    item.get("published_at") or item.get("created_at")
                ),
                prerelease=bool(item.get("prerelease", False)),
                draft=bool(item.get("draft", False)),
            )
        )
    return selected


def _to_compare_model(
    payload: dict[str, Any],
    *,
    package: str,
    version_window: str,
    base_tag: str,
    head_tag: str,
    commits_truncated: bool,
    files_truncated: bool,
) -> CompareResult:
    commits: list[CommitSummary] = []
    for entry in payload.get("commits") or []:
        commit_obj = entry.get("commit") or {}
        author_obj = commit_obj.get("author") or {}
        commits.append(
            CommitSummary(
                sha=str(entry.get("sha") or ""),
                message=str(commit_obj.get("message") or ""),
                author=author_obj.get("name") or (entry.get("author") or {}).get("login"),
                committed_at=parse_github_datetime(author_obj.get("date")),
                url=str(entry.get("html_url") or ""),
            )
        )

    files: list[ChangedFile] = []
    for entry in payload.get("files") or []:
        files.append(
            ChangedFile(
                filename=str(entry.get("filename") or ""),
                status=str(entry.get("status") or "modified"),
                additions=int(entry.get("additions", 0)),
                deletions=int(entry.get("deletions", 0)),
                changes=int(entry.get("changes", 0)),
                patch=entry.get("patch"),
            )
        )

    return CompareResult(
        package=package,
        version_window=version_window,
        base_tag=base_tag,
        head_tag=head_tag,
        url=str(payload.get("html_url") or ""),
        total_commits=int(payload.get("total_commits", len(commits))),
        commits=commits,
        files=files,
        commits_truncated=commits_truncated,
        files_truncated=files_truncated,
    )


def _to_pr_models(
    raw_prs: list[dict[str, Any]],
    *,
    package: str,
    version_window: str,
) -> list[PullRequest]:
    return [
        PullRequest(
            package=package,
            version_window=version_window,
            number=int(pr["number"]),
            title=str(pr.get("title") or ""),
            body=pr.get("body") or "",
            url=str(pr.get("html_url") or ""),
            merged_at=parse_github_datetime(pr.get("merged_at")),
            labels=[
                str(lbl.get("name"))
                for lbl in (pr.get("labels") or [])
                if isinstance(lbl, dict) and lbl.get("name")
            ],
            author=(pr.get("user") or {}).get("login"),
        )
        for pr in raw_prs
    ]


def _to_issue_models(
    raw_issues: list[dict[str, Any]],
    *,
    package: str,
    version_window: str,
) -> list[Issue]:
    return [
        Issue(
            package=package,
            version_window=version_window,
            number=int(item["number"]),
            title=str(item.get("title") or ""),
            body=item.get("body") or "",
            url=str(item.get("html_url") or ""),
            state=str(item.get("state") or "open"),
            created_at=parse_github_datetime(item.get("created_at")),
            updated_at=parse_github_datetime(item.get("updated_at")),
            labels=[
                str(lbl.get("name"))
                for lbl in (item.get("labels") or [])
                if isinstance(lbl, dict) and lbl.get("name")
            ],
            comments=int(item.get("comments", 0)),
        )
        for item in raw_issues
    ]


def _resolve_repo_from_pair(
    from_meta: PackageVersion,
    to_meta: PackageVersion,
    repo_override: str | None,
    *,
    memory_store: "MemoryStore | None" = None,
) -> RepoRef:
    try:
        return resolve_github_repo_cached(
            to_meta,
            cache=memory_store,
            repo_override=repo_override,
        )
    except RepoResolutionError:
        if repo_override is not None:
            raise
        return resolve_github_repo_cached(from_meta, cache=memory_store)


def _find_release_published_at(
    raw_releases: list[dict[str, Any]],
    tag_name: str,
) -> datetime | None:
    for rel in raw_releases:
        if rel.get("tag_name") == tag_name:
            return parse_github_datetime(rel.get("published_at") or rel.get("created_at"))
    return None


class SyncService:
    def __init__(
        self,
        *,
        pypi: PyPIClient,
        github: GitHubClient,
        store: IngestionStore,
        limits: SyncLimits | None = None,
        memory_store: "MemoryStore | None" = None,
    ) -> None:
        self._pypi = pypi
        self._github = github
        self._store = store
        self._limits = limits or SyncLimits()
        self._memory_store = memory_store

    async def sync(
        self,
        package: str,
        from_version: str,
        to_version: str,
        *,
        repo_override: str | None = None,
    ) -> SyncSummary:
        version_window = f"{from_version}..{to_version}"
        existing_state = self._store.get_sync_state(package, version_window)
        if existing_state and existing_state.etags:
            self._github.etags.update(existing_state.etags)
        hits_before = self._github.not_modified_hits

        from_meta, to_meta = await self._pypi.fetch_version_pair(
            package,
            from_version,
            to_version,
        )
        repo = _resolve_repo_from_pair(
            from_meta,
            to_meta,
            repo_override,
            memory_store=self._memory_store,
        )

        self._store.upsert_package(package, repo)
        self._store.upsert_version(from_meta, version_window)
        self._store.upsert_version(to_meta, version_window)

        truncated: dict[str, bool] = dict(existing_state.truncated) if existing_state else {}
        notes: list[str] = []

        can_reuse_tags = (
            existing_state is not None
            and existing_state.repo_owner == repo.owner
            and existing_state.repo_name == repo.name
            and existing_state.from_tag is not None
            and existing_state.to_tag is not None
        )

        releases_res = await self._github.list_releases(
            repo.owner,
            repo.name,
            max_releases=self._limits.max_releases,
            use_etag=can_reuse_tags,
        )
        if not releases_res.not_modified:
            truncated["releases"] = releases_res.truncated

        if can_reuse_tags and existing_state is not None:
            from_match = TagMatch(
                version=from_version,
                tag=existing_state.from_tag,
                matched=True,
                confidence=("high" if existing_state.from_tag_confidence == "high" else "medium"),
                strategy="cached",
            )
            to_match = TagMatch(
                version=to_version,
                tag=existing_state.to_tag,
                matched=True,
                confidence=("high" if existing_state.to_tag_confidence == "high" else "medium"),
                strategy="cached",
            )
        else:
            tags, tags_truncated = await self._github.list_tags(
                repo.owner,
                repo.name,
                max_tags=self._limits.max_tags,
            )
            truncated["tags"] = tags_truncated
            release_tags = [str(r["tag_name"]) for r in releases_res.items if r.get("tag_name")]
            from_match, to_match = map_version_window(
                package,
                from_version,
                to_version,
                tags,
                release_tags,
            )

        if not from_match.matched or not to_match.matched:
            if not from_match.matched:
                notes.append(
                    from_match.reason or f"Could not map from-version {from_version!r} to a tag."
                )
            if not to_match.matched:
                notes.append(
                    to_match.reason or f"Could not map to-version {to_version!r} to a tag."
                )
            state = SyncState(
                package=package,
                from_version=from_version,
                to_version=to_version,
                version_window=version_window,
                repo_owner=repo.owner,
                repo_name=repo.name,
                from_tag=from_match.tag,
                to_tag=to_match.tag,
                from_tag_confidence=from_match.confidence,
                to_tag_confidence=to_match.confidence,
                status="unmapped_tags",
                truncated=truncated,
                etags=dict(self._github.etags),
                notes=notes,
                synced_at=datetime.now(UTC),
            )
            self._store.upsert_sync_state(state)
            return SyncSummary(
                package=package,
                from_version=from_version,
                to_version=to_version,
                version_window=version_window,
                repo=repo,
                from_tag=from_match,
                to_tag=to_match,
                status="unmapped_tags",
                truncated=truncated,
                not_modified_hits=self._github.not_modified_hits - hits_before,
                notes=notes,
            )

        assert from_match.tag is not None and to_match.tag is not None

        if not releases_res.not_modified:
            release_models = _to_release_models(
                releases_res.items,
                package=package,
                version_window=version_window,
                from_version=from_version,
                to_version=to_version,
                from_tag=from_match.tag,
                to_tag=to_match.tag,
            )
            self._store.upsert_releases(release_models)

        compare_res = await self._github.compare_tags(
            repo.owner,
            repo.name,
            from_match.tag,
            to_match.tag,
            max_commits=self._limits.max_commits,
            max_files=self._limits.max_files,
        )
        if not compare_res.not_modified and compare_res.data is not None:
            truncated["commits"] = compare_res.commits_truncated
            truncated["files"] = compare_res.files_truncated
            compare_model = _to_compare_model(
                compare_res.data,
                package=package,
                version_window=version_window,
                base_tag=from_match.tag,
                head_tag=to_match.tag,
                commits_truncated=compare_res.commits_truncated,
                files_truncated=compare_res.files_truncated,
            )
            self._store.upsert_compare_result(compare_model)

        reuse_changelogs = (
            can_reuse_tags
            and existing_state is not None
            and existing_state.status in {"complete", "partial"}
        )
        if not reuse_changelogs:
            sections = await discover_and_slice_changelogs(
                self._github,
                repo.owner,
                repo.name,
                to_match.tag,
                package=package,
                from_version=from_version,
                to_version=to_version,
            )
            self._store.upsert_changelog_sections(sections)

        window_start = (
            _find_release_published_at(releases_res.items, from_match.tag) or from_meta.upload_time
        )
        window_end = (
            _find_release_published_at(releases_res.items, to_match.tag) or to_meta.upload_time
        )

        prs_res = await self._github.list_merged_prs(
            repo.owner,
            repo.name,
            since=window_start,
            until=window_end,
            max_prs=self._limits.max_prs,
        )
        if not prs_res.not_modified:
            truncated["prs"] = prs_res.truncated
            self._store.upsert_pull_requests(
                _to_pr_models(
                    prs_res.items,
                    package=package,
                    version_window=version_window,
                )
            )

        issues_res = await self._github.list_post_release_issues(
            repo.owner,
            repo.name,
            since=window_end,
            window_days=self._limits.post_release_issue_window_days,
            max_issues=self._limits.max_issues,
            max_pages=self._limits.max_issue_pages,
        )
        if not issues_res.not_modified:
            truncated["issues"] = issues_res.truncated
            self._store.upsert_issues(
                _to_issue_models(
                    issues_res.items,
                    package=package,
                    version_window=version_window,
                )
            )

        status: Literal["complete", "partial"] = (
            "partial" if any(truncated.values()) else "complete"
        )
        if any(truncated.values()):
            truncated_keys = ", ".join(sorted(k for k, v in truncated.items() if v))
            notes.append(f"Window limits applied; truncated: {truncated_keys}.")

        state = SyncState(
            package=package,
            from_version=from_version,
            to_version=to_version,
            version_window=version_window,
            repo_owner=repo.owner,
            repo_name=repo.name,
            from_tag=from_match.tag,
            to_tag=to_match.tag,
            from_tag_confidence=from_match.confidence,
            to_tag_confidence=to_match.confidence,
            status=status,
            truncated=truncated,
            etags=dict(self._github.etags),
            notes=notes,
            synced_at=datetime.now(UTC),
        )
        self._store.upsert_sync_state(state)

        loaded = self._store.load_case_data(package, version_window)
        return SyncSummary(
            package=package,
            from_version=from_version,
            to_version=to_version,
            version_window=version_window,
            repo=repo,
            from_tag=from_match,
            to_tag=to_match,
            status=status,
            releases_count=len(loaded.releases) if loaded else 0,
            changelog_sections_count=len(loaded.changelog_sections) if loaded else 0,
            commits_count=len(loaded.compare_result.commits)
            if loaded and loaded.compare_result
            else 0,
            files_count=len(loaded.compare_result.files) if loaded and loaded.compare_result else 0,
            prs_count=len(loaded.pull_requests) if loaded else 0,
            issues_count=len(loaded.issues) if loaded else 0,
            truncated=truncated,
            not_modified_hits=self._github.not_modified_hits - hits_before,
            notes=notes,
        )
