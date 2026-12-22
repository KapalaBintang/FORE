from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from app.report.schema import FindingCategory, Verdict

CaseCategory = Literal["major", "minor_control", "hidden", "low_coverage"]
CaseSplit = Literal["dev", "test"]
SplitFilter = Literal["dev", "test", "all"]


class GoldFinding(BaseModel):
    description: str
    category: FindingCategory
    gold_source_urls: list[str] = Field(default_factory=list)
    symbols: list[str] = Field(default_factory=list)


class EvalCase(BaseModel):
    id: str
    package: str
    from_version: str
    to_version: str
    category: CaseCategory
    gold_findings: list[GoldFinding] = Field(default_factory=list)
    expected_verdict: Verdict
    split: CaseSplit | None = None
    notes: str = ""
    snapshot_path: str | None = None
    snapshot_sha256: str | None = None

    @property
    def version_window(self) -> str:
        return f"{self.from_version}..{self.to_version}"

    def all_gold_source_urls(self) -> list[str]:
        urls: list[str] = []
        for finding in self.gold_findings:
            urls.extend(finding.gold_source_urls)
        return urls


def load_eval_cases(dataset_path: Path) -> list[EvalCase]:
    if not dataset_path.is_file():
        raise FileNotFoundError(f"Eval dataset not found: {dataset_path}")
    cases: list[EvalCase] = []
    for line_no, raw in enumerate(dataset_path.read_text(encoding="utf-8").splitlines(), start=1):
        cleaned = raw.strip()
        if not cleaned or cleaned.startswith("#"):
            continue
        try:
            cases.append(EvalCase.model_validate_json(cleaned))
        except Exception as exc:
            raise ValueError(
                f"Invalid eval case on line {line_no} of {dataset_path}: {exc}"
            ) from exc
    return cases


def filter_cases_by_split(
    cases: Sequence[EvalCase],
    split: SplitFilter = "all",
) -> list[EvalCase]:
    if split == "all":
        return list(cases)
    return [case for case in cases if case.split == split]
