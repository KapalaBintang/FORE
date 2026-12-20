import base64
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from app import __version__
from app.ingestion.exceptions import GitHubAPIError

GITHUB_API_BASE = "https://api.github.com"
_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="([^"]+)"')


@dataclass(slots=True)
class ListFetchResult:
    items: list[dict[str, Any]]
    truncated: bool = False
    not_modified: bool = False


@dataclass(slots=True)
class CompareFetchResult:
    data: dict[str, Any] | None
    commits_truncated: bool = False
    files_truncated: bool = False
    not_modified: bool = False


def parse_next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for url, rel in _LINK_RE.findall(link_header):
        if rel != "next":
            continue
        parsed = urlparse(url)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() != "api.github.com":
            raise GitHubAPIError(f"Refusing to follow non-GitHub pagination URL: {url!r}")
        return url
    return None


def parse_github_datetime(raw: str | None) -> datetime | None:
    if not raw:
        return None
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


class GitHubClient:
    def __init__(
        self,
        *,
        token: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._owns_client = http_client is None
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": f"repo-analyst/{__version__}",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._headers = headers
        self._client = http_client or httpx.AsyncClient(
            base_url=GITHUB_API_BASE,
            timeout=timeout,
            headers=headers,
        )

    async def __aenter__(self) -> "GitHubClient":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _build_url(self, path_or_url: str) -> str:
        if path_or_url.startswith("https://"):
            parsed = urlparse(path_or_url)
            if (parsed.hostname or "").lower() != "api.github.com":
                raise GitHubAPIError(f"Refusing to request non-GitHub host: {path_or_url!r}")
            return path_or_url
        return f"{GITHUB_API_BASE}/{path_or_url.lstrip('/')}"

    async def _request(
        self,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        url = self._build_url(path_or_url)
        response = await self._client.get(url, params=params, headers=self._headers)
        if response.status_code >= 400:
            raise GitHubAPIError(
                f"GitHub API returned HTTP {response.status_code} for {url}",
                status_code=response.status_code,
            )
        return response

    async def _paginate(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        max_items: int,
    ) -> ListFetchResult:
        items: list[dict[str, Any]] = []
        truncated = False
        next_url: str | None = path
        next_params: dict[str, Any] | None = dict(params) if params else None

        while next_url is not None:
            response = await self._request(next_url, params=next_params)
            next_params = None
            page = response.json()
            if not isinstance(page, list):
                raise GitHubAPIError(f"Expected list response from GitHub endpoint {next_url}")

            link_next = parse_next_link(response.headers.get("link"))
            for entry in page:
                if len(items) >= max_items:
                    truncated = True
                    return ListFetchResult(items=items, truncated=True)
                items.append(entry)

            if len(items) >= max_items and link_next is not None:
                truncated = True
                break
            next_url = link_next

        return ListFetchResult(items=items, truncated=truncated)

    async def list_tags(
        self,
        owner: str,
        repo: str,
        *,
        max_tags: int = 500,
    ) -> tuple[list[str], bool]:
        result = await self._paginate(
            f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/tags",
            params={"per_page": 100},
            max_items=max_tags,
        )
        tags = [str(item["name"]) for item in result.items if item.get("name")]
        return tags, result.truncated

    async def list_releases(
        self,
        owner: str,
        repo: str,
        *,
        max_releases: int = 200,
    ) -> ListFetchResult:
        return await self._paginate(
            f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/releases",
            params={"per_page": 100},
            max_items=max_releases,
        )

    async def compare_tags(
        self,
        owner: str,
        repo: str,
        base_tag: str,
        head_tag: str,
        *,
        max_commits: int = 250,
        max_files: int = 300,
    ) -> CompareFetchResult:
        base_enc = quote(base_tag, safe="")
        head_enc = quote(head_tag, safe="")
        path = (
            f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/compare/{base_enc}...{head_enc}"
        )
        response = await self._request(path)
        payload: dict[str, Any] = response.json()

        commits: list[dict[str, Any]] = payload.get("commits") or []
        files: list[dict[str, Any]] = payload.get("files") or []
        total_commits = int(payload.get("total_commits", len(commits)))

        commits_truncated = len(commits) > max_commits or total_commits > len(commits)
        files_truncated = len(files) > max_files

        bounded = dict(payload)
        bounded["commits"] = commits[:max_commits]
        bounded["files"] = files[:max_files]
        return CompareFetchResult(
            data=bounded,
            commits_truncated=commits_truncated,
            files_truncated=files_truncated,
        )

    async def list_merged_prs(
        self,
        owner: str,
        repo: str,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        max_prs: int = 200,
    ) -> ListFetchResult:
        matched: list[dict[str, Any]] = []
        truncated = False
        next_url: str | None = f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/pulls"
        next_params: dict[str, Any] | None = {
            "state": "closed",
            "sort": "updated",
            "direction": "desc",
            "per_page": 100,
        }

        while next_url is not None:
            response = await self._request(next_url, params=next_params)
            next_params = None
            page = response.json()
            if not isinstance(page, list):
                raise GitHubAPIError(f"Expected list response from GitHub endpoint {next_url}")

            stop_paging = False
            for pr in page:
                updated_at = parse_github_datetime(pr.get("updated_at"))
                if since is not None and updated_at is not None and updated_at < since:
                    stop_paging = True
                    break

                merged_at = parse_github_datetime(pr.get("merged_at"))
                if merged_at is None:
                    continue
                if since is not None and merged_at < since:
                    continue
                if until is not None and merged_at > until:
                    continue

                if len(matched) >= max_prs:
                    truncated = True
                    return ListFetchResult(items=matched, truncated=True)
                matched.append(pr)

            if stop_paging:
                break
            next_url = parse_next_link(response.headers.get("link"))

        return ListFetchResult(items=matched, truncated=truncated)

    async def list_post_release_issues(
        self,
        owner: str,
        repo: str,
        *,
        since: datetime | None = None,
        max_issues: int = 200,
    ) -> ListFetchResult:
        matched: list[dict[str, Any]] = []
        truncated = False
        next_url: str | None = f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/issues"
        next_params: dict[str, Any] | None = {
            "state": "all",
            "sort": "created",
            "direction": "desc",
            "per_page": 100,
        }
        if since is not None:
            next_params["since"] = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

        while next_url is not None:
            response = await self._request(next_url, params=next_params)
            next_params = None
            page = response.json()
            if not isinstance(page, list):
                raise GitHubAPIError(f"Expected list response from GitHub endpoint {next_url}")

            stop_paging = False
            for item in page:
                if "pull_request" in item:
                    continue
                created_at = parse_github_datetime(item.get("created_at"))
                if since is not None and created_at is not None and created_at < since:
                    stop_paging = True
                    break

                if len(matched) >= max_issues:
                    truncated = True
                    return ListFetchResult(items=matched, truncated=True)
                matched.append(item)

            if stop_paging:
                break
            next_url = parse_next_link(response.headers.get("link"))

        return ListFetchResult(items=matched, truncated=truncated)

    async def list_directory(
        self,
        owner: str,
        repo: str,
        path: str = "",
        *,
        ref: str,
    ) -> list[dict[str, Any]]:
        clean_path = "/".join(quote(seg, safe="") for seg in path.strip("/").split("/") if seg)
        endpoint = f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/contents"
        if clean_path:
            endpoint = f"{endpoint}/{clean_path}"
        try:
            response = await self._request(endpoint, params={"ref": ref})
        except GitHubAPIError as exc:
            if exc.status_code == 404:
                return []
            raise
        data = response.json()
        return data if isinstance(data, list) else []

    async def get_file_at_tag(
        self,
        owner: str,
        repo: str,
        path: str,
        *,
        ref: str,
        max_bytes: int = 1_000_000,
    ) -> tuple[str, str] | None:
        clean_path = "/".join(quote(seg, safe="") for seg in path.strip("/").split("/") if seg)
        endpoint = f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/contents/{clean_path}"
        try:
            response = await self._request(endpoint, params={"ref": ref})
        except GitHubAPIError as exc:
            if exc.status_code == 404:
                return None
            raise

        data = response.json()
        if not isinstance(data, dict) or data.get("type") != "file":
            return None
        if int(data.get("size", 0)) > max_bytes:
            return None
        raw_content = data.get("content")
        if not isinstance(raw_content, str):
            return None
        encoding = data.get("encoding")
        if encoding == "base64":
            decoded = base64.b64decode(raw_content).decode("utf-8", errors="replace")
        else:
            decoded = raw_content
        html_url = str(
            data.get("html_url") or f"https://github.com/{owner}/{repo}/blob/{ref}/{path}"
        )
        return decoded, html_url
