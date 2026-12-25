from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from app import cli
from evals.report_metrics import ReportSummaryMetrics
from evals.retrieval_metrics import RetrievalSummaryMetrics
from evals.runner import ReportEvalOutput, RetrievalEvalOutput
from evals.thresholds import (
    DEFAULT_THRESHOLDS_PATH,
    check_eval_thresholds,
    format_threshold_report,
    load_thresholds,
)


def _make_report_output(
    *,
    recall: float | None = 0.80,
    citation: float | None = 0.85,
    groundedness: float | None = 0.80,
    cov_honest: int = 1,
    cov_total: int = 1,
) -> ReportEvalOutput:
    return ReportEvalOutput(
        mode="agent+signals",
        dataset="evals/datasets/cases.jsonl",
        split="dev",
        run_at=datetime(2026, 12, 25, tzinfo=UTC),
        summary=ReportSummaryMetrics(
            total_cases=2,
            mean_finding_recall=recall,
            mean_finding_precision=0.75,
            mean_citation_accuracy=citation,
            mean_groundedness_rate=groundedness,
            verdict_match_rate=1.0,
            coverage_honest_count=cov_honest,
            coverage_honest_total=cov_total,
        ),
        cases=[],
    )


def _make_retrieval_output(*, hit_rate: float = 0.80, mrr: float = 0.65) -> RetrievalEvalOutput:
    return RetrievalEvalOutput(
        dataset="evals/datasets/cases.jsonl",
        split="dev",
        run_at=datetime(2026, 12, 25, tzinfo=UTC),
        summary=RetrievalSummaryMetrics(
            k=5,
            total_cases=2,
            evaluated_cases=2,
            skipped_no_gold_cases=0,
            mean_hit_rate_at_k=hit_rate,
            mean_mrr=mrr,
        ),
        cases=[],
    )


def test_default_thresholds_load_and_gate_recall_first() -> None:
    cfg = load_thresholds(DEFAULT_THRESHOLDS_PATH)
    assert cfg.report.mean_finding_recall is not None
    assert cfg.retrieval.mean_hit_rate_at_k is not None

    ok_res = check_eval_thresholds(_make_report_output(), cfg)
    assert ok_res.passed is True
    assert ok_res.failures == []
    assert ok_res.checks[0].metric == "mean_finding_recall"
    assert "PASSED" in format_threshold_report(ok_res)

    # Deliberately worsened recall fails the gate.
    bad_res = check_eval_thresholds(_make_report_output(recall=0.20), cfg)
    assert bad_res.passed is False
    assert [f.metric for f in bad_res.failures] == ["mean_finding_recall"]
    assert "FAILED" in format_threshold_report(bad_res)

    # Retrieval gate passes and fails cleanly.
    assert check_eval_thresholds(_make_retrieval_output(hit_rate=0.80, mrr=0.60), cfg).passed
    bad_ret = check_eval_thresholds(_make_retrieval_output(hit_rate=0.10, mrr=0.10), cfg)
    assert bad_ret.passed is False
    assert {f.metric for f in bad_ret.failures} == {"mean_hit_rate_at_k", "mean_mrr"}


def test_coverage_honesty_skipped_when_zero_applicable_cases() -> None:
    cfg = load_thresholds(DEFAULT_THRESHOLDS_PATH)
    res = check_eval_thresholds(_make_report_output(cov_honest=0, cov_total=0), cfg)
    assert res.passed is True
    cov_item = next(c for c in res.checks if c.metric == "coverage_honesty_rate")
    assert cov_item.skipped is True


def test_cli_eval_check_exits_nonzero_on_regression(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    dataset = tmp_path / "cases.jsonl"
    dataset.write_text("", encoding="utf-8")
    out_json = tmp_path / "out.json"
    runner = CliRunner()

    # 1. Passing report eval exits 0.
    monkeypatch.setattr(
        cli,
        "_execute_eval",
        lambda *args, **kwargs: (_make_report_output(recall=0.80), out_json),
    )
    ok = runner.invoke(
        cli.app,
        ["eval", "--suite", "report", "--dataset", str(dataset), "--check"],
    )
    assert ok.exit_code == 0, ok.output
    assert "Threshold check [PASSED]" in ok.output

    # 2. Regressed recall exits 1.
    monkeypatch.setattr(
        cli,
        "_execute_eval",
        lambda *args, **kwargs: (_make_report_output(recall=0.10), out_json),
    )
    fail = runner.invoke(
        cli.app,
        ["eval", "--suite", "report", "--dataset", str(dataset), "--check"],
    )
    assert fail.exit_code == 1, fail.output
    assert "Threshold check [FAILED]" in fail.output
    assert "mean_finding_recall" in fail.output


def test_ci_workflow_enforces_replay_cache_and_regression_gate() -> None:
    workflow_path = Path(".github/workflows/ci.yml")
    data = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    # PyYAML parses bare YAML `on:` key as boolean True.
    triggers = data.get("on") or data.get(True)
    assert isinstance(triggers, dict)
    assert "workflow_dispatch" in triggers

    eval_job = data["jobs"]["eval-gate"]
    steps = eval_job["steps"]
    commands = "\n".join(str(step.get("run", "")) for step in steps)
    assert "--suite retrieval" in commands
    assert "--suite report" in commands
    assert "--check" in commands

    replay_steps = [
        step
        for step in steps
        if isinstance(step.get("env"), dict) and step["env"].get("LLM_CACHE_MODE") == "replay"
    ]
    assert replay_steps, "CI agent smoke eval must run in LLM_CACHE_MODE=replay"

    upload_steps = [
        step for step in steps if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert upload_steps, "CI eval-gate job must upload result JSON artifacts"
    assert upload_steps[0].get("if") == "always()"
    assert "evals/results/ci_*.json" in str(upload_steps[0].get("with", {}).get("path", ""))
