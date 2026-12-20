import pytest

from app.ingestion.exceptions import RepoResolutionError
from app.ingestion.models import PackageVersion
from app.ingestion.repo_resolver import parse_github_repo_url, resolve_github_repo


def _make_version(
    *,
    project_urls: dict[str, str] | None = None,
    home_page: str | None = None,
) -> PackageVersion:
    return PackageVersion(
        package="demo",
        version="1.0.0",
        project_urls=project_urls or {},
        home_page=home_page,
        pypi_url="https://pypi.org/project/demo/1.0.0/",
    )


def test_resolve_manual_override_owner_repo() -> None:
    ref = resolve_github_repo(_make_version(), repo_override="encode/httpx")
    assert ref.full_name == "encode/httpx"
    assert ref.source == "override"
    assert ref.url == "https://github.com/encode/httpx"


def test_resolve_manual_override_github_url() -> None:
    ref = resolve_github_repo(
        _make_version(),
        repo_override="https://github.com/pydantic/pydantic.git",
    )
    assert ref.full_name == "pydantic/pydantic"
    assert ref.source == "override"


def test_resolve_invalid_override_raises() -> None:
    with pytest.raises(RepoResolutionError):
        resolve_github_repo(_make_version(), repo_override="https://gitlab.com/org/repo")
    with pytest.raises(RepoResolutionError):
        resolve_github_repo(_make_version(), repo_override="not-a-repo")


def test_resolve_prefers_source_over_other_project_urls() -> None:
    pkg = _make_version(
        project_urls={
            "Funding": "https://github.com/sponsors/someone",
            "Changelog": "https://github.com/other/mirror/releases",
            "Source": "https://github.com/encode/httpx/tree/main",
        }
    )
    ref = resolve_github_repo(pkg)
    assert ref.full_name == "encode/httpx"
    assert ref.source == "project_urls"


def test_resolve_falls_back_to_home_page() -> None:
    pkg = _make_version(
        project_urls={"Documentation": "https://docs.example.com"},
        home_page="https://www.github.com/psf/requests.git",
    )
    ref = resolve_github_repo(pkg)
    assert ref.full_name == "psf/requests"
    assert ref.source == "home_page"


def test_resolve_raises_when_no_github_url_present() -> None:
    pkg = _make_version(
        project_urls={"Source": "https://gitlab.com/org/demo"},
        home_page="https://demo.readthedocs.io",
    )
    with pytest.raises(RepoResolutionError, match="--repo"):
        resolve_github_repo(pkg)


def test_parse_github_repo_url_rejects_reserved_and_non_github() -> None:
    assert parse_github_repo_url("https://github.com/sponsors/octocat") is None
    assert parse_github_repo_url("https://raw.githubusercontent.com/a/b/main/README.md") is None
    assert parse_github_repo_url("https://github.com/only-owner") is None
