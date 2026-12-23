import json
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.obs.metrics import (
    ReportMetricSample,
    compute_metrics_summary,
    fetch_samples_from_langfuse,
    format_metrics_markdown,
    load_samples_from_paths,
    percentile,
)
from scripts.metrics_report import main as metrics_cli_main


def test_percentile_linear_interpolation_and_edge_cases() -> None:
    assert percentile([], 50.0) is None
    assert percentile([42.0], 95.0) == 42.0
    assert percentile([10.0, 20.0, 30.0, 40.0, 50.0], 50.0) == 30.0
    assert percentile([10.0, 20.0, 30.0, 40.0, 50.0], 95.0) == 48.0


def test_load_samples_from_eval_results_standalone_reports_and_traces(tmp_path: Path) -> None:
    # 1. Eval result JSON (ReportEvalOutput shape)
    eval_file = tmp_path / "report_agent_signals.json"
    eval_file.write_text(
        json.dumps(
            {
                "suite": "report",
                "mode": "agent+signals",
                "cases": [
                    {
                        "case_id": "case-1",
                        "latency_ms": 1000.0,
                        "llm_requests": 4,
                        "total_tokens": 2000,
                        "steps_used": 10,
                        "tool_calls": 8,
                        "tool_errors": 1,
                        "grounded_findings": 3,
                        "total_findings_checked": 4,
                        "groundedness_rate": 0.75,
                        "hypothetical_cost_usd": 0.002,
                    },
                    {
                        "case_id": "case-2",
                        "latency_ms": 3000.0,
                        "llm_requests": 6,
                        "total_tokens": 4000,
                        "steps_used": 12,
                        "tool_calls": 10,
                        "tool_errors": 0,
                        "grounded_findings": 2,
                        "total_findings_checked": 2,
                        "groundedness_rate": 1.0,
                        "hypothetical_cost_usd": 0.004,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    # 2. Standalone UpgradeReport JSON (from `repo-analyst check`)
    report_file = tmp_path / "standalone_report.json"
    report_file.write_text(
        json.dumps(
            {
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "verdict": "high",
                "coverage": {"sources_found": ["compare"]},
                "findings": [
                    {"id": "F1", "deterministic": True, "unsupported": False},
                    {
                        "id": "F2",
                        "deterministic": False,
                        "unsupported": False,
                        "grounding": "symbol_not_found",
                    },
                ],
                "run_trace": {
                    "total_elapsed_ms": 2000.0,
                    "total_requests": 5,
                    "total_tokens": 3000,
                    "steps_used": 10,
                    "tool_calls_total": 7,
                    "tool_errors_total": 1,
                    "hypothetical_cost_usd": 0.003,
                },
            }
        ),
        encoding="utf-8",
    )

    # 3. Exported Langfuse trace JSONL
    trace_file = tmp_path / "traces.jsonl"
    trace_file.write_text(
        json.dumps(
            {
                "id": "lf-trace-1",
                "latency": 4.0,
                "totalTokens": 5000,
                "output": {
                    "total_requests": 7,
                    "steps_used": 14,
                    "tool_calls_total": 5,
                    "tool_errors_total": 0,
                    "groundedness_rate": 1.0,
                    "hypothetical_cost_usd": 0.005,
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    samples = load_samples_from_paths([tmp_path])
    assert len(samples) == 4

    summary = compute_metrics_summary(samples)
    assert summary.sample_count == 4
    # Latencies: [1000, 2000, 3000, 4000] -> p50 = 2500.0, p95 = 3850.0
    assert summary.latency_p50_ms == 2500.0
    assert summary.latency_p95_ms == 3850.0
    assert summary.requests_mean == 5.5
    assert summary.requests_max == 7
    assert summary.tokens_mean == 3500.0
    assert summary.tokens_total == 14_000
    # Tool errors: 2 / 30 = 0.0667
    assert summary.tool_calls_total == 30
    assert summary.tool_errors_total == 2
    assert summary.tool_error_rate == round(2 / 30, 4)
    # Step distribution: {10: 2, 12: 1, 14: 1}
    assert summary.step_count_distribution == {10: 2, 12: 1, 14: 1}
    assert summary.steps_min == 10
    assert summary.steps_max == 14
    # Groundedness rates: [0.75, 1.0, 0.5, 1.0] -> mean 0.8125
    assert summary.groundedness_rate_mean == 0.8125
    assert summary.hypothetical_cost_total_usd == pytest.approx(0.014, rel=1e-6)

    md = format_metrics_markdown(summary)
    assert "Latency p50" in md
    assert "Latency p95" in md
    assert "Tool error rate" in md
    assert "Groundedness rate" in md
    assert "Step-Count Distribution" in md


def test_fetch_samples_from_langfuse_uses_basic_auth_and_parses_response() -> None:
    seen: dict[str, object] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth_header"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "trace-abc",
                        "latency": 2.5,
                        "output": {
                            "total_requests": 3,
                            "total_tokens": 1200,
                            "tool_calls_total": 6,
                            "tool_errors_total": 0,
                            "steps_used": 9,
                            "hypothetical_cost_usd": 0.001,
                        },
                        "scores": [{"name": "groundedness", "value": 0.9}],
                    }
                ]
            },
        )

    settings = Settings(
        _env_file=None,
        langfuse_host="http://localhost:3000",
        langfuse_public_key="pk-lf-test",
        langfuse_secret_key="sk-lf-test",
    )
    client = httpx.Client(transport=httpx.MockTransport(_handler))
    samples = fetch_samples_from_langfuse(settings, limit=10, tag="agent", http_client=client)

    assert len(samples) == 1
    assert samples[0].sample_id == "trace-abc"
    assert samples[0].latency_ms == 2500.0
    assert samples[0].groundedness_rate == 0.9
    assert "tags=agent" in str(seen["url"])
    assert str(seen["auth_header"]).startswith("Basic ")


def test_metrics_report_cli_json_and_markdown(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    report_file = tmp_path / "r1.json"
    report_file.write_text(
        json.dumps(
            {
                "suite": "report",
                "mode": "agent+signals",
                "cases": [
                    {
                        "case_id": "c1",
                        "latency_ms": 1500.0,
                        "llm_requests": 5,
                        "total_tokens": 2500,
                        "steps_used": 11,
                        "tool_calls": 6,
                        "tool_errors": 0,
                        "groundedness_rate": 1.0,
                        "hypothetical_cost_usd": 0.0025,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    out_json = tmp_path / "metrics.json"
    rc_json = metrics_cli_main([str(report_file), "--format", "json", "--out", str(out_json)])
    assert rc_json == 0
    parsed = json.loads(out_json.read_text(encoding="utf-8"))
    assert parsed["sample_count"] == 1
    assert parsed["latency_p50_ms"] == 1500.0
    assert parsed["latency_p95_ms"] == 1500.0
    assert parsed["groundedness_rate_mean"] == 1.0

    rc_md = metrics_cli_main([str(report_file), "--format", "markdown"])
    assert rc_md == 0
    captured = capsys.readouterr()
    assert "1500.0 ms" in captured.out
    assert "100.0%" in captured.out

    # Empty sample summary never invents numbers.
    empty = compute_metrics_summary([ReportMetricSample(source="x", sample_id="empty")])
    empty_md = format_metrics_markdown(empty)
    assert "n/a" in empty_md
