from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.report.schema import UpgradeReport, Verdict

JobStatus = Literal["queued", "running", "completed", "failed"]


class ErrorDetail(BaseModel):
    code: str
    message: str
    hint: str | None = None


class ErrorResponse(BaseModel):
    error: ErrorDetail


class CreateReportRequest(BaseModel):
    package: str = Field(min_length=1, max_length=128)
    from_version: str = Field(min_length=1, max_length=64)
    to_version: str = Field(min_length=1, max_length=64)
    repo: str | None = Field(default=None, max_length=256)
    requirements_text: str | None = Field(default=None)
    source_files: dict[str, str] | None = Field(default=None)
    store_impact: bool = Field(
        default=False,
        description="Opt-in to include impact match locations on the stored report permalink.",
    )
    signals_enabled: bool = Field(default=True)


class JobCreatedResponse(BaseModel):
    id: str
    status: JobStatus
    mode: Literal["agent", "signals-only"]
    notice: str | None = None
    created_at: datetime
    status_url: str
    events_url: str
    permalink_url: str
    badge_url: str


class JobStatusResponse(BaseModel):
    id: str
    package: str
    from_version: str
    to_version: str
    status: JobStatus
    mode: Literal["agent", "signals-only"]
    notice: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str | None = None
    report: UpgradeReport | None = None
    permalink_url: str
    badge_url: str


class GallerySummaryItem(BaseModel):
    slug: str
    package: str
    from_version: str
    to_version: str
    verdict: Verdict
    mode: str
    finding_count: int
    generated_at: str
    summary: str
    permalink_url: str
    badge_url: str
    api_url: str


class GalleryListResponse(BaseModel):
    items: list[GallerySummaryItem]
    total: int


class GalleryDetailResponse(BaseModel):
    slug: str
    generated_at: str
    permalink_url: str
    badge_url: str
    report: UpgradeReport


class ModelsResponse(BaseModel):
    provider: str = "openrouter"
    self_host: bool
    cache_hit: bool
    stale: bool
    models: list[dict[str, Any]]
    providers: list[dict[str, str]]


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    version: str
    mode: Literal["hosted", "self-host"]
    gallery_count: int
    queue_depth: int
    active_jobs: int
