import base64
from datetime import UTC, datetime

import httpx
import pytest
import respx

from app.ingestion.exceptions import GitHubAPIError
from app.ingestion.github_client import GitHubClient, parse_next_link


def _mock_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url="https://api.github.com", verify=False)


def test_parse_next_link_allows_only_api_github() -> None:
    header = (
        '<https://api.github.com/repos/a/b/tags?page=2>; rel="next", '
        '<https://api.github.com/repos/a/b/tags?page=5>; rel="last"'
    )
    assert parse_next_link(header) == "https://api.github.com/repos/a/b/tags?page=2"
    assert parse_next_link('<https://api.github.com/repos/a/b/tags?page=1>; rel="prev"') is None

    with pytest.raises(GitHubAPIError):
        parse_next_link('<https://evil.example.com/tags?page=2>; rel="next"')


@respx.mock
async def test_list_tags_follows_link_pagination_and_truncates() -> None:
    next_link = '<https://api.github.com/repos/org/pkg/tags?per_page=100&page=2>; rel="next"'
    respx.get("https://api.github.com/repos/org/pkg/tags?per_page=100&page=2").mock(
        return_value=httpx.Response(
            200,
            json=[{"name": "v1.2.0"}, {"name": "v1.3.0"}],
        )
    )
    respx.get("https://api.github.com/repos/org/pkg/tags?per_page=100").mock(
        return_value=httpx.Response(
            200,
            json=[{"name": "v1.0.0"}, {"name": "v1.1.0"}],
            headers={"Link": next_link},
        )
    )

    async with _mock_client() as raw, GitHubClient(http_client=raw) as client:
        tags, truncated = await client.list_tags("org", "pkg", max_tags=3)

    assert tags == ["v1.0.0", "v1.1.0", "v1.2.0"]
    assert truncated is True


@respx.mock
async def test_compare_tags_url_encodes_and_flags_truncation() -> None:
    respx.get("https://api.github.com/repos/org/pkg/compare/release%2F1.0...release%2F2.0").mock(
        return_value=httpx.Response(
            200,
            json={
                "html_url": "https://github.com/org/pkg/compare/release/1.0...release/2.0",
                "total_commits": 5,
                "commits": [
                    {"sha": "1", "commit": {"message": "a"}},
                    {"sha": "2", "commit": {"message": "b"}},
                    {"sha": "3", "commit": {"message": "c"}},
                ],
                "files": [
                    {"filename": "a.py", "status": "modified"},
                    {"filename": "b.py", "status": "removed"},
                ],
            },
        )
    )

    async with _mock_client() as raw, GitHubClient(http_client=raw) as client:
        result = await client.compare_tags(
            "org",
            "pkg",
            "release/1.0",
            "release/2.0",
            max_commits=2,
            max_files=1,
        )

    assert result.data is not None
    assert len(result.data["commits"]) == 2
    assert len(result.data["files"]) == 1
    assert result.commits_truncated is True
    assert result.files_truncated is True


@respx.mock
async def test_list_merged_prs_filters_window_and_early_stops() -> None:
    page1 = respx.get(
        "https://api.github.com/repos/org/pkg/pulls",
        params={"state": "closed", "sort": "updated", "direction": "desc", "per_page": "100"},
    ).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "number": 10,
                    "title": "After window",
                    "updated_at": "2025-03-10T00:00:00Z",
                    "merged_at": "2025-03-10T00:00:00Z",
                },
                {
                    "number": 9,
                    "title": "Closed unmerged",
                    "updated_at": "2025-02-15T00:00:00Z",
                    "merged_at": None,
                },
                {
                    "number": 8,
                    "title": "Inside window",
                    "updated_at": "2025-02-10T00:00:00Z",
                    "merged_at": "2025-02-10T00:00:00Z",
                },
                {
                    "number": 7,
                    "title": "Before window triggers stop",
                    "updated_at": "2025-01-01T00:00:00Z",
                    "merged_at": "2025-01-01T00:00:00Z",
                },
            ],
            headers={
                "Link": '<https://api.github.com/repos/org/pkg/pulls?page=2>; rel="next"',
            },
        )
    )
    page2 = respx.get("https://api.github.com/repos/org/pkg/pulls", params={"page": "2"}).mock(
        return_value=httpx.Response(200, json=[])
    )

    since = datetime(2025, 2, 1, tzinfo=UTC)
    until = datetime(2025, 3, 1, tzinfo=UTC)
    async with _mock_client() as raw, GitHubClient(http_client=raw) as client:
        result = await client.list_merged_prs("org", "pkg", since=since, until=until)

    assert [pr["number"] for pr in result.items] == [8]
    assert result.truncated is False
    assert page1.called
    assert not page2.called


@respx.mock
async def test_list_post_release_issues_excludes_pull_requests() -> None:
    since = datetime(2025, 2, 1, tzinfo=UTC)
    respx.get("https://api.github.com/search/issues").mock(
        return_value=httpx.Response(
            200,
            json={
                "total_count": 3,
                "incomplete_results": False,
                "items": [
                    {
                        "number": 48,
                        "title": "Old issue before release",
                        "created_at": "2025-01-15T00:00:00Z",
                    },
                    {
                        "number": 49,
                        "title": "A PR returned by issues API",
                        "created_at": "2025-02-04T00:00:00Z",
                        "pull_request": {"url": "https://api.github.com/repos/org/pkg/pulls/49"},
                    },
                    {
                        "number": 50,
                        "title": "Regression in 2.0",
                        "created_at": "2025-02-05T00:00:00Z",
                    },
                ],
            },
        )
    )

    async with _mock_client() as raw, GitHubClient(http_client=raw) as client:
        result = await client.list_post_release_issues("org", "pkg", since=since)

    assert [item["number"] for item in result.items] == [50]


@respx.mock
async def test_list_post_release_issues_keeps_earliest_within_window_and_stops_at_window() -> None:
    since = datetime(2024, 5, 20, tzinfo=UTC)
    page1 = respx.get(
        "https://api.github.com/search/issues",
        params={
            "q": "repo:org/pkg is:issue created:2024-05-20T00:00:00Z..2024-08-18T00:00:00Z",
            "sort": "created",
            "order": "asc",
            "per_page": "100",
        },
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "total_count": 4,
                "incomplete_results": False,
                "items": [
                    {
                        "number": 102,
                        "title": "Earliest regression",
                        "created_at": "2024-05-21T01:00:00Z",
                    },
                    {
                        "number": 103,
                        "title": "Second regression",
                        "created_at": "2024-06-15T00:00:00Z",
                    },
                ],
            },
            headers={
                "Link": '<https://api.github.com/search/issues?page=2>; rel="next"',
            },
        )
    )
    page2 = respx.get("https://api.github.com/search/issues", params={"page": "2"}).mock(
        return_value=httpx.Response(
            200,
            json={
                "total_count": 4,
                "incomplete_results": False,
                "items": [
                    {
                        "number": 104,
                        "title": "Within 90-day window",
                        "created_at": "2024-08-10T00:00:00Z",
                    },
                    {
                        "number": 105,
                        "title": "Past 90-day window triggers stop",
                        "created_at": "2024-09-15T00:00:00Z",
                    },
                ],
            },
            headers={
                "Link": '<https://api.github.com/search/issues?page=3>; rel="next"',
            },
        )
    )
    page3 = respx.get("https://api.github.com/search/issues", params={"page": "3"}).mock(
        return_value=httpx.Response(200, json={"total_count": 0, "items": []})
    )

    async with _mock_client() as raw, GitHubClient(http_client=raw) as client:
        result = await client.list_post_release_issues(
            "org",
            "pkg",
            since=since,
            window_days=90,
            max_issues=200,
            max_pages=5,
        )

    assert [item["number"] for item in result.items] == [102, 103, 104]
    assert result.truncated is False
    assert page1.called
    assert page2.called
    assert not page3.called


@respx.mock
async def test_list_post_release_issues_bounds_requests_with_max_pages_and_marks_truncated() -> (
    None
):
    since = datetime(2024, 5, 20, tzinfo=UTC)
    page1 = respx.get(
        "https://api.github.com/search/issues",
        params={
            "q": "repo:org/pkg is:issue created:2024-05-20T00:00:00Z..2024-08-18T00:00:00Z",
            "sort": "created",
            "order": "asc",
            "per_page": "100",
        },
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "total_count": 250,
                "incomplete_results": False,
                "items": [
                    {"number": 201, "title": "Issue 1", "created_at": "2024-05-21T00:00:00Z"}
                ],
            },
            headers={
                "Link": '<https://api.github.com/search/issues?page=2>; rel="next"',
            },
        )
    )
    page2 = respx.get("https://api.github.com/search/issues", params={"page": "2"}).mock(
        return_value=httpx.Response(
            200,
            json={
                "total_count": 250,
                "incomplete_results": False,
                "items": [
                    {"number": 202, "title": "Issue 2", "created_at": "2024-05-22T00:00:00Z"}
                ],
            },
            headers={
                "Link": '<https://api.github.com/search/issues?page=3>; rel="next"',
            },
        )
    )
    page3 = respx.get("https://api.github.com/search/issues", params={"page": "3"}).mock(
        return_value=httpx.Response(200, json={"total_count": 0, "items": []})
    )

    async with _mock_client() as raw, GitHubClient(http_client=raw) as client:
        result = await client.list_post_release_issues(
            "org",
            "pkg",
            since=since,
            window_days=90,
            max_issues=200,
            max_pages=2,
        )

    assert [item["number"] for item in result.items] == [201, 202]
    assert result.truncated is True
    assert page1.called
    assert page2.called
    assert not page3.called


@respx.mock
async def test_get_file_at_tag_decodes_base64_and_handles_404() -> None:
    encoded = base64.b64encode(b"# Changelog\n\n## 2.0.0\nBreaking change\n").decode()
    respx.get(
        "https://api.github.com/repos/org/pkg/contents/CHANGELOG.md",
        params={"ref": "v2.0.0"},
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "type": "file",
                "size": 40,
                "encoding": "base64",
                "content": encoded,
                "html_url": "https://github.com/org/pkg/blob/v2.0.0/CHANGELOG.md",
            },
        )
    )
    respx.get(
        "https://api.github.com/repos/org/pkg/contents/MISSING.md",
        params={"ref": "v2.0.0"},
    ).mock(return_value=httpx.Response(404))

    async with _mock_client() as raw, GitHubClient(http_client=raw) as client:
        found = await client.get_file_at_tag("org", "pkg", "CHANGELOG.md", ref="v2.0.0")
        missing = await client.get_file_at_tag("org", "pkg", "MISSING.md", ref="v2.0.0")

    assert found == (
        "# Changelog\n\n## 2.0.0\nBreaking change\n",
        "https://github.com/org/pkg/blob/v2.0.0/CHANGELOG.md",
    )
    assert missing is None


@respx.mock
async def test_etag_caching_sends_if_none_match_and_handles_304() -> None:
    route = respx.get("https://api.github.com/repos/org/pkg/releases?per_page=100").mock(
        side_effect=[
            httpx.Response(
                200,
                json=[{"tag_name": "v2.0.0", "html_url": "https://github.com/org/pkg/releases/1"}],
                headers={"ETag": '"etag-releases-1"'},
            ),
            httpx.Response(304),
        ]
    )

    async with _mock_client() as raw, GitHubClient(http_client=raw) as client:
        first = await client.list_releases("org", "pkg")
        second = await client.list_releases("org", "pkg")

    assert first.not_modified is False
    assert len(first.items) == 1
    assert second.not_modified is True
    assert client.not_modified_hits == 1
    assert route.calls[1].request.headers["If-None-Match"] == '"etag-releases-1"'


@respx.mock
async def test_rate_limit_sleeps_until_reset_then_retries() -> None:
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    respx.get("https://api.github.com/repos/org/pkg/releases?per_page=100").mock(
        side_effect=[
            httpx.Response(
                403,
                headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1015"},
            ),
            httpx.Response(200, json=[{"tag_name": "v1.0.0"}]),
        ]
    )

    async with (
        _mock_client() as raw,
        GitHubClient(http_client=raw, sleep_fn=fake_sleep, time_fn=lambda: 1000.0) as client,
    ):
        result = await client.list_releases("org", "pkg")

    assert slept == [15.0]
    assert [item["tag_name"] for item in result.items] == ["v1.0.0"]


@respx.mock
async def test_retry_after_and_5xx_exponential_backoff() -> None:
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    respx.get("https://api.github.com/repos/org/pkg/compare/v1.0.0...v2.0.0").mock(
        side_effect=[
            httpx.Response(502),
            httpx.Response(503),
            httpx.Response(429, headers={"Retry-After": "4"}),
            httpx.Response(200, json={"total_commits": 0, "commits": [], "files": []}),
        ]
    )

    async with (
        _mock_client() as raw,
        GitHubClient(
            http_client=raw,
            sleep_fn=fake_sleep,
            backoff_base=1.0,
            max_retries=3,
        ) as client,
    ):
        result = await client.compare_tags("org", "pkg", "v1.0.0", "v2.0.0")

    assert slept == [1.0, 2.0, 4.0]
    assert result.data is not None


@respx.mock
async def test_5xx_exhausted_retries_raises_github_api_error() -> None:
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    respx.get("https://api.github.com/repos/org/pkg/compare/v1.0.0...v2.0.0").mock(
        return_value=httpx.Response(500)
    )

    async with (
        _mock_client() as raw,
        GitHubClient(
            http_client=raw,
            sleep_fn=fake_sleep,
            backoff_base=0.5,
            max_retries=2,
        ) as client,
    ):
        with pytest.raises(GitHubAPIError) as exc_info:
            await client.compare_tags("org", "pkg", "v1.0.0", "v2.0.0")

    assert exc_info.value.status_code == 500
    assert slept == [0.5, 1.0]
