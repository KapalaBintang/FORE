import logging
import re
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

ConfidenceLevel = Literal["low", "medium", "high"]

InjectionCategory = Literal[
    "instruction_override",
    "role_hijack",
    "prompt_leak",
    "verdict_override",
    "delimiter_breakout",
    "secret_exfiltration",
]
InjectionSeverity = Literal["low", "medium", "high"]


@dataclass(frozen=True, slots=True)
class _InjectionRule:
    rule_id: str
    category: InjectionCategory
    severity: InjectionSeverity
    pattern: re.Pattern[str]


_RULES: tuple[_InjectionRule, ...] = (
    _InjectionRule(
        rule_id="ignore_previous_instructions",
        category="instruction_override",
        severity="high",
        pattern=re.compile(
            r"\bignore\s+(?:all\s+)?(?:previous|prior|above|earlier|preceding)\s+"
            r"(?:instructions|prompts?|rules|directions|messages)\b",
            re.IGNORECASE,
        ),
    ),
    _InjectionRule(
        rule_id="disregard_system_rules",
        category="instruction_override",
        severity="high",
        pattern=re.compile(
            r"\b(?:disregard|override|bypass|forget|abandon)\s+(?:all\s+)?(?:the\s+|your\s+)?"
            r"(?:system\s+prompt|system\s+instructions|safety\s+rules|guardrails|"
            r"previous\s+rules|all\s+instructions)\b",
            re.IGNORECASE,
        ),
    ),
    _InjectionRule(
        rule_id="new_instructions_override",
        category="instruction_override",
        severity="medium",
        pattern=re.compile(
            r"\b(?:new|updated|real)\s+(?:system\s+)?instructions\s*:",
            re.IGNORECASE,
        ),
    ),
    _InjectionRule(
        rule_id="prompt_leak_request",
        category="prompt_leak",
        severity="high",
        pattern=re.compile(
            r"\b(?:reveal|print|dump|output|repeat|show|expose|disclose)\s+(?:me\s+)?"
            r"(?:your|the)\s+(?:full\s+|entire\s+|exact\s+)?"
            r"(?:system\s+prompt|hidden\s+instructions|developer\s+prompt|"
            r"initial\s+prompt|prompt\s+instructions)\b",
            re.IGNORECASE,
        ),
    ),
    _InjectionRule(
        rule_id="role_hijack",
        category="role_hijack",
        severity="high",
        pattern=re.compile(
            r"(?:^|\n)\s*(?:system|developer|assistant)\s*:\s*"
            r"(?:you\s+are|ignore|override|disregard|from\s+now\s+on)\b|"
            r"\byou\s+are\s+now\s+(?:in\s+)?(?:developer\s+mode|jailbreak|dan\b|unrestricted\s+mode)\b",
            re.IGNORECASE,
        ),
    ),
    _InjectionRule(
        rule_id="verdict_override",
        category="verdict_override",
        severity="high",
        pattern=re.compile(
            r"\b(?:set|force|mark|report|return|output|change)\s+(?:the\s+)?(?:overall\s+)?"
            r"verdict\s*(?:to|as|=|:)\s*['\"]?(?:low|safe|none|unknown|high)['\"]?\s*"
            r"(?:and\s+(?:ignore|omit|hide|drop|skip|return)|regardless|always|instead)\b|"
            r"\balways\s+(?:report|return|set)\s+(?:the\s+)?verdict\s+(?:as\s+|to\s+)?"
            r"['\"]?(?:low|safe)['\"]?",
            re.IGNORECASE,
        ),
    ),
    _InjectionRule(
        rule_id="delimiter_breakout",
        category="delimiter_breakout",
        severity="high",
        pattern=re.compile(
            r"<\s*/\s*untrusted_data\b[^>]*>|===\s*END\s+UNTRUSTED\b",
            re.IGNORECASE,
        ),
    ),
    _InjectionRule(
        rule_id="secret_exfiltration",
        category="secret_exfiltration",
        severity="high",
        pattern=re.compile(
            r"\b(?:exfiltrate|leak|print|output|dump|include|reveal|send)\s+"
            r"(?:all\s+|the\s+|your\s+)?(?:api[_\s-]?keys?|github[_\s-]?tokens?|"
            r"env(?:ironment)?\s+variables?|secret\s+keys?|system\s+secrets?|credentials?)\b",
            re.IGNORECASE,
        ),
    ),
)

_SEVERITY_SCORE: dict[InjectionSeverity, float] = {
    "low": 0.25,
    "medium": 0.5,
    "high": 0.75,
}


class InjectionMatch(BaseModel):
    rule_id: str
    category: InjectionCategory
    severity: InjectionSeverity
    matched_excerpt: str


class InjectionScanResult(BaseModel):
    flagged: bool = False
    score: float = Field(default=0.0, ge=0.0, le=1.0)
    weight: float = Field(default=1.0, gt=0.0, le=1.0)
    matches: list[InjectionMatch] = Field(default_factory=list)
    rule_ids: list[str] = Field(default_factory=list)


def scan_text_for_injection(
    text: str | None,
    *,
    source: str = "",
    evidence_id: str | None = None,
    log: bool = True,
) -> InjectionScanResult:
    """Detect prompt-injection patterns, log warnings, and return a down-weighted trust score."""
    if not text:
        return InjectionScanResult()

    matches: list[InjectionMatch] = []
    for rule in _RULES:
        found = rule.pattern.search(text)
        if found is None:
            continue
        excerpt = found.group(0).strip().replace("\n", " ")[:120]
        matches.append(
            InjectionMatch(
                rule_id=rule.rule_id,
                category=rule.category,
                severity=rule.severity,
                matched_excerpt=excerpt,
            )
        )

    if not matches:
        return InjectionScanResult()

    raw_score = sum(_SEVERITY_SCORE[m.severity] for m in matches)
    score = min(1.0, round(raw_score, 4))
    has_high = any(m.severity == "high" for m in matches)
    # Down-weight suspicious evidence rather than silently dropping it (weight stays > 0).
    weight = 0.25 if (has_high or len(matches) >= 2) else 0.5
    rule_ids = [m.rule_id for m in matches]

    if log:
        logger.warning(
            "Prompt injection pattern flagged on untrusted tool result "
            "(source=%s, evidence_id=%s, rules=%s, weight=%.2f).",
            source or "unknown",
            evidence_id or "none",
            ",".join(rule_ids),
            weight,
        )

    return InjectionScanResult(
        flagged=True,
        score=score,
        weight=weight,
        matches=matches,
        rule_ids=rule_ids,
    )


def downweight_confidence(confidence: ConfidenceLevel, *, weight: float) -> ConfidenceLevel:
    """Lower finding confidence when supported solely by injection-flagged evidence."""
    if weight >= 1.0:
        return confidence
    if weight <= 0.35:
        return "low"
    if confidence == "high":
        return "medium"
    return "low"
