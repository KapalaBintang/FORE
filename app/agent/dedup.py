import logging
import re
from collections.abc import Sequence

from app.report.schema import Confidence, Finding, Severity

logger = logging.getLogger(__name__)

_SEVERITY_RANK: dict[Severity, int] = {"high": 3, "medium": 2, "low": 1}
_CONFIDENCE_RANK: dict[Confidence, int] = {"high": 3, "medium": 2, "low": 1}
_WHITESPACE_RE = re.compile(r"\s+")
_BACKTICK_TOKEN_RE = re.compile(r"`([^`]+)`")
_DET_REMOVED_PARAM_RE = re.compile(r"Removed parameter `([A-Za-z_][A-Za-z0-9_]*)`")
_GROUPED_REMOVED_DESC_RE = re.compile(
    r"Removed parameter `([A-Za-z_][A-Za-z0-9_]*)` from (\d+) public symbols:\s*(.+?)\.$"
)
_BARE_PARAM_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
_REMOVAL_MERGE_CATEGORIES: frozenset[str] = frozenset({"api_removed", "signature_changed"})
MAX_SUPPORTING_EVIDENCE = 5


def _extract_backtick_tokens(description: str) -> set[str]:
    return {
        m.group(1).strip().lower()
        for m in _BACKTICK_TOKEN_RE.finditer(description)
        if m.group(1).strip()
    }


def _extract_det_removed_param(finding: Finding) -> str | None:
    if not finding.deterministic:
        return None
    if finding.parameter_name is not None:
        if finding.change_kind is None or finding.change_kind == "param_removed":
            cleaned = finding.parameter_name.strip().lower()
            return cleaned or None
        return None
    if finding.change_kind is not None:
        return None
    match = _DET_REMOVED_PARAM_RE.search(finding.description)
    return match.group(1).lower() if match is not None else None


def _det_structured_key(
    finding: Finding,
) -> tuple[str, str | None, str | None, frozenset[str], str | None]:
    """Structured identity key for deterministic findings (never uses evidence_ids)."""
    sym_set = frozenset(norm for s in finding.affected_symbols if (norm := normalize_symbol(s)))
    kind = finding.change_kind.strip().lower() if finding.change_kind else None
    param = finding.parameter_name.strip().lower() if finding.parameter_name else None
    if kind is None and param is None:
        inferred_param = _extract_det_removed_param(finding)
        if inferred_param is not None:
            kind = "param_removed"
            param = inferred_param
    if kind is not None or param is not None:
        return (finding.category, kind, param, sym_set, None)
    return (finding.category, None, None, sym_set, _normalize_desc(finding.description))


def _extract_single_param(finding: Finding) -> str | None:
    """Return the single bare parameter name referenced in backticks or as sole bare symbol."""
    raw_tokens = [
        m.group(1).strip()
        for m in _BACKTICK_TOKEN_RE.finditer(finding.description)
        if m.group(1).strip()
    ]
    param_tokens = list(dict.fromkeys(t.lower() for t in raw_tokens if _BARE_PARAM_RE.match(t)))
    if len(param_tokens) == 1:
        return param_tokens[0]
    if len(finding.affected_symbols) == 1:
        only_sym = normalize_symbol(finding.affected_symbols[0])
        if _BARE_PARAM_RE.match(only_sym):
            return only_sym
    return None


def _llm_symbols_match_det_param_finding(
    llm_symbols: Sequence[str],
    det_symbols: Sequence[str],
    param_name: str,
) -> bool:
    llm_norms = [norm for s in llm_symbols if (norm := normalize_symbol(s))]
    if not llm_norms:
        return True
    if llm_norms == [param_name]:
        return True

    det_norms = {norm for s in det_symbols if (norm := normalize_symbol(s))}
    if not det_norms:
        return False

    for sym in llm_norms:
        if sym in det_norms or f"{sym}.__init__" in det_norms:
            return True
        if "." not in sym and any(
            d.endswith(f".{sym}") or d.endswith(f".{sym}.__init__") for d in det_norms
        ):
            return True
    return False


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


def _append_supporting(
    existing: Sequence[str],
    incoming: Sequence[str],
    *,
    exclude: Sequence[str] = (),
    cap: int = MAX_SUPPORTING_EVIDENCE,
) -> list[str]:
    """Append supporting citations/IDs without mutating primary evidence, capped at cap."""
    excluded = set(exclude)
    out: list[str] = []
    seen: set[str] = set()
    for item in (*existing, *incoming):
        if not item or item in excluded or item in seen:
            continue
        seen.add(item)
        out.append(item)
        if len(out) >= cap:
            break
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


def _deduplicate_pass(findings: Sequence[Finding]) -> list[Finding]:
    """Run one pass of deterministic deduplication without renumbering IDs."""
    # Process deterministic findings first so LLM findings always see all deterministic targets.
    ordered_input = [f for f in findings if f.deterministic] + [
        f for f in findings if not f.deterministic
    ]

    merged: list[Finding] = []
    merged_sym_sets: list[set[str]] = []

    for finding in ordered_input:
        sym_set = {norm for sym in finding.affected_symbols if (norm := normalize_symbol(sym))}
        desc_key = _normalize_desc(finding.description)

        # Conservative rule: merge generic LLM api_removed/signature_changed param findings into
        # a matching deterministic param-removal finding (never across other categories or LLM-LLM).
        if not finding.deterministic and finding.category in _REMOVAL_MERGE_CATEGORIES:
            llm_param = _extract_single_param(finding)
            if llm_param is not None:
                det_match_idx: int | None = None
                for idx, existing in enumerate(merged):
                    if not existing.deterministic:
                        continue
                    if _extract_det_removed_param(existing) != llm_param:
                        continue
                    if _llm_symbols_match_det_param_finding(
                        finding.affected_symbols, existing.affected_symbols, llm_param
                    ):
                        det_match_idx = idx
                        break
                if det_match_idx is not None:
                    existing = merged[det_match_idx]
                    incoming_ids = [finding.id, *finding.merged_from]
                    merged[det_match_idx] = existing.model_copy(
                        update={
                            "supporting_evidence": _append_supporting(
                                existing.supporting_evidence,
                                (*finding.evidence, *finding.supporting_evidence),
                                exclude=existing.evidence,
                            ),
                            "supporting_evidence_ids": _append_supporting(
                                existing.supporting_evidence_ids,
                                (*finding.evidence_ids, *finding.supporting_evidence_ids),
                                exclude=existing.evidence_ids,
                            ),
                            "merged_from": _union_preserve(existing.merged_from, incoming_ids),
                        }
                    )
                    continue

        match_idx: int | None = None
        incoming_tokens = _extract_backtick_tokens(finding.description)
        incoming_param = _extract_single_param(finding)
        best_token_overlap = -1
        for idx, existing in enumerate(merged):
            if existing.category != finding.category:
                continue
            existing_syms = merged_sym_sets[idx]
            # Deterministic findings only merge when their structured identity keys match;
            # evidence overlap must never collapse two distinct deterministic findings.
            if existing.deterministic and finding.deterministic:
                if _det_structured_key(existing) == _det_structured_key(finding):
                    match_idx = idx
                    break
                continue

            # Never merge two findings that explicitly name different single parameters.
            existing_param = _extract_det_removed_param(existing) or _extract_single_param(existing)
            if incoming_param and existing_param and incoming_param != existing_param:
                continue

            if sym_set and existing_syms and (sym_set & existing_syms):
                existing_tokens = _extract_backtick_tokens(existing.description)
                overlap = len((incoming_tokens & existing_tokens) - sym_set)
                if overlap > best_token_overlap:
                    best_token_overlap = overlap
                    match_idx = idx
            elif (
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
        # Prefer deterministic description over an equal-severity LLM phrasing.
        if existing.deterministic and not finding.deterministic and not incoming_higher:
            best_description = existing.description
        elif (
            finding.deterministic
            and not existing.deterministic
            and _SEVERITY_RANK[finding.severity] >= _SEVERITY_RANK[existing.severity]
        ):
            best_description = finding.description
        else:
            best_description = finding.description if incoming_higher else existing.description

        merged_ids = _union_preserve(existing.merged_from, [finding.id, *finding.merged_from])
        if existing.deterministic:
            # Never mutate a deterministic finding's own evidence, symbols, or description
            # when merging an LLM finding or an identical deterministic duplicate.
            incoming_sup_ev = (
                (*finding.evidence, *finding.supporting_evidence)
                if not finding.deterministic
                else finding.supporting_evidence
            )
            incoming_sup_ids = (
                (*finding.evidence_ids, *finding.supporting_evidence_ids)
                if not finding.deterministic
                else finding.supporting_evidence_ids
            )
            merged[match_idx] = existing.model_copy(
                update={
                    "supporting_evidence": _append_supporting(
                        existing.supporting_evidence,
                        incoming_sup_ev,
                        exclude=existing.evidence,
                    ),
                    "supporting_evidence_ids": _append_supporting(
                        existing.supporting_evidence_ids,
                        incoming_sup_ids,
                        exclude=existing.evidence_ids,
                    ),
                    "merged_from": merged_ids,
                }
            )
            continue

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
                "supporting_evidence": _append_supporting(
                    existing.supporting_evidence,
                    finding.supporting_evidence,
                    exclude=(*existing.evidence, *finding.evidence),
                ),
                "supporting_evidence_ids": _append_supporting(
                    existing.supporting_evidence_ids,
                    finding.supporting_evidence_ids,
                    exclude=(*existing.evidence_ids, *finding.evidence_ids),
                ),
                "deterministic": existing.deterministic or finding.deterministic,
                "unsupported": existing.unsupported and finding.unsupported,
                "merged_from": merged_ids,
            }
        )
        merged_sym_sets[match_idx] = merged_sym_sets[match_idx] | sym_set

    return merged


def deduplicate_findings(findings: Sequence[Finding]) -> list[Finding]:
    """Deterministically merge duplicate findings to a fixed point (strictly idempotent)."""
    current = [f.model_copy(deep=True) for f in findings]
    while True:
        next_merged = _deduplicate_pass(current)
        if len(next_merged) >= len(current):
            current = next_merged
            break
        current = next_merged

    current.sort(
        key=lambda f: (
            -_SEVERITY_RANK[f.severity],
            f.category,
            _normalize_desc(f.description),
            f.change_kind or "",
            f.parameter_name or "",
            tuple(sorted(normalize_symbol(s) for s in f.affected_symbols)),
        )
    )
    return [
        finding.model_copy(update={"id": f"F-{idx:03d}"})
        for idx, finding in enumerate(current, start=1)
    ]


def validate_grouped_deterministic_findings(
    findings: Sequence[Finding],
) -> tuple[list[Finding], list[str]]:
    """Check grouped deterministic findings match their parameter and recorded symbols."""
    checked: list[Finding] = []
    violations: list[str] = []

    for finding in findings:
        desc_match = _GROUPED_REMOVED_DESC_RE.search(finding.description)
        is_grouped = finding.deterministic and (
            len(finding.recorded_symbols) > 1 or desc_match is not None
        )
        if not is_grouped:
            checked.append(finding)
            continue

        reasons: list[str] = []
        struct_param = (finding.parameter_name or "").strip().lower()
        param_match = _DET_REMOVED_PARAM_RE.search(finding.description)
        desc_param = param_match.group(1).strip().lower() if param_match is not None else None

        if not struct_param:
            reasons.append("missing structured parameter_name on grouped deterministic finding")
        elif desc_param is None:
            reasons.append(f"description does not name parameter {struct_param!r}")
        elif desc_param != struct_param:
            reasons.append(
                f"description names parameter {desc_param!r} "
                f"but structured parameter_name is {struct_param!r}"
            )

        actual_syms = [s.strip() for s in finding.affected_symbols if s.strip()]
        if finding.recorded_symbols:
            expected_syms = [s.strip() for s in finding.recorded_symbols if s.strip()]
            if set(actual_syms) != set(expected_syms) or len(actual_syms) != len(expected_syms):
                reasons.append(
                    f"affected_symbols ({len(actual_syms)}) does not match "
                    f"recorded_symbols ({len(expected_syms)}) for parameter "
                    f"{struct_param or desc_param!r}"
                )

        if desc_match is not None:
            desc_count = int(desc_match.group(2))
            desc_syms = [t.strip() for t in _BACKTICK_TOKEN_RE.findall(desc_match.group(3)) if t]
            if len(actual_syms) != desc_count or (desc_syms and set(actual_syms) != set(desc_syms)):
                reasons.append(
                    f"affected_symbols ({len(actual_syms)}) does not match "
                    f"description symbol list ({desc_count} symbol(s))"
                )

        if reasons:
            reason_text = "; ".join(reasons)
            logger.error(
                "Deterministic finding consistency violation on %s: %s",
                finding.id,
                reason_text,
            )
            violations.append(f"{finding.id}: {reason_text}")
            checked.append(finding.model_copy(update={"consistency_error": reason_text}))
        else:
            checked.append(finding)

    return checked, violations
