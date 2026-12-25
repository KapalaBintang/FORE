from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from evals.runner import ReportEvalOutput, RetrievalEvalOutput

DEFAULT_THRESHOLDS_PATH = Path("evals/thresholds.yaml")

SuiteName = Literal["report", "retrieval"]


class ReportThresholds(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mean_finding_recall: float | None = Field(default=None, ge=0.0, le=1.0)
    mean_symbol_recall: float | None = Field(default=None, ge=0.0, le=1.0)
    mean_finding_precision: float | None = Field(default=None, ge=0.0, le=1.0)
    hidden_finding_recall: float | None = Field(default=None, ge=0.0, le=1.0)
    mean_citation_accuracy: float | None = Field(default=None, ge=0.0, le=1.0)
    mean_groundedness_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    verdict_match_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    control_pass_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    coverage_honesty_rate: float | None = Field(default=None, ge=0.0, le=1.0)


class RetrievalThresholds(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mean_hit_rate_at_k: float | None = Field(default=None, ge=0.0, le=1.0)
    mean_mrr: float | None = Field(default=None, ge=0.0, le=1.0)


class ThresholdConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    report: ReportThresholds = Field(default_factory=ReportThresholds)
    retrieval: RetrievalThresholds = Field(default_factory=RetrievalThresholds)


class MetricCheckItem(BaseModel):
    metric: str
    actual: float | None
    threshold: float
    passed: bool
    skipped: bool = False
    note: str = ""


class ThresholdCheckResult(BaseModel):
    suite: SuiteName
    mode: str | None = None
    thresholds_path: str
    passed: bool
    checks: list[MetricCheckItem] = Field(default_factory=list)
    failures: list[MetricCheckItem] = Field(default_factory=list)


def load_thresholds(path: Path = DEFAULT_THRESHOLDS_PATH) -> ThresholdConfig:
    if not path.is_file():
        raise FileNotFoundError(f"Threshold config not found: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"Threshold config must be a YAML mapping: {path}")
    return ThresholdConfig.model_validate(raw)


def _ratio(passed: int, total: int) -> float | None:
    if total <= 0:
        return None
    return round(passed / total, 4)


def _evaluate_pairs(
    pairs: list[tuple[str, float | None, float | None, bool]],
    *,
    suite: SuiteName,
    mode: str | None,
    thresholds_path: Path,
) -> ThresholdCheckResult:
    checks: list[MetricCheckItem] = []
    failures: list[MetricCheckItem] = []

    for metric, actual, threshold, skip_if_missing in pairs:
        if threshold is None:
            continue
        if actual is None:
            if skip_if_missing:
                checks.append(
                    MetricCheckItem(
                        metric=metric,
                        actual=None,
                        threshold=threshold,
                        passed=True,
                        skipped=True,
                        note="no applicable cases in evaluated split",
                    )
                )
                continue
            item = MetricCheckItem(
                metric=metric,
                actual=None,
                threshold=threshold,
                passed=False,
                note="metric is missing (None)",
            )
            checks.append(item)
            failures.append(item)
            continue

        passed = actual >= threshold
        item = MetricCheckItem(
            metric=metric,
            actual=actual,
            threshold=threshold,
            passed=passed,
        )
        checks.append(item)
        if not passed:
            failures.append(item)

    return ThresholdCheckResult(
        suite=suite,
        mode=mode,
        thresholds_path=str(thresholds_path),
        passed=not failures,
        checks=checks,
        failures=failures,
    )


def check_eval_thresholds(
    output: RetrievalEvalOutput | ReportEvalOutput,
    config: ThresholdConfig,
    *,
    thresholds_path: Path = DEFAULT_THRESHOLDS_PATH,
) -> ThresholdCheckResult:
    """Compare evaluation summary metrics against configured minimum thresholds."""
    if isinstance(output, RetrievalEvalOutput):
        s = output.summary
        t = config.retrieval
        pairs: list[tuple[str, float | None, float | None, bool]] = [
            ("mean_hit_rate_at_k", s.mean_hit_rate_at_k, t.mean_hit_rate_at_k, False),
            ("mean_mrr", s.mean_mrr, t.mean_mrr, False),
        ]
        return _evaluate_pairs(
            pairs,
            suite="retrieval",
            mode=None,
            thresholds_path=thresholds_path,
        )

    s_rep = output.summary
    t_rep = config.report
    pairs_rep: list[tuple[str, float | None, float | None, bool]] = [
        ("mean_finding_recall", s_rep.mean_finding_recall, t_rep.mean_finding_recall, False),
        ("mean_symbol_recall", s_rep.mean_symbol_recall, t_rep.mean_symbol_recall, True),
        (
            "mean_finding_precision",
            s_rep.mean_finding_precision,
            t_rep.mean_finding_precision,
            False,
        ),
        ("hidden_finding_recall", s_rep.hidden_finding_recall, t_rep.hidden_finding_recall, True),
        (
            "mean_citation_accuracy",
            s_rep.mean_citation_accuracy,
            t_rep.mean_citation_accuracy,
            False,
        ),
        (
            "mean_groundedness_rate",
            s_rep.mean_groundedness_rate,
            t_rep.mean_groundedness_rate,
            False,
        ),
        ("verdict_match_rate", s_rep.verdict_match_rate, t_rep.verdict_match_rate, False),
        (
            "control_pass_rate",
            _ratio(s_rep.control_pass_count, s_rep.control_total),
            t_rep.control_pass_rate,
            True,
        ),
        (
            "coverage_honesty_rate",
            _ratio(s_rep.coverage_honest_count, s_rep.coverage_honest_total),
            t_rep.coverage_honesty_rate,
            True,
        ),
    ]
    return _evaluate_pairs(
        pairs_rep,
        suite="report",
        mode=output.mode,
        thresholds_path=thresholds_path,
    )


def format_threshold_report(result: ThresholdCheckResult) -> str:
    mode_suffix = f" ({result.mode})" if result.mode else ""
    status = "PASSED" if result.passed else "FAILED"
    lines = [
        f"Threshold check [{status}] - {result.suite}{mode_suffix} ({result.thresholds_path})",
        f"{'Metric':<26} {'Actual':>8} {'Min':>8} {'Status':>8}",
        "-" * 54,
    ]
    for item in result.checks:
        actual_str = "n/a" if item.actual is None else f"{item.actual:.3f}"
        min_str = f"{item.threshold:.3f}"
        flag = "SKIP" if item.skipped else ("PASS" if item.passed else "FAIL")
        note = f"  ({item.note})" if item.note else ""
        lines.append(f"{item.metric:<26} {actual_str:>8} {min_str:>8} {flag:>8}{note}")
    return "\n".join(lines)
