from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from app.config import Settings


class ReportMetricSample(BaseModel):
    """Normalized per-report operational and quality record for metrics aggregation."""

    source: str
    sample_id: str
    latency_ms: float | None = Field(default=None, ge=0.0)
    llm_requests: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    tool_errors: int = Field(default=0, ge=0)
    steps: int | None = Field(default=None, ge=0)
    grounded_findings: int = Field(default=0, ge=0)
    total_findings: int = Field(default=0, ge=0)
    groundedness_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    hypothetical_cost_usd: float | None = Field(default=None, ge=0.0)


class MetricsSummary(BaseModel):
    sample_count: int = Field(ge=0)
    latency_p50_ms: float | None = None
    latency_p95_ms: float | None = None
    requests_mean: float | None = None
    requests_p50: float | None = None
    requests_p95: float | None = None
    requests_max: int | None = None
    tokens_mean: float | None = None
    tokens_p50: float | None = None
    tokens_p95: float | None = None
    tokens_total: int = 0
    tool_calls_total: int = 0
    tool_errors_total: int = 0
    tool_error_rate: float | None = None
    step_count_distribution: dict[int, int] = Field(default_factory=dict)
    steps_min: int | None = None
    steps_p50: float | None = None
    steps_p95: float | None = None
    steps_max: int | None = None
    groundedness_rate_mean: float | None = None
    grounded_findings_total: int = 0
    checked_findings_total: int = 0
    groundedness_samples: int = 0
    hypothetical_cost_mean_usd: float | None = None
    hypothetical_cost_total_usd: float | None = None


def percentile(values: Sequence[float], pct: float) -> float | None:
    """Compute linear-interpolated percentile (0..100), returning None for empty input."""
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    pos = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return round(ordered[lo], 2)
    weight = pos - lo
    return round(ordered[lo] * (1.0 - weight) + ordered[hi] * weight, 2)


def _mean_or_none(values: Sequence[float], *, digits: int = 4) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), digits)


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) and num >= 0.0 else None


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = int(value)
    except (TypeError, ValueError):
        return None
    return num if num >= 0 else None


def _sample_from_eval_case(case: Mapping[str, Any], *, source: str) -> ReportMetricSample:
    case_id = str(case.get("case_id") or case.get("id") or "unknown")
    latency_ms = _as_float(case.get("latency_ms"))
    llm_requests = _as_int(case.get("llm_requests"))
    total_tokens = _as_int(case.get("total_tokens"))
    tool_calls = _as_int(case.get("tool_calls")) or 0
    tool_errors = _as_int(case.get("tool_errors")) or 0
    raw_steps = _as_int(case.get("steps_used"))
    steps = raw_steps if raw_steps and raw_steps > 0 else None

    grounded_findings = _as_int(case.get("grounded_findings")) or 0
    total_findings = _as_int(case.get("total_findings_checked")) or 0
    groundedness_rate = _as_float(case.get("groundedness_rate"))
    if groundedness_rate is None and case.get("citation_accuracy") is not None:
        # Backwards compatibility for pre-Stage-7 eval result files.
        groundedness_rate = _as_float(case.get("citation_accuracy"))
        grounded_findings = _as_int(case.get("supported_citations")) or grounded_findings

    hypo_cost = _as_float(case.get("hypothetical_cost_usd"))
    return ReportMetricSample(
        source=source,
        sample_id=case_id,
        latency_ms=latency_ms,
        llm_requests=llm_requests,
        total_tokens=total_tokens if (total_tokens is not None and total_tokens > 0) else None,
        tool_calls=tool_calls,
        tool_errors=tool_errors,
        steps=steps,
        grounded_findings=grounded_findings,
        total_findings=total_findings,
        groundedness_rate=groundedness_rate,
        hypothetical_cost_usd=hypo_cost,
    )


def _sample_from_upgrade_report(data: Mapping[str, Any], *, source: str) -> ReportMetricSample:
    pkg = str(data.get("package") or "unknown")
    v_from = str(data.get("from_version") or "?")
    v_to = str(data.get("to_version") or "?")
    run_trace = data.get("run_trace") if isinstance(data.get("run_trace"), Mapping) else {}

    latency_ms = _as_float(run_trace.get("total_elapsed_ms"))
    llm_requests = _as_int(run_trace.get("total_requests"))
    total_tokens = _as_int(run_trace.get("total_tokens"))
    tool_calls = _as_int(run_trace.get("tool_calls_total")) or 0
    tool_errors = _as_int(run_trace.get("tool_errors_total")) or 0
    hypo_cost = _as_float(run_trace.get("hypothetical_cost_usd"))

    steps = _as_int(run_trace.get("steps_used"))
    if (steps is None or steps == 0) and isinstance(run_trace.get("nodes"), list):
        ran_nodes = [
            n for n in run_trace["nodes"] if isinstance(n, Mapping) and n.get("status") != "skipped"
        ]
        if ran_nodes:
            steps = len(ran_nodes)
    if steps == 0:
        steps = None

    findings = data.get("findings") if isinstance(data.get("findings"), list) else []
    total_findings = len(findings)
    grounded_findings = 0
    for f in findings:
        if not isinstance(f, Mapping):
            continue
        if f.get("unsupported") or f.get("grounding") == "symbol_not_found":
            continue
        if (
            f.get("deterministic")
            or f.get("verification") == "supported"
            or f.get("grounding") == "grounded"
        ):
            grounded_findings += 1
    groundedness_rate = round(grounded_findings / total_findings, 4) if total_findings > 0 else None

    return ReportMetricSample(
        source=source,
        sample_id=f"{pkg}:{v_from}->{v_to}",
        latency_ms=latency_ms,
        llm_requests=llm_requests,
        total_tokens=total_tokens,
        tool_calls=tool_calls,
        tool_errors=tool_errors,
        steps=steps,
        grounded_findings=grounded_findings,
        total_findings=total_findings,
        groundedness_rate=groundedness_rate,
        hypothetical_cost_usd=hypo_cost,
    )


def _sample_from_langfuse_trace(trace: Mapping[str, Any], *, source: str) -> ReportMetricSample:
    trace_id = str(trace.get("id") or trace.get("trace_id") or trace.get("name") or "trace")
    output = trace.get("output") if isinstance(trace.get("output"), Mapping) else {}
    metadata = trace.get("metadata") if isinstance(trace.get("metadata"), Mapping) else {}

    latency_ms = _as_float(output.get("total_elapsed_ms"))
    if latency_ms is None:
        # Langfuse REST API exposes trace `latency` in seconds.
        sec = _as_float(trace.get("latency"))
        if sec is not None:
            latency_ms = round(sec * 1000.0, 2)

    llm_requests = _as_int(output.get("total_requests"))
    total_tokens = _as_int(output.get("total_tokens"))
    if total_tokens is None:
        usage = trace.get("usage") if isinstance(trace.get("usage"), Mapping) else {}
        total_tokens = _as_int(trace.get("totalTokens") or usage.get("total"))

    tool_calls = _as_int(output.get("tool_calls_total")) or 0
    tool_errors = _as_int(output.get("tool_errors_total")) or 0
    steps = _as_int(output.get("steps_used") or metadata.get("steps_used"))
    hypo_cost = _as_float(output.get("hypothetical_cost_usd"))

    # If observations are embedded in the trace payload, fill missing stats from them.
    observations = trace.get("observations")
    if isinstance(observations, list) and observations:
        if tool_calls == 0:
            tool_obs = [
                o
                for o in observations
                if isinstance(o, Mapping)
                and (str(o.get("name") or "").startswith("tool:") or o.get("type") == "TOOL")
            ]
            if tool_obs:
                tool_calls = len(tool_obs)
                tool_errors = sum(
                    1
                    for o in tool_obs
                    if o.get("level") == "ERROR"
                    or (isinstance(o.get("output"), Mapping) and o["output"].get("ok") is False)
                )
        if steps is None:
            steps = len(observations)
        if llm_requests is None:
            gen_obs = [
                o
                for o in observations
                if isinstance(o, Mapping)
                and (o.get("type") == "GENERATION" or o.get("as_type") == "generation")
            ]
            if gen_obs:
                llm_requests = sum(
                    _as_int((o.get("metadata") or {}).get("requests_made")) or 1 for o in gen_obs
                )

    groundedness_rate = _as_float(output.get("groundedness_rate"))
    if groundedness_rate is None and isinstance(trace.get("scores"), list):
        for score in trace["scores"]:
            if isinstance(score, Mapping) and str(score.get("name", "")).lower() in (
                "groundedness",
                "groundedness_rate",
            ):
                groundedness_rate = _as_float(score.get("value"))
                break

    return ReportMetricSample(
        source=source,
        sample_id=trace_id,
        latency_ms=latency_ms,
        llm_requests=llm_requests,
        total_tokens=total_tokens,
        tool_calls=tool_calls,
        tool_errors=tool_errors,
        steps=steps,
        groundedness_rate=groundedness_rate,
        hypothetical_cost_usd=hypo_cost,
    )


def parse_metrics_payload(payload: Any, *, source: str) -> list[ReportMetricSample]:
    """Parse samples from an eval result JSON, UpgradeReport JSON, or Langfuse trace payload."""
    if isinstance(payload, list):
        samples: list[ReportMetricSample] = []
        for item in payload:
            samples.extend(parse_metrics_payload(item, source=source))
        return samples

    if not isinstance(payload, Mapping):
        return []

    # 1. Eval result file (ReportEvalOutput)
    if payload.get("suite") == "report" and isinstance(payload.get("cases"), list):
        return [
            _sample_from_eval_case(c, source=source)
            for c in payload["cases"]
            if isinstance(c, Mapping)
        ]

    # 2. Langfuse REST response wrapper {"data": [...]}
    if isinstance(payload.get("data"), list):
        return [
            _sample_from_langfuse_trace(item, source=source)
            for item in payload["data"]
            if isinstance(item, Mapping)
        ]

    # 3. Standalone UpgradeReport JSON (from `repo-analyst check`)
    if "package" in payload and "verdict" in payload and "coverage" in payload:
        return [_sample_from_upgrade_report(payload, source=source)]

    # 4. Single trace record (Langfuse trace JSON/JSONL)
    if any(k in payload for k in ("trace_id", "observations", "latency", "totalTokens")):
        return [_sample_from_langfuse_trace(payload, source=source)]

    return []


def load_samples_from_paths(paths: Sequence[Path]) -> list[ReportMetricSample]:
    """Load ReportMetricSamples from one or more JSON/JSONL files or directories."""
    files: list[Path] = []
    for path in paths:
        if path.is_dir():
            files.extend(sorted(p for p in path.rglob("*.json") if p.is_file()))
            files.extend(sorted(p for p in path.rglob("*.jsonl") if p.is_file()))
        elif path.is_file():
            files.append(path)
        else:
            raise FileNotFoundError(f"Metrics input path not found: {path}")

    samples: list[ReportMetricSample] = []
    for file_path in files:
        text = file_path.read_text(encoding="utf-8").strip()
        if not text:
            continue
        if file_path.suffix.lower() == ".jsonl":
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    continue
                samples.extend(parse_metrics_payload(parsed, source=str(file_path)))
        else:
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                continue
            samples.extend(parse_metrics_payload(parsed, source=str(file_path)))

    return samples


def fetch_samples_from_langfuse(
    settings: Settings,
    *,
    limit: int = 50,
    tag: str | None = None,
    http_client: httpx.Client | None = None,
) -> list[ReportMetricSample]:
    """Fetch recent traces from a configured Langfuse server via its public REST API."""
    host = (settings.langfuse_host or "").rstrip("/")
    pub = settings.langfuse_public_key
    sec = (
        settings.langfuse_secret_key.get_secret_value()
        if settings.langfuse_secret_key is not None
        else None
    )
    if not (host and pub and sec):
        raise ValueError(
            "LANGFUSE_HOST, LANGFUSE_PUBLIC_KEY, and LANGFUSE_SECRET_KEY must be configured "
            "to fetch traces from Langfuse."
        )

    params: dict[str, Any] = {"limit": max(1, min(limit, 100))}
    if tag:
        params["tags"] = tag

    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=15.0)
    try:
        resp = client.get(
            f"{host}/api/public/traces",
            params=params,
            auth=(pub, sec),
        )
        resp.raise_for_status()
        payload = resp.json()
    finally:
        if owns_client:
            client.close()

    return parse_metrics_payload(payload, source=f"langfuse:{host}")


def compute_metrics_summary(samples: Iterable[ReportMetricSample]) -> MetricsSummary:
    items = list(samples)
    latencies = [s.latency_ms for s in items if s.latency_ms is not None]
    requests = [float(s.llm_requests) for s in items if s.llm_requests is not None]
    tokens = [float(s.total_tokens) for s in items if s.total_tokens is not None]
    steps = [s.steps for s in items if s.steps is not None]
    grounded_rates = [s.groundedness_rate for s in items if s.groundedness_rate is not None]
    hypo_costs = [s.hypothetical_cost_usd for s in items if s.hypothetical_cost_usd is not None]

    tool_calls_total = sum(s.tool_calls for s in items)
    tool_errors_total = sum(s.tool_errors for s in items)
    tool_error_rate = (
        round(tool_errors_total / tool_calls_total, 4) if tool_calls_total > 0 else None
    )

    step_dist = dict(sorted(Counter(steps).items()))
    steps_float = [float(v) for v in steps]

    return MetricsSummary(
        sample_count=len(items),
        latency_p50_ms=percentile(latencies, 50.0),
        latency_p95_ms=percentile(latencies, 95.0),
        requests_mean=_mean_or_none(requests, digits=2),
        requests_p50=percentile(requests, 50.0),
        requests_p95=percentile(requests, 95.0),
        requests_max=int(max(requests)) if requests else None,
        tokens_mean=_mean_or_none(tokens, digits=1),
        tokens_p50=percentile(tokens, 50.0),
        tokens_p95=percentile(tokens, 95.0),
        tokens_total=int(sum(tokens)),
        tool_calls_total=tool_calls_total,
        tool_errors_total=tool_errors_total,
        tool_error_rate=tool_error_rate,
        step_count_distribution=step_dist,
        steps_min=min(steps) if steps else None,
        steps_p50=percentile(steps_float, 50.0),
        steps_p95=percentile(steps_float, 95.0),
        steps_max=max(steps) if steps else None,
        groundedness_rate_mean=_mean_or_none(grounded_rates, digits=4),
        grounded_findings_total=sum(s.grounded_findings for s in items),
        checked_findings_total=sum(s.total_findings for s in items),
        groundedness_samples=len(grounded_rates),
        hypothetical_cost_mean_usd=_mean_or_none(hypo_costs, digits=6),
        hypothetical_cost_total_usd=round(sum(hypo_costs), 6) if hypo_costs else None,
    )


def _fmt_ms(ms: float | None) -> str:
    if ms is None:
        return "n/a"
    return f"{ms:.1f} ms ({ms / 1000.0:.2f} s)"


def _fmt_pct(rate: float | None) -> str:
    if rate is None:
        return "n/a"
    return f"{rate * 100.0:.1f}%"


def _fmt_num(val: float | int | None, *, digits: int = 2) -> str:
    if val is None:
        return "n/a"
    if isinstance(val, int):
        return str(val)
    return f"{val:.{digits}f}"


def format_metrics_markdown(summary: MetricsSummary) -> str:
    hypo_mean_str = (
        f"${summary.hypothetical_cost_mean_usd:.6f}"
        if summary.hypothetical_cost_mean_usd is not None
        else "unknown"
    )
    hypo_total_str = (
        f"${summary.hypothetical_cost_total_usd:.6f}"
        if summary.hypothetical_cost_total_usd is not None
        else "unknown"
    )
    lines = [
        "# Upgrade Risk Analyst — Operational Metrics Report",
        "",
        f"- **Reports analyzed:** {summary.sample_count}",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Latency p50 | {_fmt_ms(summary.latency_p50_ms)} |",
        f"| Latency p95 | {_fmt_ms(summary.latency_p95_ms)} |",
        (
            f"| LLM requests / report (mean / p50 / p95 / max) | "
            f"{_fmt_num(summary.requests_mean)} / {_fmt_num(summary.requests_p50)} / "
            f"{_fmt_num(summary.requests_p95)} / {_fmt_num(summary.requests_max)} |"
        ),
        (
            f"| Tokens / report (mean / p50 / p95 / total) | "
            f"{_fmt_num(summary.tokens_mean, digits=1)} / "
            f"{_fmt_num(summary.tokens_p50, digits=1)} / "
            f"{_fmt_num(summary.tokens_p95, digits=1)} / {summary.tokens_total} |"
        ),
        (
            f"| Tool error rate | {_fmt_pct(summary.tool_error_rate)} "
            f"({summary.tool_errors_total}/{summary.tool_calls_total}) |"
        ),
        (
            f"| Groundedness rate | {_fmt_pct(summary.groundedness_rate_mean)} "
            f"({summary.groundedness_samples} report(s)) |"
        ),
        (f"| Hypothetical cost (mean / total, USD) | {hypo_mean_str} / {hypo_total_str} |"),
        "",
        "## Step-Count Distribution",
        "",
    ]

    if not summary.step_count_distribution:
        lines.append("No step counts recorded in the provided inputs.")
    else:
        lines.extend(
            [
                (
                    f"- **Summary:** min={summary.steps_min}, p50={_fmt_num(summary.steps_p50)}, "
                    f"p95={_fmt_num(summary.steps_p95)}, max={summary.steps_max}"
                ),
                "",
                "| Steps | Reports |",
                "| ---: | ---: |",
            ]
        )
        for step_count, count in summary.step_count_distribution.items():
            lines.append(f"| {step_count} | {count} |")

    lines.append("")
    return "\n".join(lines)
