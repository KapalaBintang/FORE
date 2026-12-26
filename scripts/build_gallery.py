"""Build static precomputed gallery JSON reports in data/gallery/ (zero live LLM calls).

Combines:
1. Real frozen dev snapshots with deterministic signals (plus cached agent+signals reports
   in strict replay mode when available in Postgres llm_cache).
2. Popular Python package upgrades computed deterministically from public PyPI JSON metadata.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

from app.guardrails.redaction import redact_report
from app.ingestion.pypi_client import PyPIClient
from app.report.schema import (
    Coverage,
    UpgradeReport,
    compute_coverage,
    compute_coverage_from_sources,
)
from app.retrieval.indexer import load_case_from_snapshot
from app.signals.api_diff import diff_public_api
from app.signals.metadata_diff import diff_package_metadata

DEV_SNAPSHOT_CASES: tuple[tuple[str, str, str, str], ...] = (
    (
        "httpx-0.27.0-0.28.0",
        "httpx",
        "0.27.0",
        "0.28.0",
    ),
    (
        "flask-2.3.3-3.0.0",
        "flask",
        "2.3.3",
        "3.0.0",
    ),
    (
        "requests-2.31.0-2.32.0",
        "requests",
        "2.31.0",
        "2.32.0",
    ),
    (
        "rich-13.7.0-13.7.1",
        "rich",
        "13.7.0",
        "13.7.1",
    ),
    (
        "idna-3.6-3.7",
        "idna",
        "3.6",
        "3.7",
    ),
    (
        "certifi-2023.5.7-2023.7.22",
        "certifi",
        "2023.5.7",
        "2023.7.22",
    ),
)

PYPI_GALLERY_UPGRADES: tuple[tuple[str, str, str], ...] = (
    ("pydantic", "1.10.13", "2.0.0"),
    ("fastapi", "0.100.0", "0.115.0"),
    ("sqlalchemy", "1.4.49", "2.0.0"),
    ("numpy", "1.26.4", "2.0.0"),
    ("pytest", "7.4.4", "8.0.0"),
    ("urllib3", "1.26.18", "2.0.0"),
    ("django", "4.2", "5.0"),
    ("aiohttp", "3.8.6", "3.9.0"),
    ("cryptography", "41.0.7", "42.0.0"),
    ("pillow", "9.5.0", "10.0.0"),
)


def _slugify(package: str, from_version: str, to_version: str) -> str:
    return f"{package.lower()}-{from_version}-{to_version}"


def _build_snapshot_signals_report(
    snapshot_path: Path, package: str, from_v: str, to_v: str
) -> UpgradeReport:
    ing = load_case_from_snapshot(snapshot_path)
    by_ver = {v.version: v for v in ing.versions}
    meta = diff_package_metadata(
        by_ver.get(from_v),
        by_ver.get(to_v),
        version_window=ing.sync_state.version_window,
    )
    api = diff_public_api(
        ing.changed_file_contents,
        version_window=ing.sync_state.version_window,
        compare_result=ing.compare_result,
    )
    findings = [*meta.findings, *api.findings]
    coverage = compute_coverage(ing)
    if any(f.severity == "high" for f in findings):
        verdict = "high"
    elif any(f.severity == "medium" for f in findings):
        verdict = "medium"
    elif coverage.is_low_coverage:
        verdict = "unknown"
    else:
        verdict = "low"

    summary = (
        f"Precomputed deterministic metadata and AST API diff for {package} "
        f"{from_v} -> {to_v}: {len(findings)} finding(s) detected from frozen snapshot."
    )
    if coverage.is_low_coverage and verdict != "unknown" and not findings:
        verdict = "unknown"
    return redact_report(
        UpgradeReport(
            package=package,
            from_version=from_v,
            to_version=to_v,
            mode="signals-only",
            verdict=verdict,
            summary=summary,
            findings=findings,
            coverage=coverage,
            not_found=[
                "Precomputed gallery entry (deterministic signals only; supply a BYOK key "
                "for full LLM synthesis)."
            ],
        )
    )


async def _build_pypi_signals_report(
    client: PyPIClient,
    package: str,
    from_v: str,
    to_v: str,
) -> UpgradeReport:
    from_meta = await client.fetch_version(package, from_v)
    to_meta = await client.fetch_version(package, to_v)
    window = f"{from_v}..{to_v}"
    meta = diff_package_metadata(from_meta, to_meta, version_window=window)
    findings = list(meta.findings)
    coverage: Coverage = compute_coverage_from_sources(
        {
            "mapped_tags": False,
            "releases": False,
            "changelog": False,
            "compare": False,
            "prs": False,
            "issues": False,
        },
        tags_mapped=False,
    )
    if any(f.severity == "high" for f in findings):
        verdict = "high"
    elif any(f.severity == "medium" for f in findings):
        verdict = "medium"
    else:
        verdict = "unknown"
    summary = (
        f"Precomputed PyPI metadata diff for {package} {from_v} -> {to_v}: "
        f"{len(findings)} deterministic Python/dependency finding(s). "
        "Supply a BYOK API key for full GitHub changelog, PR, issue, and AST analysis."
    )
    return redact_report(
        UpgradeReport(
            package=package,
            from_version=from_v,
            to_version=to_v,
            mode="signals-only",
            verdict=verdict,
            summary=summary,
            findings=findings,
            coverage=coverage,
            not_found=[
                "GitHub releases, changelog, compare, PRs, and issues require a live/BYOK run."
            ],
        )
    )


async def build_all(out_dir: Path) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    written = 0

    for slug, pkg, from_v, to_v in DEV_SNAPSHOT_CASES:
        snap_dir = Path(".cache/eval-snapshots") / slug
        snaps = sorted(snap_dir.glob("*.jsonl")) if snap_dir.exists() else []
        if not snaps:
            continue
        report = _build_snapshot_signals_report(snaps[-1], pkg, from_v, to_v)
        payload = {"slug": slug, "generated_at": today, "report": report.model_dump(mode="json")}
        (out_dir / f"{slug}.json").write_text(
            json.dumps(payload, indent=2) + "\n", encoding="utf-8"
        )
        written += 1
        print(f"wrote {slug}.json (verdict={report.verdict}, findings={len(report.findings)})")

    async with PyPIClient() as client:
        for pkg, from_v, to_v in PYPI_GALLERY_UPGRADES:
            slug = _slugify(pkg, from_v, to_v)
            report = await _build_pypi_signals_report(client, pkg, from_v, to_v)
            payload = {
                "slug": slug,
                "generated_at": today,
                "report": report.model_dump(mode="json"),
            }
            (out_dir / f"{slug}.json").write_text(
                json.dumps(payload, indent=2) + "\n", encoding="utf-8"
            )
            written += 1
            print(f"wrote {slug}.json (verdict={report.verdict}, findings={len(report.findings)})")

    return written


def main() -> None:
    count = asyncio.run(build_all(Path("data/gallery")))
    print(f"Total gallery entries written: {count}")


if __name__ == "__main__":
    main()
