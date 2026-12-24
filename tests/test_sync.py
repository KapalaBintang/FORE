import base64

import httpx
import respx

from app.db.repository import InMemoryIngestionStore
from app.ingestion.github_client import GitHubClient
from app.ingestion.pypi_client import PyPIClient
from app.ingestion.sync import SyncLimits, SyncService


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _mock_pypi_pair() -> None:
    respx.get("https://pypi.org/pypi/demo/json").mock(
        return_value=httpx.Response(
            200,
            json={"info": {"name": "demo"}, "releases": {"1.0.0": [], "2.0.0": []}},
        )
    )
    respx.get("https://pypi.org/pypi/demo/1.0.0/json").mock(
        return_value=httpx.Response(
            200,
            json={
                "info": {
                    "requires_python": ">=3.9",
                    "requires_dist": ["httpx>=0.25"],
                    "project_urls": {"Source": "https://github.com/org/demo"},
                },
                "urls": [{"upload_time_iso_8601": "2025-01-01T00:00:00Z", "yanked": False}],
            },
        )
    )
    respx.get("https://pypi.org/pypi/demo/2.0.0/json").mock(
        return_value=httpx.Response(
            200,
            json={
                "info": {
                    "requires_python": ">=3.11",
                    "requires_dist": ["httpx>=0.28"],
                    "project_urls": {"Source": "https://github.com/org/demo"},
                },
                "urls": [{"upload_time_iso_8601": "2025-02-01T00:00:00Z", "yanked": False}],
            },
        )
    )


@respx.mock
async def test_sync_full_and_fast_incremental_second_run() -> None:
    _mock_pypi_pair()
    changelog = "# Changelog\n\n## 2.0.0\nDrop Python 3.9 and 3.10.\n\n## 1.0.0\nInitial.\n"

    tags_route = respx.get("https://api.github.com/repos/org/demo/tags?per_page=100").mock(
        return_value=httpx.Response(
            200,
            json=[{"name": "v1.0.0"}, {"name": "v2.0.0"}],
        )
    )
    respx.get("https://api.github.com/repos/org/demo/releases?per_page=100").mock(
        side_effect=[
            httpx.Response(
                200,
                json=[
                    {
                        "tag_name": "v2.0.0",
                        "name": "2.0.0",
                        "body": "Major release",
                        "html_url": "https://github.com/org/demo/releases/tag/v2.0.0",
                        "published_at": "2025-02-01T00:00:00Z",
                    },
                    {
                        "tag_name": "v1.0.0",
                        "name": "1.0.0",
                        "body": "Initial",
                        "html_url": "https://github.com/org/demo/releases/tag/v1.0.0",
                        "published_at": "2025-01-01T00:00:00Z",
                    },
                ],
                headers={"ETag": '"rel-1"'},
            ),
            httpx.Response(304),
        ]
    )
    respx.get("https://api.github.com/repos/org/demo/compare/v1.0.0...v2.0.0").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "html_url": "https://github.com/org/demo/compare/v1.0.0...v2.0.0",
                    "total_commits": 1,
                    "commits": [
                        {
                            "sha": "abc",
                            "html_url": "https://github.com/org/demo/commit/abc",
                            "commit": {
                                "message": "Drop old python",
                                "author": {"name": "dev", "date": "2025-01-15T00:00:00Z"},
                            },
                        }
                    ],
                    "files": [{"filename": "pyproject.toml", "status": "modified", "changes": 2}],
                },
                headers={"ETag": '"cmp-1"'},
            ),
            httpx.Response(304),
        ]
    )
    contents_route = respx.get("https://api.github.com/repos/org/demo/contents?ref=v2.0.0").mock(
        return_value=httpx.Response(
            200,
            json=[{"type": "file", "name": "CHANGELOG.md", "path": "CHANGELOG.md"}],
        )
    )
    respx.get("https://api.github.com/repos/org/demo/contents/docs?ref=v2.0.0").mock(
        return_value=httpx.Response(404)
    )
    respx.get("https://api.github.com/repos/org/demo/contents/doc?ref=v2.0.0").mock(
        return_value=httpx.Response(404)
    )
    respx.get("https://api.github.com/repos/org/demo/contents/CHANGELOG.md?ref=v2.0.0").mock(
        return_value=httpx.Response(
            200,
            json={
                "type": "file",
                "size": len(changelog),
                "encoding": "base64",
                "content": _b64(changelog),
                "html_url": "https://github.com/org/demo/blob/v2.0.0/CHANGELOG.md",
            },
        )
    )
    respx.get("https://api.github.com/repos/org/demo/pulls").mock(
        side_effect=[
            httpx.Response(
                200,
                json=[
                    {
                        "number": 12,
                        "title": "Drop 3.9",
                        "body": "Breaking",
                        "html_url": "https://github.com/org/demo/pull/12",
                        "updated_at": "2025-01-20T00:00:00Z",
                        "merged_at": "2025-01-20T00:00:00Z",
                        "labels": [{"name": "breaking"}],
                        "user": {"login": "dev"},
                    }
                ],
                headers={"ETag": '"prs-1"'},
            ),
            httpx.Response(304),
        ]
    )
    respx.get("https://api.github.com/search/issues").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "incomplete_results": False,
                    "items": [
                        {
                            "number": 30,
                            "title": "Install fails on 3.10",
                            "body": "Regression",
                            "html_url": "https://github.com/org/demo/issues/30",
                            "state": "open",
                            "created_at": "2025-02-05T00:00:00Z",
                            "updated_at": "2025-02-05T00:00:00Z",
                            "labels": [{"name": "bug"}],
                            "comments": 2,
                        }
                    ],
                },
                headers={"ETag": '"iss-1"'},
            ),
            httpx.Response(304),
        ]
    )

    store = InMemoryIngestionStore()
    async with (
        httpx.AsyncClient(verify=False) as raw_pypi,
        httpx.AsyncClient(base_url="https://api.github.com", verify=False) as raw_gh,
        PyPIClient(http_client=raw_pypi) as pypi,
        GitHubClient(http_client=raw_gh) as github,
    ):
        service = SyncService(pypi=pypi, github=github, store=store)
        first = await service.sync("demo", "1.0.0", "2.0.0")

    assert first.status == "complete"
    assert first.releases_count == 1
    assert first.changelog_sections_count == 1
    assert first.commits_count == 1
    assert first.prs_count == 1
    assert first.issues_count == 1
    assert tags_route.call_count == 1
    assert contents_route.call_count == 1

    # Second run starts with a fresh GitHubClient seeded from persisted sync_state.etags.
    async with (
        httpx.AsyncClient(verify=False) as raw_pypi,
        httpx.AsyncClient(base_url="https://api.github.com", verify=False) as raw_gh,
        PyPIClient(http_client=raw_pypi) as pypi,
        GitHubClient(http_client=raw_gh) as github,
    ):
        service = SyncService(pypi=pypi, github=github, store=store)
        second = await service.sync("demo", "1.0.0", "2.0.0")

    assert second.status == "complete"
    assert second.not_modified_hits == 4
    assert tags_route.call_count == 1
    assert contents_route.call_count == 1
    assert second.releases_count == 1
    assert second.changelog_sections_count == 1
    assert second.prs_count == 1
    assert second.issues_count == 1


@respx.mock
async def test_sync_reports_unmapped_tags_explicitly() -> None:
    _mock_pypi_pair()
    respx.get("https://api.github.com/repos/org/demo/releases?per_page=100").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.get("https://api.github.com/repos/org/demo/tags?per_page=100").mock(
        return_value=httpx.Response(200, json=[{"name": "v1.0.0"}])
    )

    store = InMemoryIngestionStore()
    async with (
        httpx.AsyncClient(verify=False) as raw_pypi,
        httpx.AsyncClient(base_url="https://api.github.com", verify=False) as raw_gh,
        PyPIClient(http_client=raw_pypi) as pypi,
        GitHubClient(http_client=raw_gh) as github,
    ):
        service = SyncService(pypi=pypi, github=github, store=store)
        summary = await service.sync("demo", "1.0.0", "2.0.0")

    assert summary.status == "unmapped_tags"
    assert summary.from_tag.matched is True
    assert summary.to_tag.matched is False
    assert any("2.0.0" in note for note in summary.notes)
    stored_state = store.get_sync_state("demo", "1.0.0..2.0.0")
    assert stored_state is not None
    assert stored_state.status == "unmapped_tags"


@respx.mock
async def test_sync_caps_window_and_flags_truncation() -> None:
    _mock_pypi_pair()
    respx.get("https://api.github.com/repos/org/demo/tags?per_page=100").mock(
        return_value=httpx.Response(200, json=[{"name": "v1.0.0"}, {"name": "v2.0.0"}])
    )
    respx.get("https://api.github.com/repos/org/demo/releases?per_page=100").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.get("https://api.github.com/repos/org/demo/compare/v1.0.0...v2.0.0").mock(
        return_value=httpx.Response(
            200,
            json={
                "html_url": "https://github.com/org/demo/compare/v1.0.0...v2.0.0",
                "total_commits": 5,
                "commits": [
                    {"sha": "1", "commit": {"message": "c1"}},
                    {"sha": "2", "commit": {"message": "c2"}},
                ],
                "files": [],
            },
        )
    )
    respx.get("https://api.github.com/repos/org/demo/contents?ref=v2.0.0").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.get("https://api.github.com/repos/org/demo/contents/docs?ref=v2.0.0").mock(
        return_value=httpx.Response(404)
    )
    respx.get("https://api.github.com/repos/org/demo/contents/doc?ref=v2.0.0").mock(
        return_value=httpx.Response(404)
    )
    respx.get("https://api.github.com/repos/org/demo/pulls").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "number": 1,
                    "title": "PR 1",
                    "updated_at": "2025-01-10T00:00:00Z",
                    "merged_at": "2025-01-10T00:00:00Z",
                },
                {
                    "number": 2,
                    "title": "PR 2",
                    "updated_at": "2025-01-11T00:00:00Z",
                    "merged_at": "2025-01-11T00:00:00Z",
                },
            ],
        )
    )
    respx.get("https://api.github.com/search/issues").mock(
        return_value=httpx.Response(
            200,
            json={
                "total_count": 2,
                "incomplete_results": False,
                "items": [
                    {"number": 10, "title": "I1", "created_at": "2025-02-02T00:00:00Z"},
                    {"number": 11, "title": "I2", "created_at": "2025-02-03T00:00:00Z"},
                ],
            },
        )
    )

    store = InMemoryIngestionStore()
    limits = SyncLimits(max_commits=1, max_prs=1, max_issues=1)
    async with (
        httpx.AsyncClient(verify=False) as raw_pypi,
        httpx.AsyncClient(base_url="https://api.github.com", verify=False) as raw_gh,
        PyPIClient(http_client=raw_pypi) as pypi,
        GitHubClient(http_client=raw_gh) as github,
    ):
        service = SyncService(pypi=pypi, github=github, store=store, limits=limits)
        summary = await service.sync("demo", "1.0.0", "2.0.0")

    assert summary.status == "partial"
    assert summary.commits_count == 1
    assert summary.prs_count == 1
    assert summary.issues_count == 1
    assert summary.truncated["commits"] is True
    assert summary.truncated["prs"] is True
    assert summary.truncated["issues"] is True
