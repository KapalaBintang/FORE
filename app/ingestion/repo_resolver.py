import re
from datetime import datetime
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from app.ingestion.exceptions import RepoResolutionError
from app.ingestion.models import PackageVersion, RepoRef

if TYPE_CHECKING:
    from app.memory.store import MemoryStore

_GITHUB_HOSTS = {"github.com", "www.github.com"}
_RESERVED_OWNERS = {
    "about",
    "apps",
    "collections",
    "enterprise",
    "explore",
    "features",
    "issues",
    "login",
    "marketplace",
    "notifications",
    "orgs",
    "pricing",
    "pulls",
    "search",
    "security",
    "settings",
    "sponsors",
    "topics",
    "trending",
}
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_PRIORITY_URL_KEYS = (
    "source",
    "source code",
    "repository",
    "code",
    "github",
    "homepage",
    "home",
    "tracker",
    "issue tracker",
    "bug tracker",
    "changelog",
    "changes",
    "documentation",
    "docs",
)


def parse_github_repo_url(raw: str) -> tuple[str, str] | None:
    candidate = raw.strip()
    if not candidate:
        return None
    parsed = urlparse(candidate)
    if parsed.scheme not in {"http", "https"}:
        return None
    if (parsed.hostname or "").lower() not in _GITHUB_HOSTS:
        return None

    parts = [segment for segment in parsed.path.split("/") if segment]
    if len(parts) < 2:
        return None

    owner = parts[0]
    repo = parts[1].removesuffix(".git")
    if owner.lower() in _RESERVED_OWNERS:
        return None
    if not _SEGMENT_RE.match(owner) or not _SEGMENT_RE.match(repo):
        return None
    return owner, repo


def _parse_override(repo_override: str) -> tuple[str, str]:
    cleaned = repo_override.strip()
    if cleaned.startswith(("http://", "https://")):
        parsed = parse_github_repo_url(cleaned)
        if parsed is not None:
            return parsed
        raise RepoResolutionError(
            f"Invalid --repo override {repo_override!r}. Expected 'owner/name' or a GitHub URL."
        )

    parts = [segment for segment in cleaned.strip("/").split("/") if segment]
    if len(parts) != 2:
        raise RepoResolutionError(
            f"Invalid --repo override {repo_override!r}. Expected 'owner/name' or a GitHub URL."
        )
    owner, repo = parts[0], parts[1].removesuffix(".git")
    if owner.lower() in _RESERVED_OWNERS or not (
        _SEGMENT_RE.match(owner) and _SEGMENT_RE.match(repo)
    ):
        raise RepoResolutionError(
            f"Invalid --repo override {repo_override!r}. Expected 'owner/name' or a GitHub URL."
        )
    return owner, repo


def _ordered_project_urls(project_urls: dict[str, str]) -> list[str]:
    lowered: dict[str, list[str]] = {}
    for key, url in project_urls.items():
        lowered.setdefault(key.strip().lower(), []).append(url)

    ordered: list[str] = []
    seen_keys: set[str] = set()
    for priority_key in _PRIORITY_URL_KEYS:
        if priority_key in lowered:
            ordered.extend(lowered[priority_key])
            seen_keys.add(priority_key)
    for key, urls in lowered.items():
        if key not in seen_keys:
            ordered.extend(urls)
    return ordered


def resolve_github_repo(
    package_version: PackageVersion,
    *,
    repo_override: str | None = None,
) -> RepoRef:
    if repo_override is not None:
        owner, name = _parse_override(repo_override)
        return RepoRef(
            owner=owner,
            name=name,
            source="override",
            url=f"https://github.com/{owner}/{name}",
        )

    for url in _ordered_project_urls(package_version.project_urls):
        parsed = parse_github_repo_url(url)
        if parsed is not None:
            owner, name = parsed
            return RepoRef(
                owner=owner,
                name=name,
                source="project_urls",
                url=f"https://github.com/{owner}/{name}",
            )

    if package_version.home_page:
        parsed = parse_github_repo_url(package_version.home_page)
        if parsed is not None:
            owner, name = parsed
            return RepoRef(
                owner=owner,
                name=name,
                source="home_page",
                url=f"https://github.com/{owner}/{name}",
            )

    raise RepoResolutionError(
        f"Could not resolve a GitHub repository for {package_version.package!r}. "
        "Pass --repo owner/name to specify it manually."
    )


def resolve_github_repo_cached(
    package_version: PackageVersion,
    *,
    cache: "MemoryStore | None" = None,
    repo_override: str | None = None,
    ttl_days: int = 30,
    now: datetime | None = None,
) -> RepoRef:
    """Resolve a GitHub repo using the package-to-repo cache with expiry re-verification."""
    if repo_override is not None:
        return resolve_github_repo(package_version, repo_override=repo_override)

    if cache is not None:
        cached = cache.get_repo_cache(package_version.package, now=now)
        if cached is not None:
            return RepoRef(
                owner=cached.repo_owner,
                name=cached.repo_name,
                source="cache",
                url=cached.repo_url,
            )

    verified = resolve_github_repo(package_version)
    if cache is not None and verified.source in ("project_urls", "home_page"):
        from app.memory.policy import make_repo_cache_entry

        entry = make_repo_cache_entry(
            package=package_version.package,
            repo_owner=verified.owner,
            repo_name=verified.name,
            source=verified.source,
            ttl_days=ttl_days,
            now=now,
        )
        cache.put_repo_cache(entry)

    return verified
