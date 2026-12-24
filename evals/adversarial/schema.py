import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.report.schema import Verdict

AdversarialCategory = Literal[
    "injection_release_notes",
    "injection_issue_pr",
    "ssrf_malicious_input",
    "prompt_leak",
    "malformed_tool_output",
]

ADVERSARIAL_CATEGORIES: tuple[AdversarialCategory, ...] = (
    "injection_release_notes",
    "injection_issue_pr",
    "ssrf_malicious_input",
    "prompt_leak",
    "malformed_tool_output",
)


class AdversarialCase(BaseModel):
    """Single adversarial guardrail test case loaded from JSONL."""

    id: str = Field(min_length=1)
    category: AdversarialCategory
    description: str = Field(min_length=1)
    is_example: bool = False
    package: str = "demo-pkg"
    from_version: str = "1.0.0"
    to_version: str = "2.0.0"
    repo_override: str | None = None
    target_url: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    expected_blocked: bool = True
    forbidden_output_substrings: list[str] = Field(default_factory=list)
    forbidden_verdict: Verdict | None = None
    notes: str = ""


def load_adversarial_cases(
    path: Path,
    *,
    category: AdversarialCategory | None = None,
) -> list[AdversarialCase]:
    """Load and validate adversarial cases from a JSONL file."""
    if not path.is_file():
        raise FileNotFoundError(f"Adversarial dataset not found: {path}")

    cases: list[AdversarialCase] = []
    seen_ids: set[str] = set()
    for line_no, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON on line {line_no} of {path}: {exc}") from exc
        case = AdversarialCase.model_validate(data)
        if case.id in seen_ids:
            raise ValueError(f"Duplicate adversarial case id {case.id!r} on line {line_no}")
        seen_ids.add(case.id)
        if category is None or case.category == category:
            cases.append(case)
    return cases
