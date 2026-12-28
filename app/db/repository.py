from collections.abc import Sequence
from typing import Any, Protocol

from app.extras import require_psycopg
from app.ingestion.models import (
    ChangedFile,
    ChangelogSection,
    CommitSummary,
    CompareResult,
    IngestedCase,
    Issue,
    PackageVersion,
    PullRequest,
    Release,
    RepoRef,
    SyncState,
)


class IngestionStore(Protocol):
    def upsert_package(self, package: str, repo: RepoRef | None) -> None: ...
    def upsert_version(self, version: PackageVersion, version_window: str) -> None: ...
    def upsert_releases(self, releases: Sequence[Release]) -> None: ...
    def upsert_changelog_sections(self, sections: Sequence[ChangelogSection]) -> None: ...
    def upsert_compare_result(self, result: CompareResult) -> None: ...
    def upsert_pull_requests(self, prs: Sequence[PullRequest]) -> None: ...
    def upsert_issues(self, issues: Sequence[Issue]) -> None: ...
    def upsert_sync_state(self, state: SyncState) -> None: ...
    def get_sync_state(self, package: str, version_window: str) -> SyncState | None: ...
    def list_cases(self, package: str | None = None) -> list[tuple[str, str]]: ...
    def load_case_data(self, package: str, version_window: str) -> IngestedCase | None: ...


class InMemoryIngestionStore:
    """In-memory implementation of IngestionStore with matching primary-key upsert semantics."""

    def __init__(self) -> None:
        self.packages: dict[str, RepoRef | None] = {}
        self.versions: dict[tuple[str, str, str], PackageVersion] = {}
        self.releases: dict[tuple[str, str, str], Release] = {}
        self.changelog_sections: dict[tuple[str, str, str, str], ChangelogSection] = {}
        self.compare_results: dict[tuple[str, str], CompareResult] = {}
        self.pull_requests: dict[tuple[str, str, int], PullRequest] = {}
        self.issues: dict[tuple[str, str, int], Issue] = {}
        self.sync_states: dict[tuple[str, str], SyncState] = {}

    def upsert_package(self, package: str, repo: RepoRef | None) -> None:
        self.packages[package] = repo

    def upsert_version(self, version: PackageVersion, version_window: str) -> None:
        self.versions[(version.package, version.version, version_window)] = version

    def upsert_releases(self, releases: Sequence[Release]) -> None:
        for rel in releases:
            self.releases[(rel.package, rel.version_window, rel.tag_name)] = rel

    def upsert_changelog_sections(self, sections: Sequence[ChangelogSection]) -> None:
        for sec in sections:
            self.changelog_sections[
                (sec.package, sec.version_window, sec.source_path, sec.heading)
            ] = sec

    def upsert_compare_result(self, result: CompareResult) -> None:
        self.compare_results[(result.package, result.version_window)] = result

    def upsert_pull_requests(self, prs: Sequence[PullRequest]) -> None:
        for pr in prs:
            self.pull_requests[(pr.package, pr.version_window, pr.number)] = pr

    def upsert_issues(self, issues: Sequence[Issue]) -> None:
        for issue in issues:
            self.issues[(issue.package, issue.version_window, issue.number)] = issue

    def upsert_sync_state(self, state: SyncState) -> None:
        self.sync_states[(state.package, state.version_window)] = state

    def get_sync_state(self, package: str, version_window: str) -> SyncState | None:
        return self.sync_states.get((package, version_window))

    def list_cases(self, package: str | None = None) -> list[tuple[str, str]]:
        keys = [
            (pkg, window) for (pkg, window) in self.sync_states if package is None or pkg == package
        ]
        return sorted(keys)

    def load_case_data(self, package: str, version_window: str) -> IngestedCase | None:
        state = self.get_sync_state(package, version_window)
        if state is None:
            return None

        versions = sorted(
            (v for (p, _, w), v in self.versions.items() if p == package and w == version_window),
            key=lambda v: v.version,
        )
        releases = sorted(
            (r for (p, w, _), r in self.releases.items() if p == package and w == version_window),
            key=lambda r: r.tag_name,
        )
        sections = sorted(
            (
                s
                for (p, w, _, _), s in self.changelog_sections.items()
                if p == package and w == version_window
            ),
            key=lambda s: (s.source_path, s.heading),
        )
        compare = self.compare_results.get((package, version_window))
        prs = sorted(
            (
                pr
                for (p, w, _), pr in self.pull_requests.items()
                if p == package and w == version_window
            ),
            key=lambda pr: pr.number,
        )
        issues = sorted(
            (i for (p, w, _), i in self.issues.items() if p == package and w == version_window),
            key=lambda i: i.number,
        )
        return IngestedCase(
            sync_state=state,
            versions=versions,
            releases=releases,
            changelog_sections=sections,
            compare_result=compare,
            pull_requests=prs,
            issues=issues,
        )


class PostgresIngestionStore:
    def __init__(self, database_url: str) -> None:
        self._psycopg, _, self._dict_row, self._jsonb = require_psycopg("Postgres ingestion store")
        self._database_url = database_url

    def _connect(self) -> Any:
        return self._psycopg.connect(self._database_url, row_factory=self._dict_row)

    def upsert_package(self, package: str, repo: RepoRef | None) -> None:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO packages (name, repo_owner, repo_name, repo_url, updated_at)
                VALUES (%s, %s, %s, %s, now())
                ON CONFLICT (name) DO UPDATE SET
                    repo_owner = EXCLUDED.repo_owner,
                    repo_name = EXCLUDED.repo_name,
                    repo_url = EXCLUDED.repo_url,
                    updated_at = now()
                """,
                (
                    package,
                    repo.owner if repo else None,
                    repo.name if repo else None,
                    repo.url if repo else None,
                ),
            )
            conn.commit()

    def upsert_version(self, version: PackageVersion, version_window: str) -> None:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO versions (
                    package, version, version_window, requires_python, requires_dist,
                    upload_time, yanked, yanked_reason, project_urls, home_page, pypi_url
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (package, version, version_window) DO UPDATE SET
                    requires_python = EXCLUDED.requires_python,
                    requires_dist = EXCLUDED.requires_dist,
                    upload_time = EXCLUDED.upload_time,
                    yanked = EXCLUDED.yanked,
                    yanked_reason = EXCLUDED.yanked_reason,
                    project_urls = EXCLUDED.project_urls,
                    home_page = EXCLUDED.home_page,
                    pypi_url = EXCLUDED.pypi_url
                """,
                (
                    version.package,
                    version.version,
                    version_window,
                    version.requires_python,
                    self._jsonb(version.requires_dist),
                    version.upload_time,
                    version.yanked,
                    version.yanked_reason,
                    self._jsonb(version.project_urls),
                    version.home_page,
                    version.pypi_url,
                ),
            )
            conn.commit()

    def upsert_releases(self, releases: Sequence[Release]) -> None:
        if not releases:
            return
        with self._connect() as conn, conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO releases (
                    package, version_window, tag_name, name, body, url,
                    published_at, prerelease, draft
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (package, version_window, tag_name) DO UPDATE SET
                    name = EXCLUDED.name,
                    body = EXCLUDED.body,
                    url = EXCLUDED.url,
                    published_at = EXCLUDED.published_at,
                    prerelease = EXCLUDED.prerelease,
                    draft = EXCLUDED.draft
                """,
                [
                    (
                        rel.package,
                        rel.version_window,
                        rel.tag_name,
                        rel.name,
                        rel.body,
                        rel.url,
                        rel.published_at,
                        rel.prerelease,
                        rel.draft,
                    )
                    for rel in releases
                ],
            )
            conn.commit()

    def upsert_changelog_sections(self, sections: Sequence[ChangelogSection]) -> None:
        if not sections:
            return
        with self._connect() as conn, conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO changelog_sections (
                    package, version_window, source_path, heading, version, body, url
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (package, version_window, source_path, heading) DO UPDATE SET
                    version = EXCLUDED.version,
                    body = EXCLUDED.body,
                    url = EXCLUDED.url
                """,
                [
                    (
                        sec.package,
                        sec.version_window,
                        sec.source_path,
                        sec.heading,
                        sec.version,
                        sec.body,
                        sec.url,
                    )
                    for sec in sections
                ],
            )
            conn.commit()

    def upsert_compare_result(self, result: CompareResult) -> None:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO compare_results (
                    package, version_window, base_tag, head_tag, url, total_commits,
                    commits, files, commits_truncated, files_truncated
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (package, version_window) DO UPDATE SET
                    base_tag = EXCLUDED.base_tag,
                    head_tag = EXCLUDED.head_tag,
                    url = EXCLUDED.url,
                    total_commits = EXCLUDED.total_commits,
                    commits = EXCLUDED.commits,
                    files = EXCLUDED.files,
                    commits_truncated = EXCLUDED.commits_truncated,
                    files_truncated = EXCLUDED.files_truncated
                """,
                (
                    result.package,
                    result.version_window,
                    result.base_tag,
                    result.head_tag,
                    result.url,
                    result.total_commits,
                    self._jsonb([c.model_dump(mode="json") for c in result.commits]),
                    self._jsonb([f.model_dump(mode="json") for f in result.files]),
                    result.commits_truncated,
                    result.files_truncated,
                ),
            )
            conn.commit()

    def upsert_pull_requests(self, prs: Sequence[PullRequest]) -> None:
        if not prs:
            return
        with self._connect() as conn, conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO pull_requests (
                    package, version_window, number, title, body, url,
                    merged_at, labels, author
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (package, version_window, number) DO UPDATE SET
                    title = EXCLUDED.title,
                    body = EXCLUDED.body,
                    url = EXCLUDED.url,
                    merged_at = EXCLUDED.merged_at,
                    labels = EXCLUDED.labels,
                    author = EXCLUDED.author
                """,
                [
                    (
                        pr.package,
                        pr.version_window,
                        pr.number,
                        pr.title,
                        pr.body,
                        pr.url,
                        pr.merged_at,
                        self._jsonb(pr.labels),
                        pr.author,
                    )
                    for pr in prs
                ],
            )
            conn.commit()

    def upsert_issues(self, issues: Sequence[Issue]) -> None:
        if not issues:
            return
        with self._connect() as conn, conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO issues (
                    package, version_window, number, title, body, url, state,
                    created_at, updated_at, labels, comments
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (package, version_window, number) DO UPDATE SET
                    title = EXCLUDED.title,
                    body = EXCLUDED.body,
                    url = EXCLUDED.url,
                    state = EXCLUDED.state,
                    created_at = EXCLUDED.created_at,
                    updated_at = EXCLUDED.updated_at,
                    labels = EXCLUDED.labels,
                    comments = EXCLUDED.comments
                """,
                [
                    (
                        issue.package,
                        issue.version_window,
                        issue.number,
                        issue.title,
                        issue.body,
                        issue.url,
                        issue.state,
                        issue.created_at,
                        issue.updated_at,
                        self._jsonb(issue.labels),
                        issue.comments,
                    )
                    for issue in issues
                ],
            )
            conn.commit()

    def upsert_sync_state(self, state: SyncState) -> None:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO sync_state (
                    package, version_window, from_version, to_version,
                    repo_owner, repo_name, from_tag, to_tag,
                    from_tag_confidence, to_tag_confidence, status,
                    truncated, etags, notes, synced_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (package, version_window) DO UPDATE SET
                    from_version = EXCLUDED.from_version,
                    to_version = EXCLUDED.to_version,
                    repo_owner = EXCLUDED.repo_owner,
                    repo_name = EXCLUDED.repo_name,
                    from_tag = EXCLUDED.from_tag,
                    to_tag = EXCLUDED.to_tag,
                    from_tag_confidence = EXCLUDED.from_tag_confidence,
                    to_tag_confidence = EXCLUDED.to_tag_confidence,
                    status = EXCLUDED.status,
                    truncated = EXCLUDED.truncated,
                    etags = EXCLUDED.etags,
                    notes = EXCLUDED.notes,
                    synced_at = EXCLUDED.synced_at
                """,
                (
                    state.package,
                    state.version_window,
                    state.from_version,
                    state.to_version,
                    state.repo_owner,
                    state.repo_name,
                    state.from_tag,
                    state.to_tag,
                    state.from_tag_confidence,
                    state.to_tag_confidence,
                    state.status,
                    self._jsonb(state.truncated),
                    self._jsonb(state.etags),
                    self._jsonb(state.notes),
                    state.synced_at,
                ),
            )
            conn.commit()

    def get_sync_state(self, package: str, version_window: str) -> SyncState | None:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT package, from_version, to_version, version_window,
                       repo_owner, repo_name, from_tag, to_tag,
                       from_tag_confidence, to_tag_confidence, status,
                       truncated, etags, notes, synced_at
                FROM sync_state
                WHERE package = %s AND version_window = %s
                """,
                (package, version_window),
            )
            row = cur.fetchone()
        return SyncState.model_validate(row) if row is not None else None

    def list_cases(self, package: str | None = None) -> list[tuple[str, str]]:
        with self._connect() as conn, conn.cursor() as cur:
            if package is not None:
                cur.execute(
                    """
                    SELECT package, version_window
                    FROM sync_state
                    WHERE package = %s
                    ORDER BY package, version_window
                    """,
                    (package,),
                )
            else:
                cur.execute(
                    """
                    SELECT package, version_window
                    FROM sync_state
                    ORDER BY package, version_window
                    """
                )
            rows = cur.fetchall()
        return [(str(row["package"]), str(row["version_window"])) for row in rows]

    def load_case_data(self, package: str, version_window: str) -> IngestedCase | None:
        state = self.get_sync_state(package, version_window)
        if state is None:
            return None

        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT package, version, requires_python, requires_dist, upload_time,
                       yanked, yanked_reason, project_urls, home_page, pypi_url
                FROM versions
                WHERE package = %s AND version_window = %s
                ORDER BY version
                """,
                (package, version_window),
            )
            versions = [PackageVersion.model_validate(row) for row in cur.fetchall()]

            cur.execute(
                """
                SELECT package, version_window, tag_name, name, body, url,
                       published_at, prerelease, draft
                FROM releases
                WHERE package = %s AND version_window = %s
                ORDER BY tag_name
                """,
                (package, version_window),
            )
            releases = [Release.model_validate(row) for row in cur.fetchall()]

            cur.execute(
                """
                SELECT package, version_window, source_path, heading, version, body, url
                FROM changelog_sections
                WHERE package = %s AND version_window = %s
                ORDER BY source_path, heading
                """,
                (package, version_window),
            )
            sections = [ChangelogSection.model_validate(row) for row in cur.fetchall()]

            cur.execute(
                """
                SELECT package, version_window, base_tag, head_tag, url, total_commits,
                       commits, files, commits_truncated, files_truncated
                FROM compare_results
                WHERE package = %s AND version_window = %s
                """,
                (package, version_window),
            )
            compare_row = cur.fetchone()
            compare_result = (
                CompareResult(
                    package=str(compare_row["package"]),
                    version_window=str(compare_row["version_window"]),
                    base_tag=str(compare_row["base_tag"]),
                    head_tag=str(compare_row["head_tag"]),
                    url=str(compare_row["url"]),
                    total_commits=int(compare_row["total_commits"]),  # type: ignore[arg-type]
                    commits=[
                        CommitSummary.model_validate(c)
                        for c in compare_row["commits"]  # type: ignore[union-attr]
                    ],
                    files=[
                        ChangedFile.model_validate(f)
                        for f in compare_row["files"]  # type: ignore[union-attr]
                    ],
                    commits_truncated=bool(compare_row["commits_truncated"]),
                    files_truncated=bool(compare_row["files_truncated"]),
                )
                if compare_row is not None
                else None
            )

            cur.execute(
                """
                SELECT package, version_window, number, title, body, url,
                       merged_at, labels, author
                FROM pull_requests
                WHERE package = %s AND version_window = %s
                ORDER BY number
                """,
                (package, version_window),
            )
            prs = [PullRequest.model_validate(row) for row in cur.fetchall()]

            cur.execute(
                """
                SELECT package, version_window, number, title, body, url, state,
                       created_at, updated_at, labels, comments
                FROM issues
                WHERE package = %s AND version_window = %s
                ORDER BY number
                """,
                (package, version_window),
            )
            issues = [Issue.model_validate(row) for row in cur.fetchall()]

        return IngestedCase(
            sync_state=state,
            versions=versions,
            releases=releases,
            changelog_sections=sections,
            compare_result=compare_result,
            pull_requests=prs,
            issues=issues,
        )
