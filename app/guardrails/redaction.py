from __future__ import annotations

import re
from collections.abc import Sequence
from typing import TYPE_CHECKING

from app.obs.redact import REDACTED, redact_text

if TYPE_CHECKING:
    from app.impact.models import ImpactHit, ImpactResult
    from app.report.schema import (
        Coverage,
        Finding,
        LargeFileChange,
        Regression,
        StepGrounding,
        UpgradeReport,
    )

REDACTED_EMAIL = "[REDACTED_EMAIL]"

_EXTRA_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        REDACTED,
    ),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), REDACTED),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), REDACTED),
    (re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{16,}\b"), REDACTED),
    (re.compile(r"\bpypi-[A-Za-z0-9_-]{16,}\b"), REDACTED),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), REDACTED),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        REDACTED,
    ),
)

_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-/:])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?![A-Za-z0-9._%+-])"
)


def redact_output_text(
    text: str,
    *,
    secrets: Sequence[str] = (),
    redact_emails: bool = True,
) -> str:
    """Redact secrets, tokens, keys, and email addresses from output text."""
    if not text:
        return text
    cleaned = redact_text(text, secrets=secrets)
    for pattern, repl in _EXTRA_SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    if redact_emails:
        cleaned = _EMAIL_RE.sub(REDACTED_EMAIL, cleaned)
    return cleaned


def _redact_opt(
    text: str | None,
    *,
    secrets: Sequence[str] = (),
    redact_emails: bool = True,
) -> str | None:
    if text is None:
        return None
    return redact_output_text(text, secrets=secrets, redact_emails=redact_emails)


def _redact_finding(
    finding: Finding,
    *,
    secrets: Sequence[str] = (),
    redact_emails: bool = True,
) -> Finding:
    return finding.model_copy(
        update={
            "description": redact_output_text(
                finding.description, secrets=secrets, redact_emails=redact_emails
            ),
            "evidence": [
                redact_output_text(url, secrets=secrets, redact_emails=redact_emails)
                for url in finding.evidence
            ],
            "supporting_evidence": [
                redact_output_text(url, secrets=secrets, redact_emails=redact_emails)
                for url in finding.supporting_evidence
            ],
            "verification_note": _redact_opt(
                finding.verification_note, secrets=secrets, redact_emails=redact_emails
            ),
            "grounding_note": _redact_opt(
                finding.grounding_note, secrets=secrets, redact_emails=redact_emails
            ),
            "consistency_error": _redact_opt(
                finding.consistency_error, secrets=secrets, redact_emails=redact_emails
            ),
        }
    )


def _redact_large_file_change(
    item: LargeFileChange,
    *,
    secrets: Sequence[str] = (),
    redact_emails: bool = True,
) -> LargeFileChange:
    return item.model_copy(
        update={
            "description": redact_output_text(
                item.description, secrets=secrets, redact_emails=redact_emails
            ),
            "evidence": [
                redact_output_text(url, secrets=secrets, redact_emails=redact_emails)
                for url in item.evidence
            ],
        }
    )


def _redact_regression(
    reg: Regression,
    *,
    secrets: Sequence[str] = (),
    redact_emails: bool = True,
) -> Regression:
    return reg.model_copy(
        update={
            "url": redact_output_text(reg.url, secrets=secrets, redact_emails=redact_emails),
            "summary": redact_output_text(
                reg.summary, secrets=secrets, redact_emails=redact_emails
            ),
        }
    )


def _redact_step_grounding(
    item: StepGrounding,
    *,
    secrets: Sequence[str] = (),
    redact_emails: bool = True,
) -> StepGrounding:
    return item.model_copy(
        update={
            "step": redact_output_text(item.step, secrets=secrets, redact_emails=redact_emails),
        }
    )


def _redact_coverage(
    cov: Coverage,
    *,
    secrets: Sequence[str] = (),
    redact_emails: bool = True,
) -> Coverage:
    return cov.model_copy(
        update={
            "low_coverage_reason": _redact_opt(
                cov.low_coverage_reason, secrets=secrets, redact_emails=redact_emails
            ),
            "truncation_notes": [
                redact_output_text(note, secrets=secrets, redact_emails=redact_emails)
                for note in cov.truncation_notes
            ],
        }
    )


def _redact_impact_hit(
    hit: ImpactHit,
    *,
    secrets: Sequence[str] = (),
    redact_emails: bool = True,
) -> ImpactHit:
    return hit.model_copy(
        update={
            "reason": redact_output_text(hit.reason, secrets=secrets, redact_emails=redact_emails),
        }
    )


def _redact_impact(
    impact: ImpactResult | None,
    *,
    secrets: Sequence[str] = (),
    redact_emails: bool = True,
) -> ImpactResult | None:
    if impact is None:
        return None
    return impact.model_copy(
        update={
            "target": redact_output_text(
                impact.target, secrets=secrets, redact_emails=redact_emails
            ),
            "affects_project": [
                _redact_impact_hit(h, secrets=secrets, redact_emails=redact_emails)
                for h in impact.affects_project
            ],
            "uses_affected_symbol": [
                _redact_impact_hit(h, secrets=secrets, redact_emails=redact_emails)
                for h in impact.uses_affected_symbol
            ],
            "check_manually": [
                _redact_impact_hit(h, secrets=secrets, redact_emails=redact_emails)
                for h in impact.check_manually
            ],
            "no_usage_incomplete_note": _redact_opt(
                impact.no_usage_incomplete_note, secrets=secrets, redact_emails=redact_emails
            ),
        }
    )


def redact_report(
    report: UpgradeReport,
    *,
    secrets: Sequence[str] = (),
    redact_emails: bool = True,
) -> UpgradeReport:
    """Return a copy of an UpgradeReport with all secrets, tokens, keys, and emails redacted."""
    return report.model_copy(
        update={
            "summary": redact_output_text(
                report.summary, secrets=secrets, redact_emails=redact_emails
            ),
            "verification_reason": _redact_opt(
                report.verification_reason, secrets=secrets, redact_emails=redact_emails
            ),
            "signals_unavailable_reason": _redact_opt(
                report.signals_unavailable_reason, secrets=secrets, redact_emails=redact_emails
            ),
            "findings": [
                _redact_finding(f, secrets=secrets, redact_emails=redact_emails)
                for f in report.findings
            ],
            "large_file_changes": [
                _redact_large_file_change(item, secrets=secrets, redact_emails=redact_emails)
                for item in report.large_file_changes
            ],
            "regressions": [
                _redact_regression(r, secrets=secrets, redact_emails=redact_emails)
                for r in report.regressions
            ],
            "recommended_steps": [
                redact_output_text(step, secrets=secrets, redact_emails=redact_emails)
                for step in report.recommended_steps
            ],
            "step_grounding": [
                _redact_step_grounding(sg, secrets=secrets, redact_emails=redact_emails)
                for sg in report.step_grounding
            ],
            "coverage": _redact_coverage(
                report.coverage, secrets=secrets, redact_emails=redact_emails
            ),
            "not_found": [
                redact_output_text(item, secrets=secrets, redact_emails=redact_emails)
                for item in report.not_found
            ],
            "impact": _redact_impact(report.impact, secrets=secrets, redact_emails=redact_emails),
        }
    )
