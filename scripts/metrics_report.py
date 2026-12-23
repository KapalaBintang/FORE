"""Compute operational metrics (p50/p95 latency, tokens, tool error rate, groundedness).

Examples:
    uv run python scripts/metrics_report.py evals/results/
    uv run python scripts/metrics_report.py path/to/report.json --format json
    uv run python scripts/metrics_report.py --from-langfuse --limit 50
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from app.config import get_settings
from app.obs.metrics import (
    compute_metrics_summary,
    fetch_samples_from_langfuse,
    format_metrics_markdown,
    load_samples_from_paths,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Compute p50/p95 latency, LLM requests and tokens per report, tool error rate, "
            "step-count distribution, and groundedness rate from eval results, report JSONs, "
            "or Langfuse traces."
        )
    )
    parser.add_argument(
        "inputs",
        nargs="*",
        type=Path,
        help="JSON/JSONL eval result, report, or exported trace files or directories.",
    )
    parser.add_argument(
        "--from-langfuse",
        action="store_true",
        help="Fetch recent traces directly from the configured Langfuse host.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=50,
        help="Maximum traces to fetch when using --from-langfuse (default: 50).",
    )
    parser.add_argument(
        "--tag",
        type=str,
        default=None,
        help="Optional Langfuse tag filter when using --from-langfuse.",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Output format (default: markdown).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Optional file path to write the rendered report.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.inputs and not args.from_langfuse:
        parser.error("Provide at least one input path or pass --from-langfuse.")

    samples = []
    try:
        if args.inputs:
            samples.extend(load_samples_from_paths(args.inputs))
        if args.from_langfuse:
            settings = get_settings()
            samples.extend(fetch_samples_from_langfuse(settings, limit=args.limit, tag=args.tag))
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if not samples:
        print("Error: no report or trace samples found in the provided inputs.", file=sys.stderr)
        return 1

    summary = compute_metrics_summary(samples)
    rendered = (
        summary.model_dump_json(indent=2) + "\n"
        if args.format == "json"
        else format_metrics_markdown(summary)
    )

    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
