import base64

import httpx
import respx

from app.ingestion.changelog import (
    discover_and_slice_changelogs,
    extract_version_from_heading,
    slice_changelog_sections,
)
from app.ingestion.github_client import GitHubClient


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def test_extract_version_from_heading() -> None:
    assert extract_version_from_heading("v2.1.0 (2025-02-01)") == "2.1.0"
    assert extract_version_from_heading("[1.4.0] - 2024-08-12") == "1.4.0"
    assert extract_version_from_heading("Release 2.0.0rc1") == "2.0.0rc1"
    assert extract_version_from_heading("Unreleased") is None


def test_slice_markdown_changelog_keeps_window_only() -> None:
    md = """# Changelog

## 1.3.0 (2025-04-01)
Too new.

## [1.2.0] - 2025-03-01
Removed legacy API.

## v1.1.0
Deprecated old option.

## 1.0.0
Baseline release.
"""
    sections = slice_changelog_sections(
        md,
        "1.0.0",
        "1.2.0",
        package="demo",
        version_window="1.0.0..1.2.0",
        source_path="CHANGELOG.md",
        url="https://github.com/org/demo/blob/v1.2.0/CHANGELOG.md",
    )

    assert [s.version for s in sections] == ["1.2.0", "1.1.0"]
    assert "Removed legacy API." in sections[0].body
    assert "Deprecated old option." in sections[1].body


def test_slice_rst_changelog_sections() -> None:
    rst = """Changelog
=========

Version 2.0.0
-------------
Breaking change in parser.

Version 1.5.0
-------------
Old version.
"""
    sections = slice_changelog_sections(
        rst,
        "1.5.0",
        "2.0.0",
        package="demo",
        version_window="1.5.0..2.0.0",
        source_path="CHANGES.rst",
        url="https://github.com/org/demo/blob/v2.0.0/CHANGES.rst",
    )

    assert len(sections) == 1
    assert sections[0].version == "2.0.0"
    assert "Breaking change in parser." in sections[0].body


def test_migration_guide_without_version_headings_is_preserved() -> None:
    guide = """# Upgrading from 1.x to 2.x

Replace `old_client()` with `Client()`.
"""
    sections = slice_changelog_sections(
        guide,
        "1.9.0",
        "2.0.0",
        package="demo",
        version_window="1.9.0..2.0.0",
        source_path="docs/migration.md",
        url="https://github.com/org/demo/blob/v2.0.0/docs/migration.md",
    )

    assert len(sections) == 1
    assert sections[0].heading == "migration.md"
    assert "Replace `old_client()`" in sections[0].body


@respx.mock
async def test_discover_and_slice_changelogs_fetches_root_and_docs() -> None:
    changelog_md = "# Changelog\n\n## 2.0.0\nDrop Python 3.8.\n\n## 1.0.0\nInitial.\n"
    migration_md = "# Migration Guide\n\nSwitch to v2 config format.\n"

    respx.get("https://api.github.com/repos/org/demo/contents?ref=v2.0.0").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"type": "file", "name": "README.md", "path": "README.md"},
                {"type": "file", "name": "CHANGELOG.md", "path": "CHANGELOG.md"},
            ],
        )
    )
    respx.get("https://api.github.com/repos/org/demo/contents/docs?ref=v2.0.0").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"type": "file", "name": "index.md", "path": "docs/index.md"},
                {"type": "file", "name": "migration.md", "path": "docs/migration.md"},
            ],
        )
    )
    respx.get("https://api.github.com/repos/org/demo/contents/CHANGELOG.md?ref=v2.0.0").mock(
        return_value=httpx.Response(
            200,
            json={
                "type": "file",
                "size": len(changelog_md),
                "encoding": "base64",
                "content": _b64(changelog_md),
                "html_url": "https://github.com/org/demo/blob/v2.0.0/CHANGELOG.md",
            },
        )
    )
    respx.get("https://api.github.com/repos/org/demo/contents/docs/migration.md?ref=v2.0.0").mock(
        return_value=httpx.Response(
            200,
            json={
                "type": "file",
                "size": len(migration_md),
                "encoding": "base64",
                "content": _b64(migration_md),
                "html_url": "https://github.com/org/demo/blob/v2.0.0/docs/migration.md",
            },
        )
    )

    async with (
        httpx.AsyncClient(base_url="https://api.github.com", verify=False) as raw,
        GitHubClient(http_client=raw) as github,
    ):
        sections = await discover_and_slice_changelogs(
            github,
            "org",
            "demo",
            "v2.0.0",
            package="demo",
            from_version="1.0.0",
            to_version="2.0.0",
        )

    assert len(sections) == 2
    assert sections[0].source_path == "CHANGELOG.md"
    assert sections[0].version == "2.0.0"
    assert sections[1].source_path == "docs/migration.md"
