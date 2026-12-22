from pydantic import BaseModel, Field

IMPACT_LIMITS_NOTE = (
    "Static AST analysis only: cannot detect dynamic imports, getattr/eval/exec usage, "
    "cross-module alias tracking beyond direct imports, or inferred runtime types."
)


class ImpactScanError(Exception):
    """Raised when an impact scan target is invalid or violates safety boundaries."""


class ImpactScanLimits(BaseModel):
    max_files: int = Field(default=200, ge=1)
    max_bytes_per_file: int = Field(default=262_144, ge=1024)
    max_total_bytes: int = Field(default=5_000_000, ge=1024)


class DependencyMatch(BaseModel):
    package: str
    direct: bool = False
    specifier: str | None = None
    pinned_version: str | None = None
    extras: list[str] = Field(default_factory=list)
    source_file: str | None = None
    target_version_allowed: bool | None = None
    range_warning: str | None = None


class ImpactHit(BaseModel):
    """Privacy-safe impact match: stores only finding id, relative path, line, symbol, reason."""

    finding_id: str
    file_path: str
    line: int = Field(ge=1)
    symbol: str
    reason: str


class ImpactScanCoverage(BaseModel):
    files_scanned: int = Field(default=0, ge=0)
    files_skipped: int = Field(default=0, ge=0)
    bytes_scanned: int = Field(default=0, ge=0)
    capped: bool = False
    cap_reason: str | None = None
    incomplete: bool = False
    incomplete_reasons: list[str] = Field(default_factory=list)
    skipped_reasons: dict[str, int] = Field(default_factory=dict)


class ImpactResult(BaseModel):
    target: str
    dependency: DependencyMatch | None = None
    affects_project: list[ImpactHit] = Field(default_factory=list)
    uses_affected_symbol: list[ImpactHit] = Field(default_factory=list)
    check_manually: list[ImpactHit] = Field(default_factory=list)
    no_usage_found: list[str] = Field(default_factory=list)
    no_usage_incomplete_note: str | None = None
    limits_note: str = IMPACT_LIMITS_NOTE
    coverage: ImpactScanCoverage = Field(default_factory=ImpactScanCoverage)
