import re
from collections.abc import Sequence

from app.report.schema import Confidence, Finding, Severity

_SEVERITY_RANK: dict[Severity, int] = {"high": 3, "medium": 2, "low": 1}
_CONFIDENCE_RANK: dict[Confidence, int] = {"high": 3, "medium": 2, "low": 1}
_WHITESPACE_RE = re.compile(r"\s+")


def normalize_symbol(symbol: str) -> str:
    cleaned = symbol.strip().strip("`'\"()[]{}").rstrip(".,;:")
    return cleaned.lower()


def _normalize_desc(description: str) -> str:
    return _WHITESPACE_RE.sub(" ", description.strip().lower())


def _union_preserve(left: Sequence[str], right: Sequence[str]) -> list[str]:
    out = list(left)
    seen = set(out)
    for item in right:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _union_symbols(left: Sequence[str], right: Sequence[str]) -> list[str]:
    out = list(left)
    seen = {normalize_symbol(s) for s in out if normalize_symbol(s)}
    for sym in right:
        norm = normalize_symbol(sym)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(sym.strip())
    return out


def deduplicate_findings(findings: Sequence[Finding]) -> list[Finding]:
    """Deterministically merge findings sharing category and overlapping affected_symbols."""
    merged: list[Finding] = []
    merged_sym_sets: list[set[str]] = []

    for finding in findings:
        sym_set = {norm for sym in finding.affected_symbols if (norm := normalize_symbol(sym))}
        desc_key = _normalize_desc(finding.description)

        match_idx: int | None = None
        for idx, existing in enumerate(merged):
            if existing.category != finding.category:
                continue
            existing_syms = merged_sym_sets[idx]
            if sym_set and existing_syms and (sym_set & existing_syms):
                match_idx = idx
                break
            if (
                not sym_set
                and not existing_syms
                and _normalize_desc(existing.description) == desc_key
            ):
                match_idx = idx
                break

        if match_idx is None:
            merged.append(finding.model_copy(deep=True))
            merged_sym_sets.append(sym_set)
            continue

        existing = merged[match_idx]
        incoming_higher = _SEVERITY_RANK[finding.severity] > _SEVERITY_RANK[existing.severity]
        best_severity: Severity = finding.severity if incoming_higher else existing.severity
        best_confidence: Confidence = (
            finding.confidence
            if _CONFIDENCE_RANK[finding.confidence] > _CONFIDENCE_RANK[existing.confidence]
            else existing.confidence
        )
        best_description = finding.description if incoming_higher else existing.description

        merged[match_idx] = existing.model_copy(
            update={
                "severity": best_severity,
                "confidence": best_confidence,
                "description": best_description,
                "affected_symbols": _union_symbols(
                    existing.affected_symbols, finding.affected_symbols
                ),
                "evidence_ids": _union_preserve(existing.evidence_ids, finding.evidence_ids),
                "evidence": _union_preserve(existing.evidence, finding.evidence),
                "deterministic": existing.deterministic or finding.deterministic,
                "unsupported": existing.unsupported and finding.unsupported,
            }
        )
        merged_sym_sets[match_idx] = merged_sym_sets[match_idx] | sym_set

    merged.sort(
        key=lambda f: (
            -_SEVERITY_RANK[f.severity],
            f.category,
            _normalize_desc(f.description),
        )
    )
    return [
        finding.model_copy(update={"id": f"F-{idx:03d}"})
        for idx, finding in enumerate(merged, start=1)
    ]
