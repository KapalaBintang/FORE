from datetime import UTC, datetime

from app.agent.context import (
    ContextBlock,
    build_budgeted_context,
    estimate_tokens_conservative,
)
from app.ingestion.models import ChangelogSection, CompareResult, IngestedCase, Release, SyncState
from app.report.render import render_report_markdown
from app.report.schema import (
    Finding,
    LLMReportDraft,
    compute_coverage,
    enforce_coverage_rule,
)


def _make_case(*, has_releases: bool, has_changelog: bool, mapped: bool = True) -> IngestedCase:
    now = datetime(2026, 2, 1, tzinfo=UTC)
    return IngestedCase(
        sync_state=SyncState(
            package="demo",
            from_version="1.0.0",
            to_version="2.0.0",
            version_window="1.0.0..2.0.0",
            from_tag="v1.0.0" if mapped else None,
            to_tag="v2.0.0" if mapped else None,
            status="complete" if mapped else "unmapped_tags",
            synced_at=now,
        ),
        releases=(
            [
                Release(
                    package="demo",
                    version_window="1.0.0..2.0.0",
                    tag_name="v2.0.0",
                    body="Breaking change",
                    url="https://github.com/org/demo/releases/tag/v2.0.0",
                )
            ]
            if has_releases
            else []
        ),
        changelog_sections=(
            [
                ChangelogSection(
                    package="demo",
                    version_window="1.0.0..2.0.0",
                    source_path="CHANGELOG.md",
                    heading="2.0.0",
                    version="2.0.0",
                    body="Removed old API.",
                    url="https://github.com/org/demo/blob/v2.0.0/CHANGELOG.md",
                )
            ]
            if has_changelog
            else []
        ),
        compare_result=(
            CompareResult(
                package="demo",
                version_window="1.0.0..2.0.0",
                base_tag="v1.0.0",
                head_tag="v2.0.0",
                url="https://github.com/org/demo/compare/v1.0.0...v2.0.0",
            )
            if mapped
            else None
        ),
    )


def test_coverage_rule_forces_unknown_when_coverage_is_low() -> None:
    sparse_case = _make_case(has_releases=False, has_changelog=False, mapped=True)
    coverage = compute_coverage(sparse_case)
    assert coverage.is_low_coverage is True
    assert "releases" in coverage.sources_missing
    assert "changelog" in coverage.sources_missing

    # Even if the LLM erroneously returns 'low', code forces 'unknown'.
    draft = LLMReportDraft(verdict="low", summary="Looks safe.")
    report = enforce_coverage_rule(
        draft,
        package="demo",
        from_version="1.0.0",
        to_version="2.0.0",
        mode="baseline-a",
        coverage=coverage,
    )
    assert report.verdict == "unknown"
    assert "unknown" in report.summary.lower()


def test_coverage_adequate_preserves_verdict_and_renders_markdown() -> None:
    rich_case = _make_case(has_releases=True, has_changelog=True, mapped=True)
    coverage = compute_coverage(rich_case)
    assert coverage.is_low_coverage is False

    draft = LLMReportDraft(
        verdict="high",
        summary="Removed public API.",
        findings=[
            Finding(
                id="F1",
                category="api_removed",
                severity="high",
                description="Removed legacy client.",
                affected_symbols=["demo.LegacyClient"],
                evidence=["https://github.com/org/demo/blob/v2.0.0/CHANGELOG.md"],
                confidence="high",
            )
        ],
        recommended_steps=["Replace LegacyClient with Client."],
    )
    report = enforce_coverage_rule(
        draft,
        package="demo",
        from_version="1.0.0",
        to_version="2.0.0",
        mode="baseline-a",
        coverage=coverage,
    )
    assert report.verdict == "high"

    md = render_report_markdown(report)
    assert "**Verdict:** `high`" in md
    assert "`demo.LegacyClient`" in md
    assert "https://github.com/org/demo/blob/v2.0.0/CHANGELOG.md" in md


def test_context_budget_prioritizes_changelog_and_records_truncation() -> None:
    assert estimate_tokens_conservative("one two three four") > 4

    blocks = [
        ContextBlock(
            source_type="issue",
            label="Issue #1",
            url="https://github.com/org/demo/issues/1",
            body=" ".join(["issue_word"] * 120),
            priority=2,
        ),
        ContextBlock(
            source_type="changelog",
            label="CHANGELOG.md 2.0.0",
            url="https://github.com/org/demo/blob/v2.0.0/CHANGELOG.md",
            body="Removed old_fn().",
            priority=0,
        ),
        ContextBlock(
            source_type="release",
            label="Release v2.0.0",
            url="https://github.com/org/demo/releases/tag/v2.0.0",
            body="Release notes summary.",
            priority=1,
        ),
    ]

    bundle = build_budgeted_context(blocks, max_tokens=120)
    assert "Removed old_fn()." in bundle.text
    assert "Release notes summary." in bundle.text
    assert bundle.truncated is True
    assert bundle.truncation_notes
