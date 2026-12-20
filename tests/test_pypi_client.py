from datetime import UTC, datetime

import httpx
import pytest
import respx

from app.ingestion.exceptions import (
    InvalidInputError,
    PackageNotFoundError,
    VersionNotFoundError,
)
from app.ingestion.pypi_client import PyPIClient


@respx.mock
async def test_fetch_version_pair_parses_distinct_metadata() -> None:
    respx.get("https://pypi.org/pypi/httpx/json").mock(
        return_value=httpx.Response(
            200,
            json={"info": {"name": "httpx"}, "releases": {"0.27.0": [], "0.28.0": []}},
        )
    )
    respx.get("https://pypi.org/pypi/httpx/0.27.0/json").mock(
        return_value=httpx.Response(
            200,
            json={
                "info": {
                    "requires_python": ">=3.8",
                    "requires_dist": ["anyio", "certifi"],
                    "project_urls": {"Source": "https://github.com/encode/httpx"},
                    "home_page": None,
                    "yanked": False,
                },
                "urls": [
                    {"upload_time_iso_8601": "2024-02-21T10:30:00Z", "yanked": False},
                    {"upload_time_iso_8601": "2024-02-21T10:31:00Z", "yanked": False},
                ],
            },
        )
    )
    respx.get("https://pypi.org/pypi/httpx/0.28.0/json").mock(
        return_value=httpx.Response(
            200,
            json={
                "info": {
                    "requires_python": ">=3.9",
                    "requires_dist": ["anyio", "certifi", "httpcore>=1.0.0"],
                    "project_urls": {"Source": "https://github.com/encode/httpx"},
                    "home_page": "",
                    "yanked": False,
                },
                "urls": [
                    {"upload_time_iso_8601": "2024-11-28T15:00:00Z", "yanked": False},
                ],
            },
        )
    )

    async with PyPIClient() as client:
        from_ver, to_ver = await client.fetch_version_pair("httpx", "0.27.0", "0.28.0")

    assert from_ver.requires_python == ">=3.8"
    assert from_ver.requires_dist == ["anyio", "certifi"]
    assert from_ver.upload_time == datetime(2024, 2, 21, 10, 30, tzinfo=UTC)
    assert from_ver.pypi_url == "https://pypi.org/project/httpx/0.27.0/"

    assert to_ver.requires_python == ">=3.9"
    assert to_ver.requires_dist == ["anyio", "certifi", "httpcore>=1.0.0"]
    assert to_ver.project_urls == {"Source": "https://github.com/encode/httpx"}
    assert to_ver.home_page is None


@respx.mock
async def test_fetch_version_pair_raises_on_missing_package() -> None:
    respx.get("https://pypi.org/pypi/no-such-pkg/json").mock(return_value=httpx.Response(404))

    async with PyPIClient() as client:
        with pytest.raises(PackageNotFoundError):
            await client.fetch_version_pair("no-such-pkg", "1.0.0", "2.0.0")


@respx.mock
async def test_fetch_version_pair_raises_on_missing_version() -> None:
    respx.get("https://pypi.org/pypi/httpx/json").mock(
        return_value=httpx.Response(
            200,
            json={"info": {"name": "httpx"}, "releases": {"0.27.0": []}},
        )
    )

    async with PyPIClient() as client:
        with pytest.raises(VersionNotFoundError, match=r"0\.28\.0"):
            await client.fetch_version_pair("httpx", "0.27.0", "0.28.0")


@respx.mock
async def test_fetch_version_marks_yanked_when_all_files_yanked() -> None:
    respx.get("https://pypi.org/pypi/demo/1.0.1/json").mock(
        return_value=httpx.Response(
            200,
            json={
                "info": {
                    "requires_python": ">=3.10",
                    "requires_dist": None,
                    "project_urls": None,
                    "yanked": False,
                },
                "urls": [
                    {
                        "upload_time_iso_8601": "2025-01-01T00:00:00Z",
                        "yanked": True,
                        "yanked_reason": "Broken wheel",
                    }
                ],
            },
        )
    )

    async with PyPIClient() as client:
        meta = await client.fetch_version("demo", "1.0.1")

    assert meta.yanked is True
    assert meta.yanked_reason == "Broken wheel"
    assert meta.requires_dist == []
    assert meta.project_urls == {}


async def test_invalid_package_name_rejected() -> None:
    async with PyPIClient() as client:
        with pytest.raises(InvalidInputError):
            await client.fetch_package_metadata("../etc/passwd")
