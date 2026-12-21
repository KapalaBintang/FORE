from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class PackageVersion(BaseModel):
    package: str
    version: str
    requires_python: str | None = None
    requires_dist: list[str] = Field(default_factory=list)
    upload_time: datetime | None = None
    yanked: bool = False
    yanked_reason: str | None = None
    project_urls: dict[str, str] = Field(default_factory=dict)
    home_page: str | None = None
    pypi_url: str


class RepoRef(BaseModel):
    owner: str
    name: str
    source: Literal["override", "project_urls", "home_page", "cache"]
    url: str

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"


class TagMatch(BaseModel):
    version: str
    tag: str | None = None
    matched: bool
    confidence: Literal["high", "medium", "none"]
    strategy: str
    reason: str | None = None


class Release(BaseModel):
    package: str
    version_window: str
    tag_name: str
    name: str | None = None
    body: str = ""
    url: str
    published_at: datetime | None = None
    prerelease: bool = False
    draft: bool = False


class ChangelogSection(BaseModel):
    package: str
    version_window: str
    source_path: str
    heading: str
    version: str | None = None
    body: str
    url: str


class CommitSummary(BaseModel):
    sha: str
    message: str
    author: str | None = None
    committed_at: datetime | None = None
    url: str


class ChangedFile(BaseModel):
    filename: str
    status: str
    additions: int = 0
    deletions: int = 0
    changes: int = 0
    patch: str | None = None


class CompareResult(BaseModel):
    package: str
    version_window: str
    base_tag: str
    head_tag: str
    url: str
    total_commits: int = 0
    commits: list[CommitSummary] = Field(default_factory=list)
    files: list[ChangedFile] = Field(default_factory=list)
    commits_truncated: bool = False
    files_truncated: bool = False


class PullRequest(BaseModel):
    package: str
    version_window: str
    number: int
    title: str
    body: str = ""
    url: str
    merged_at: datetime | None = None
    labels: list[str] = Field(default_factory=list)
    author: str | None = None


class Issue(BaseModel):
    package: str
    version_window: str
    number: int
    title: str
    body: str = ""
    url: str
    state: str
    created_at: datetime | None = None
    updated_at: datetime | None = None
    labels: list[str] = Field(default_factory=list)
    comments: int = 0


class SyncState(BaseModel):
    package: str
    from_version: str
    to_version: str
    version_window: str
    repo_owner: str | None = None
    repo_name: str | None = None
    from_tag: str | None = None
    to_tag: str | None = None
    from_tag_confidence: str = "none"
    to_tag_confidence: str = "none"
    status: Literal["complete", "partial", "unmapped_tags"]
    truncated: dict[str, bool] = Field(default_factory=dict)
    etags: dict[str, str] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)
    synced_at: datetime


class SnapshotFileContent(BaseModel):
    path: str
    from_ref: str | None = None
    to_ref: str | None = None
    from_content: str | None = None
    to_content: str | None = None
    from_url: str | None = None
    to_url: str | None = None
    truncated: bool = False
    note: str | None = None


class IngestedCase(BaseModel):
    sync_state: SyncState
    versions: list[PackageVersion] = Field(default_factory=list)
    releases: list[Release] = Field(default_factory=list)
    changelog_sections: list[ChangelogSection] = Field(default_factory=list)
    compare_result: CompareResult | None = None
    pull_requests: list[PullRequest] = Field(default_factory=list)
    issues: list[Issue] = Field(default_factory=list)
    snapshot_schema_version: int = 1
    changed_file_contents: list[SnapshotFileContent] = Field(default_factory=list)
    file_contents_truncated: bool = False
    file_contents_note: str | None = None
