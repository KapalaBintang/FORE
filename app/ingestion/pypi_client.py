import asyncio
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx

from app import __version__
from app.guardrails.policy import DEFAULT_POLICY, PolicyViolationError
from app.ingestion.exceptions import (
    IngestionError,
    InvalidInputError,
    PackageNotFoundError,
    VersionNotFoundError,
)
from app.ingestion.models import PackageVersion

PYPI_BASE_URL = "https://pypi.org"
_PACKAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+!-]*$")


def _validate_package_name(package: str) -> str:
    try:
        return DEFAULT_POLICY.validate_package_name(package)
    except PolicyViolationError as exc:
        raise InvalidInputError(exc.detail) from exc


def _validate_version(version: str) -> str:
    cleaned = version.strip()
    if not cleaned or not _VERSION_RE.match(cleaned):
        raise InvalidInputError(f"Invalid package version: {version!r}")
    return cleaned


def _parse_datetime(raw: str | None) -> datetime | None:
    if not raw:
        return None
    normalized = raw.replace("Z", "+00:00")
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _earliest_upload_time(urls: list[dict[str, Any]]) -> datetime | None:
    timestamps: list[datetime] = []
    for artifact in urls:
        raw = artifact.get("upload_time_iso_8601") or artifact.get("upload_time")
        parsed = _parse_datetime(raw)
        if parsed is not None:
            timestamps.append(parsed)
    return min(timestamps) if timestamps else None


class PyPIClient:
    def __init__(
        self,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = 20.0,
    ) -> None:
        self._owns_client = http_client is None
        self.requests_made: int = 0
        self._client = http_client or httpx.AsyncClient(
            base_url=PYPI_BASE_URL,
            timeout=timeout,
            headers={
                "Accept": "application/json",
                "User-Agent": f"repo-analyst/{__version__}",
            },
        )

    async def __aenter__(self) -> "PyPIClient":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def fetch_package_metadata(self, package: str) -> dict[str, Any]:
        pkg = _validate_package_name(package)
        url = f"{PYPI_BASE_URL}/pypi/{quote(pkg, safe='')}/json"
        try:
            DEFAULT_POLICY.check_http_request("GET", url, allowed_hosts=frozenset({"pypi.org"}))
        except PolicyViolationError as exc:
            raise IngestionError(exc.detail) from exc
        self.requests_made += 1
        response = await self._client.get(url)
        if response.status_code == 404:
            raise PackageNotFoundError(f"Package {pkg!r} was not found on PyPI.")
        if response.status_code >= 400:
            raise IngestionError(
                f"PyPI returned HTTP {response.status_code} while fetching {pkg!r}."
            )
        return response.json()

    async def fetch_version(self, package: str, version: str) -> PackageVersion:
        pkg = _validate_package_name(package)
        ver = _validate_version(version)
        url = f"{PYPI_BASE_URL}/pypi/{quote(pkg, safe='')}/{quote(ver, safe='')}/json"
        try:
            DEFAULT_POLICY.check_http_request("GET", url, allowed_hosts=frozenset({"pypi.org"}))
        except PolicyViolationError as exc:
            raise IngestionError(exc.detail) from exc
        self.requests_made += 1
        response = await self._client.get(url)
        if response.status_code == 404:
            raise VersionNotFoundError(
                f"Version {ver!r} was not found for package {pkg!r} on PyPI."
            )
        if response.status_code >= 400:
            raise IngestionError(
                f"PyPI returned HTTP {response.status_code} while fetching {pkg!r} {ver!r}."
            )

        payload = response.json()
        info: dict[str, Any] = payload.get("info") or {}
        urls: list[dict[str, Any]] = payload.get("urls") or []

        yanked = bool(info.get("yanked", False))
        yanked_reason: str | None = info.get("yanked_reason") or None
        if not yanked and urls and all(bool(item.get("yanked", False)) for item in urls):
            yanked = True
            yanked_reason = next(
                (item.get("yanked_reason") for item in urls if item.get("yanked_reason")),
                None,
            )

        project_urls_raw = info.get("project_urls") or {}
        project_urls = {
            str(k): str(v) for k, v in project_urls_raw.items() if isinstance(v, str) and v.strip()
        }
        requires_dist_raw = info.get("requires_dist") or []
        requires_dist = [str(item) for item in requires_dist_raw if item]

        return PackageVersion(
            package=pkg,
            version=ver,
            requires_python=info.get("requires_python") or None,
            requires_dist=requires_dist,
            upload_time=_earliest_upload_time(urls),
            yanked=yanked,
            yanked_reason=yanked_reason,
            project_urls=project_urls,
            home_page=info.get("home_page") or None,
            pypi_url=f"{PYPI_BASE_URL}/project/{quote(pkg, safe='')}/{quote(ver, safe='')}/",
        )

    async def fetch_version_pair(
        self,
        package: str,
        from_version: str,
        to_version: str,
    ) -> tuple[PackageVersion, PackageVersion]:
        pkg = _validate_package_name(package)
        from_ver = _validate_version(from_version)
        to_ver = _validate_version(to_version)

        metadata = await self.fetch_package_metadata(pkg)
        releases: dict[str, Any] = metadata.get("releases") or {}
        missing = [ver for ver in (from_ver, to_ver) if ver not in releases]
        if missing:
            joined = ", ".join(missing)
            raise VersionNotFoundError(
                f"Version(s) not found on PyPI for package {pkg!r}: {joined}."
            )

        from_meta, to_meta = await asyncio.gather(
            self.fetch_version(pkg, from_ver),
            self.fetch_version(pkg, to_ver),
        )
        return from_meta, to_meta
