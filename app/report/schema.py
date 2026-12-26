from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from app.impact.models import ImpactResult
from app.ingestion.models import IngestedCase

Verdict = Literal["low", "medium", "high", "unknown"]
Severity = Literal["low", "medium", "high"]
Confidence = Literal["low", "medium", "high"]
VerificationStatus = Literal["ran", "skipped"]
FindingVerificationStatus = Literal["supported", "unsupported", "unverified"]
GroundingStatus = Literal["grounded", "symbol_not_found", "cannot_check"]
SignalsStatus = Literal["ok", "unavailable", "disabled"]
FindingCategory = Literal[
    "api_removed",
    "signature_changed",
    "behavior_changed",
    "dependency_changed",
    "python_support_dropped",
    "config_changed",
    "deprecation",
    "other",
]

CORE_COVERAGE_SOURCES = ("mapped_tags", "releases", "changelog", "compare")


class Finding(BaseModel):
    id: str
    category: FindingCategory
    severity: Severity
    description: str
    affected_symbols: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    supporting_evidence: list[str] = Field(default_factory=list)
    supporting_evidence_ids: list[str] = Field(default_factory=list)
    confidence: Confidence = "medium"
    deterministic: bool = False
    change_kind: str | None = None
    parameter_name: str | None = None
    recorded_symbols: list[str] = Field(default_factory=list)
    unsupported: bool = False
    verification: FindingVerificationStatus | None = None
    verification_note: str | None = None
    grounding: GroundingStatus | None = None
    grounding_note: str | None = None
    consistency_error: str | None = None
    merged_from: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _sync_verification_flag(self) -> "Finding":
        if self.unsupported:
            self.verification = "unsupported"
        elif self.verification == "unsupported":
            self.unsupported = True
        return self


class Regression(BaseModel):
    url: str
    summary: str
    status: str = "unknown"
    evidence_id: str | None = None


class LargeFileChange(BaseModel):
    file_path: str
    description: str
    evidence: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)


class StepGrounding(BaseModel):
    index: int = Field(ge=0)
    step: str
    grounding: GroundingStatus
    missing_symbols: list[str] = Field(default_factory=list)
    cannot_check_symbols: list[str] = Field(default_factory=list)


class FindingSourceCounts(BaseModel):
    deterministic: int = Field(default=0, ge=0)
    llm: int = Field(default=0, ge=0)
    total: int = Field(default=0, ge=0)


def compute_finding_counts(findings: Sequence[Finding]) -> FindingSourceCounts:
    det = sum(1 for f in findings if f.deterministic)
    total = len(findings)
    return FindingSourceCounts(deterministic=det, llm=total - det, total=total)


class Coverage(BaseModel):
    sources_found: list[str] = Field(default_factory=list)
    sources_missing: list[str] = Field(default_factory=list)
    is_low_coverage: bool = False
    low_coverage_reason: str | None = None
    truncated: bool = False
    truncation_notes: list[str] = Field(default_factory=list)


class LLMReportDraft(BaseModel):
    """Structured payload returned by the LLM before deterministic coverage enforcement."""

    verdict: Verdict
    summary: str
    findings: list[Finding] = Field(default_factory=list)
    regressions: list[Regression] = Field(default_factory=list)
    recommended_steps: list[str] = Field(default_factory=list)
    not_found: list[str] = Field(default_factory=list)


class UpgradeReport(BaseModel):
    package: str
    from_version: str
    to_version: str
    mode: str = "unknown"
    verdict: Verdict
    summary: str
    verification: VerificationStatus = "skipped"
    verification_reason: str | None = None
    signals_status: SignalsStatus = "ok"
    signals_unavailable_reason: str | None = None
    finding_counts: FindingSourceCounts = Field(default_factory=FindingSourceCounts)
    findings: list[Finding] = Field(default_factory=list)
    large_file_changes: list[LargeFileChange] = Field(default_factory=list)
    regressions: list[Regression] = Field(default_factory=list)
    recommended_steps: list[str] = Field(default_factory=list)
    step_grounding: list[StepGrounding] = Field(default_factory=list)
    coverage: Coverage
    not_found: list[str] = Field(default_factory=list)
    impact: ImpactResult | None = None
    run_trace: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _sync_finding_counts(self) -> "UpgradeReport":
        self.finding_counts = compute_finding_counts(self.findings)
        return self


def compute_coverage_from_sources(
    availability: Mapping[str, bool],
    *,
    tags_mapped: bool,
    truncation_notes: Sequence[str] = (),
    consider_sources: Sequence[str] | None = None,
) -> Coverage:
    """Compute source coverage deterministically from per-source presence flags."""
    if consider_sources is not None:
        allowed = set(consider_sources)
        sources_found = [
            name for name, present in availability.items() if present and name in allowed
        ]
        sources_missing = [
            name for name, present in availability.items() if not present or name not in allowed
        ]
    else:
        sources_found = [name for name, present in availability.items() if present]
        sources_missing = [name for name, present in availability.items() if not present]

    missing_core = [src for src in CORE_COVERAGE_SOURCES if src not in sources_found]
    low_reasons: list[str] = []
    if not tags_mapped:
        low_reasons.append("version tags could not be mapped")
    if len(missing_core) >= 2:
        low_reasons.append(f"missing core sources: {', '.join(missing_core)}")

    all_truncation_notes = list(truncation_notes)
    is_low = bool(low_reasons)
    return Coverage(
        sources_found=sources_found,
        sources_missing=sources_missing,
        is_low_coverage=is_low,
        low_coverage_reason="; ".join(low_reasons) if low_reasons else None,
        truncated=bool(all_truncation_notes),
        truncation_notes=all_truncation_notes,
    )


def compute_coverage(
    case: IngestedCase,
    *,
    truncation_notes: Sequence[str] = (),
    consider_sources: Sequence[str] | None = None,
) -> Coverage:
    """Compute source coverage deterministically from ingested data."""
    state = case.sync_state
    tags_mapped = bool(state.from_tag and state.to_tag and state.status != "unmapped_tags")
    availability: dict[str, bool] = {
        "mapped_tags": tags_mapped,
        "releases": bool(case.releases),
        "changelog": bool(case.changelog_sections),
        "compare": case.compare_result is not None,
        "prs": bool(case.pull_requests),
        "issues": bool(case.issues),
    }

    all_truncation_notes = list(truncation_notes)
    for key, was_truncated in sorted(state.truncated.items()):
        if was_truncated:
            all_truncation_notes.append(f"Ingestion truncated {key} at configured window cap.")

    return compute_coverage_from_sources(
        availability,
        tags_mapped=tags_mapped,
        truncation_notes=all_truncation_notes,
        consider_sources=consider_sources,
    )


def enforce_coverage_rule(
    draft: LLMReportDraft,
    *,
    package: str,
    from_version: str,
    to_version: str,
    mode: str,
    coverage: Coverage,
    large_file_changes: Sequence[LargeFileChange] = (),
) -> UpgradeReport:
    """Enforce the low-coverage honesty rule in code regardless of model output."""
    verdict = draft.verdict
    summary = draft.summary.strip()
    if coverage.is_low_coverage:
        verdict = "unknown"
        reason = coverage.low_coverage_reason or "insufficient source coverage"
        note = f"Coverage is low ({reason}); verdict forced to unknown."
        if reason.lower() not in summary.lower():
            summary = f"{note} {summary}".strip() if summary else note

    return UpgradeReport(
        package=package,
        from_version=from_version,
        to_version=to_version,
        mode=mode,
        verdict=verdict,
        summary=summary,
        findings=draft.findings,
        large_file_changes=list(large_file_changes),
        regressions=draft.regressions,
        recommended_steps=draft.recommended_steps,
        coverage=coverage,
        not_found=draft.not_found,
    )
