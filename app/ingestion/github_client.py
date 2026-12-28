import asyncio
import base64
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from app import __version__
from app.guardrails.policy import DEFAULT_POLICY, PolicyViolationError
from app.ingestion.exceptions import GitHubAPIError, GitHubRequestBudgetExceeded

GITHUB_API_BASE = "https://api.github.com"
_GITHUB_API_HOSTS = frozenset({"api.github.com"})
_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="([^"]+)"')

SleepFn = Callable[[float], Awaitable[None]]
TimeFn = Callable[[], float]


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
        try:
            return DEFAULT_POLICY.check_http_request("GET", url, allowed_hosts=_GITHUB_API_HOSTS)
        except PolicyViolationError as exc:
            raise GitHubAPIError(f"Refusing to follow non-GitHub pagination URL: {url!r}") from exc
    return None


def parse_github_datetime(raw: str | None) -> datetime | None:
    if not raw:
        return None
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _canonical_cache_key(url: str, params: dict[str, Any] | None) -> str:
    if not params:
        return url
    encoded = urlencode(sorted((str(k), str(v)) for k, v in params.items()))
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{encoded}"


class GitHubClient:
    def __init__(
        self,
        *,
        token: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        etags: dict[str, str] | None = None,
        sleep_fn: SleepFn = asyncio.sleep,
        time_fn: TimeFn = time.time,
        max_retries: int = 3,
        backoff_base: float = 1.0,
        max_rate_limit_wait: float = 120.0,
        timeout: float = 30.0,
        max_requests: int | None = None,
    ) -> None:
        self._owns_client = http_client is None
        self.etags: dict[str, str] = dict(etags) if etags is not None else {}
        self.not_modified_hits: int = 0
        self.requests_made: int = 0
        self._max_requests = max_requests
        self._sleep = sleep_fn
        self._time = time_fn
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._max_rate_limit_wait = max_rate_limit_wait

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
        url = (
            path_or_url if "://" in path_or_url else f"{GITHUB_API_BASE}/{path_or_url.lstrip('/')}"
        )
        try:
            return DEFAULT_POLICY.check_http_request("GET", url, allowed_hosts=_GITHUB_API_HOSTS)
        except PolicyViolationError as exc:
            raise GitHubAPIError(f"Refusing to request disallowed URL: {url!r}") from exc

    def _rate_limit_delay(self, response: httpx.Response) -> float | None:
        retry_after = response.headers.get("retry-after")
        if retry_after is not None:
            try:
                return max(0.0, min(float(retry_after), self._max_rate_limit_wait))
            except ValueError:
                return min(self._backoff_base, self._max_rate_limit_wait)

        remaining = response.headers.get("x-ratelimit-remaining")
        if response.status_code == 429 or remaining == "0":
            reset_raw = response.headers.get("x-ratelimit-reset")
            if reset_raw is not None:
                try:
                    wait = float(reset_raw) - self._time()
                    return max(0.0, min(wait, self._max_rate_limit_wait))
                except ValueError:
                    pass
            return min(self._backoff_base, self._max_rate_limit_wait)
        return None

    async def _request(
        self,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        use_etag: bool = True,
    ) -> httpx.Response:
        url = self._build_url(path_or_url)
        cache_key = _canonical_cache_key(url, params)
        headers = dict(self._headers)
        if use_etag and cache_key in self.etags:
            headers["If-None-Match"] = self.etags[cache_key]

        for attempt in range(self._max_retries + 1):
            if self._max_requests is not None and self.requests_made >= self._max_requests:
                raise GitHubRequestBudgetExceeded(
                    f"GitHub request budget ({self._max_requests}) reached before requesting {url}."
                )
            try:
                self.requests_made += 1
                response = await self._client.get(url, params=params, headers=headers)
            except httpx.TransportError as exc:
                if attempt < self._max_retries:
                    await self._sleep(self._backoff_base * (2**attempt))
                    continue
                raise GitHubAPIError(f"Network error requesting {url}: {exc}") from exc

            if response.status_code == 304:
                self.not_modified_hits += 1
                return response

            if response.status_code in {403, 429}:
                delay = self._rate_limit_delay(response)
                if delay is not None:
                    if attempt < self._max_retries:
                        await self._sleep(delay)
                        continue
                    raise GitHubAPIError(
                        f"GitHub API rate limit exceeded for {url}",
                        status_code=response.status_code,
                    )

            if 500 <= response.status_code < 600:
                if attempt < self._max_retries:
                    await self._sleep(self._backoff_base * (2**attempt))
                    continue
                raise GitHubAPIError(
                    f"GitHub API returned HTTP {response.status_code} for {url} after retries",
                    status_code=response.status_code,
                )

            if response.status_code >= 400:
                raise GitHubAPIError(
                    f"GitHub API returned HTTP {response.status_code} for {url}",
                    status_code=response.status_code,
                )

            etag = response.headers.get("etag")
            if use_etag and etag:
                self.etags[cache_key] = etag
            return response

        raise GitHubAPIError(f"Exhausted retries requesting {url}")

    async def _paginate(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        max_items: int,
        use_etag: bool = True,
    ) -> ListFetchResult:
        items: list[dict[str, Any]] = []
        truncated = False
        next_url: str | None = path
        next_params: dict[str, Any] | None = dict(params) if params else None
        is_first_page = True

        while next_url is not None:
            response = await self._request(
                next_url,
                params=next_params,
                use_etag=use_etag and is_first_page,
            )
            next_params = None
            if response.status_code == 304 and is_first_page:
                return ListFetchResult(items=[], truncated=False, not_modified=True)
            is_first_page = False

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
        # Tags are always needed in memory to map version strings reliably.
        result = await self._paginate(
            f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/tags",
            params={"per_page": 100},
            max_items=max_tags,
            use_etag=False,
        )
        tags = [str(item["name"]) for item in result.items if item.get("name")]
        return tags, result.truncated

    async def list_releases(
        self,
        owner: str,
        repo: str,
        *,
        max_releases: int = 200,
        use_etag: bool = True,
    ) -> ListFetchResult:
        return await self._paginate(
            f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/releases",
            params={"per_page": 100},
            max_items=max_releases,
            use_etag=use_etag,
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
        if response.status_code == 304:
            return CompareFetchResult(data=None, not_modified=True)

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
        is_first_page = True

        while next_url is not None:
            response = await self._request(
                next_url,
                params=next_params,
                use_etag=is_first_page,
            )
            next_params = None
            if response.status_code == 304 and is_first_page:
                return ListFetchResult(items=[], truncated=False, not_modified=True)
            is_first_page = False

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
        window_days: int | None = 90,
        max_issues: int = 200,
        max_pages: int = 10,
    ) -> ListFetchResult:
        """Fetch earliest issues created after `since` within `window_days`, bounded by `max_pages`.

        Note: GitHub's `/repos/{owner}/{repo}/issues` `since` parameter filters by `updated_at`,
        not `created_at` (so active repos with many bulk-updated historical issues can exhaust page
        caps before reaching the release date). When `since` is set, this method queries
        `/search/issues` with `is:issue created:<since>..<until>` sorted by `created` ascending.
        """
        matched: list[dict[str, Any]] = []
        truncated = False
        until = (
            since + timedelta(days=window_days)
            if since is not None and window_days is not None
            else None
        )

        if since is not None:
            since_iso = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            if until is not None:
                until_iso = until.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                created_qual = f"created:{since_iso}..{until_iso}"
            else:
                created_qual = f"created:>={since_iso}"
            next_url: str | None = "/search/issues"
            next_params: dict[str, Any] | None = {
                "q": f"repo:{owner}/{repo} is:issue {created_qual}",
                "sort": "created",
                "order": "asc",
                "per_page": 100,
            }
            is_first_page = True
            pages_fetched = 0

            while next_url is not None:
                if pages_fetched >= max_pages:
                    truncated = True
                    break

                response = await self._request(
                    next_url,
                    params=next_params,
                    use_etag=is_first_page,
                )
                pages_fetched += 1
                next_params = None
                if response.status_code == 304 and is_first_page:
                    return ListFetchResult(items=[], truncated=False, not_modified=True)
                is_first_page = False

                payload = response.json()
                if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
                    raise GitHubAPIError(
                        f"Expected search response from GitHub endpoint {next_url}"
                    )
                if payload.get("incomplete_results"):
                    truncated = True

                for item in payload["items"]:
                    if "pull_request" in item:
                        continue
                    created_at = parse_github_datetime(item.get("created_at"))
                    if created_at is not None and created_at < since:
                        continue
                    if until is not None and created_at is not None and created_at > until:
                        return ListFetchResult(items=matched, truncated=truncated)
                    if len(matched) >= max_issues:
                        return ListFetchResult(items=matched, truncated=True)
                    matched.append(item)

                next_url = parse_next_link(response.headers.get("link"))

            return ListFetchResult(items=matched, truncated=truncated)

        next_url = f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/issues"
        next_params = {
            "state": "all",
            "sort": "created",
            "direction": "asc",
            "per_page": 100,
        }
        is_first_page = True
        pages_fetched = 0

        while next_url is not None:
            if pages_fetched >= max_pages:
                truncated = True
                break

            response = await self._request(
                next_url,
                params=next_params,
                use_etag=is_first_page,
            )
            pages_fetched += 1
            next_params = None
            if response.status_code == 304 and is_first_page:
                return ListFetchResult(items=[], truncated=False, not_modified=True)
            is_first_page = False

            page = response.json()
            if not isinstance(page, list):
                raise GitHubAPIError(f"Expected list response from GitHub endpoint {next_url}")

            for item in page:
                if "pull_request" in item:
                    continue
                if len(matched) >= max_issues:
                    return ListFetchResult(items=matched, truncated=True)
                matched.append(item)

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
            response = await self._request(endpoint, params={"ref": ref}, use_etag=False)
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
            response = await self._request(endpoint, params={"ref": ref}, use_etag=False)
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

    async def get_default_branch(self, owner: str, repo: str) -> str:
        endpoint = f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
        response = await self._request(endpoint, use_etag=False)
        data = response.json()
        if not isinstance(data, dict) or not data.get("default_branch"):
            raise GitHubAPIError(f"Could not determine default branch for {owner}/{repo}")
        return str(data["default_branch"])

    async def get_repo_tree(
        self,
        owner: str,
        repo: str,
        *,
        ref: str,
        max_entries: int = 2000,
    ) -> tuple[list[dict[str, Any]], bool]:
        endpoint = (
            f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/git/trees/{quote(ref, safe='')}"
        )
        response = await self._request(endpoint, params={"recursive": "1"}, use_etag=False)
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("tree"), list):
            return [], False
        tree_entries = [entry for entry in data["tree"] if isinstance(entry, dict)]
        truncated = bool(data.get("truncated")) or len(tree_entries) > max_entries
        return tree_entries[:max_entries], truncated
