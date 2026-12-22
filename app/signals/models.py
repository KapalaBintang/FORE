from pydantic import BaseModel, Field

from app.agent.evidence_store import StoredEvidence
from app.report.schema import Finding


class SignalBatch(BaseModel):
    """Deterministic findings, registered signal evidence, and coverage notes."""

    findings: list[Finding] = Field(default_factory=list)
    evidence: list[StoredEvidence] = Field(default_factory=list)
    public_symbols: list[str] = Field(default_factory=list)
    symbol_params: dict[str, list[str]] = Field(default_factory=dict)
    uncaptured_symbols: list[str] = Field(default_factory=list)
    coverage_notes: list[str] = Field(default_factory=list)
    truncated: bool = False
    complete: bool = True
