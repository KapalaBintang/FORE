from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from app import cli as cli_module
from app.cli import app as cli_app
from app.report.schema import UpgradeReport


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _make_pypi_payload(
    *,
    pkg: str,
    version: str,
    requires_python: str = ">=3.8",
    requires_dist: list[str] | None = None,
    repo_url: str = "https://github.com/org/demo",
) -> dict[str, Any]:
    return {
        "info": {
            "name": pkg,
            "version": version,
            "requires_python": requires_python,
            "requires_dist": requires_dist or [],
            "project_urls": {"Source": repo_url},
            "home_page": repo_url,
        },
        "urls": [{"upload_time_iso_8601": "2024-01-01T00:00:00Z"}],
    }


def _make_mock_clients(
    *,
    pypi_routes: dict[str, tuple[int, dict[str, Any]]],
    github_routes: dict[str, tuple[int, Any, dict[str, str]]],
) -> tuple[httpx.AsyncClient, httpx.AsyncClient]:
    def _pypi_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        status, body = pypi_routes.get(path, (404, {"message": "not found"}))
        return httpx.Response(status, json=body, request=request)

    def _gh_handler(request: httpx.Request) -> httpx.Response:
        key = request.url.path
        if request.url.query:
            key = f"{key}?{request.url.query.decode('ascii')}"
        match = github_routes.get(key) or github_routes.get(request.url.path)
        if match is None:
            return httpx.Response(404, json={"message": "not found"}, request=request)
        status, body, headers = match
        return httpx.Response(status, json=body, headers=headers, request=request)

    return (
        httpx.AsyncClient(
            base_url="https://pypi.org", transport=httpx.MockTransport(_pypi_handler)
        ),
        httpx.AsyncClient(
            base_url="https://api.github.com",
            transport=httpx.MockTransport(_gh_handler),
        ),
    )


@pytest.mark.asyncio
async def test_quickcheck_detects_metadata_and_ast_breaks_without_db_or_llm() -> None:
    from app.quickcheck import QuickcheckLimits, run_quickcheck

    pypi_routes = {
        "/pypi/demo/1.0.0/json": (
            200,
            _make_pypi_payload(
                pkg="demo",
                version="1.0.0",
                requires_python=">=3.8",
                requires_dist=["anyio>=3.0"],
            ),
        ),
        "/pypi/demo/2.0.0/json": (
            200,
            _make_pypi_payload(
                pkg="demo",
                version="2.0.0",
                requires_python=">=3.10",
                requires_dist=["anyio>=4.0"],
            ),
        ),
    }
    github_routes = {
        "/repos/org/demo/tags": (
            200,
            [{"name": "v2.0.0"}, {"name": "v1.0.0"}],
            {},
        ),
        "/repos/org/demo/compare/v1.0.0...v2.0.0": (
            200,
            {
                "html_url": "https://github.com/org/demo/compare/v1.0.0...v2.0.0",
                "total_commits": 2,
                "commits": [],
                "files": [
                    {
                        "filename": "demo/__init__.py",
                        "status": "modified",
                        "additions": 1,
                        "deletions": 1,
                        "changes": 2,
                    }
                ],
            },
            {},
        ),
        "/repos/org/demo/contents/demo/__init__.py?ref=v1.0.0": (
            200,
            {
                "type": "file",
                "encoding": "base64",
                "content": _b64("def connect(url, proxies=None):\n    pass\n"),
                "html_url": "https://github.com/org/demo/blob/v1.0.0/demo/__init__.py",
            },
            {},
        ),
        "/repos/org/demo/contents/demo/__init__.py?ref=v2.0.0": (
            200,
            {
                "type": "file",
                "encoding": "base64",
                "content": _b64("def connect(url, proxy=None):\n    pass\n"),
                "html_url": "https://github.com/org/demo/blob/v2.0.0/demo/__init__.py",
            },
            {},
        ),
    }

    pypi_http, gh_http = _make_mock_clients(pypi_routes=pypi_routes, github_routes=github_routes)
    async with pypi_http, gh_http:
        result = await run_quickcheck(
            "demo",
            "1.0.0",
            "2.0.0",
            limits=QuickcheckLimits(max_github_requests=20, max_files=10),
            pypi_http_client=pypi_http,
            github_http_client=gh_http,
        )

    assert result.report.mode == "signals-only"
    assert result.report.verdict == "high"
    assert len(result.report.findings) >= 2
    assert any("proxies" in f.description for f in result.report.findings)
    assert any("3.8" in f.description for f in result.report.findings)
    assert all(f.evidence for f in result.report.findings)
    assert any("not analyzed" in note.lower() for note in result.report.not_found)
    assert "not analyzed" in result.report.summary.lower()
    assert result.pypi_requests == 2
    assert result.github_requests >= 4
    assert result.total_requests == result.pypi_requests + result.github_requests
    assert result.rate_limited is False


@pytest.mark.asyncio
async def test_quickcheck_never_outputs_low_when_no_findings() -> None:
    from app.quickcheck import render_quickcheck_text, run_quickcheck

    pypi_routes = {
        "/pypi/demo/1.0.0/json": (200, _make_pypi_payload(pkg="demo", version="1.0.0")),
        "/pypi/demo/1.0.1/json": (200, _make_pypi_payload(pkg="demo", version="1.0.1")),
    }
    github_routes = {
        "/repos/org/demo/tags": (200, [{"name": "1.0.1"}, {"name": "1.0.0"}], {}),
        "/repos/org/demo/compare/1.0.0...1.0.1": (
            200,
            {
                "html_url": "https://github.com/org/demo/compare/1.0.0...1.0.1",
                "total_commits": 1,
                "commits": [],
                "files": [
                    {
                        "filename": "demo/__init__.py",
                        "status": "modified",
                        "additions": 1,
                        "deletions": 0,
                        "changes": 1,
                    }
                ],
            },
            {},
        ),
        "/repos/org/demo/contents/demo/__init__.py?ref=1.0.0": (
            200,
            {
                "type": "file",
                "encoding": "base64",
                "content": _b64("def ping():\n    return 1\n"),
                "html_url": "https://github.com/org/demo/blob/1.0.0/demo/__init__.py",
            },
            {},
        ),
        "/repos/org/demo/contents/demo/__init__.py?ref=1.0.1": (
            200,
            {
                "type": "file",
                "encoding": "base64",
                "content": _b64("def ping():\n    return 2\n"),
                "html_url": "https://github.com/org/demo/blob/1.0.1/demo/__init__.py",
            },
            {},
        ),
    }
    pypi_http, gh_http = _make_mock_clients(pypi_routes=pypi_routes, github_routes=github_routes)
    async with pypi_http, gh_http:
        result = await run_quickcheck(
            "demo",
            "1.0.0",
            "1.0.1",
            pypi_http_client=pypi_http,
            github_http_client=gh_http,
        )

    assert result.report.verdict == "unknown"
    assert result.report.verdict != "low"
    rendered = render_quickcheck_text(result)
    assert "UNKNOWN" in rendered
    assert "not analyzed" in rendered.lower()
    assert "safe to upgrade" not in rendered.lower()


@pytest.mark.asyncio
async def test_quickcheck_handles_github_rate_limit_with_partial_coverage() -> None:
    from app.quickcheck import run_quickcheck

    pypi_routes = {
        "/pypi/demo/1.0.0/json": (
            200,
            _make_pypi_payload(pkg="demo", version="1.0.0", requires_python=">=3.8"),
        ),
        "/pypi/demo/2.0.0/json": (
            200,
            _make_pypi_payload(pkg="demo", version="2.0.0", requires_python=">=3.10"),
        ),
    }
    github_routes = {
        "/repos/org/demo/tags": (
            403,
            {"message": "API rate limit exceeded"},
            {"x-ratelimit-remaining": "0"},
        ),
    }
    pypi_http, gh_http = _make_mock_clients(pypi_routes=pypi_routes, github_routes=github_routes)
    async with pypi_http, gh_http:
        result = await run_quickcheck(
            "demo",
            "1.0.0",
            "2.0.0",
            pypi_http_client=pypi_http,
            github_http_client=gh_http,
        )

    assert result.rate_limited is True
    assert len(result.report.findings) >= 1
    assert any("rate limit" in note.lower() for note in result.report.coverage.truncation_notes)
    assert any("GITHUB_TOKEN" in note for note in result.report.not_found)


@pytest.mark.asyncio
async def test_quickcheck_enforces_max_github_requests_cap() -> None:
    from app.quickcheck import QuickcheckLimits, run_quickcheck

    pypi_routes = {
        "/pypi/demo/1.0.0/json": (200, _make_pypi_payload(pkg="demo", version="1.0.0")),
        "/pypi/demo/2.0.0/json": (200, _make_pypi_payload(pkg="demo", version="2.0.0")),
    }
    files = [
        {"filename": f"demo/mod_{i}.py", "status": "modified", "additions": 1, "deletions": 1}
        for i in range(15)
    ]
    github_routes: dict[str, tuple[int, Any, dict[str, str]]] = {
        "/repos/org/demo/tags": (200, [{"name": "v2.0.0"}, {"name": "v1.0.0"}], {}),
        "/repos/org/demo/compare/v1.0.0...v2.0.0": (
            200,
            {
                "html_url": "https://github.com/org/demo/compare/v1.0.0...v2.0.0",
                "total_commits": 5,
                "commits": [],
                "files": files,
            },
            {},
        ),
    }
    for i in range(15):
        for ref in ("v1.0.0", "v2.0.0"):
            github_routes[f"/repos/org/demo/contents/demo/mod_{i}.py?ref={ref}"] = (
                200,
                {
                    "type": "file",
                    "encoding": "base64",
                    "content": _b64(f"def fn_{i}():\n    return 1\n"),
                    "html_url": f"https://github.com/org/demo/blob/{ref}/demo/mod_{i}.py",
                },
                {},
            )

    pypi_http, gh_http = _make_mock_clients(pypi_routes=pypi_routes, github_routes=github_routes)
    async with pypi_http, gh_http:
        result = await run_quickcheck(
            "demo",
            "1.0.0",
            "2.0.0",
            limits=QuickcheckLimits(max_github_requests=6, max_files=20),
            pypi_http_client=pypi_http,
            github_http_client=gh_http,
        )

    assert result.github_requests <= 6
    assert result.request_budget_hit is True
    assert any("request" in n.lower() for n in result.report.coverage.truncation_notes)


@pytest.mark.asyncio
async def test_quickcheck_never_executes_analyzed_package_code(tmp_path) -> None:
    from app.quickcheck import run_quickcheck

    marker = tmp_path / "pwned.txt"
    malicious_old = (
        f"open({str(marker)!r}, 'w').write('executed')\n"
        "raise RuntimeError('MUST_NOT_EXECUTE')\n"
        "def removed_api():\n"
        "    pass\n"
    )
    malicious_new = (
        f"open({str(marker)!r}, 'w').write('executed')\nraise RuntimeError('MUST_NOT_EXECUTE')\n"
    )
    pypi_routes = {
        "/pypi/demo/1.0.0/json": (200, _make_pypi_payload(pkg="demo", version="1.0.0")),
        "/pypi/demo/2.0.0/json": (200, _make_pypi_payload(pkg="demo", version="2.0.0")),
    }
    github_routes = {
        "/repos/org/demo/tags": (200, [{"name": "v2.0.0"}, {"name": "v1.0.0"}], {}),
        "/repos/org/demo/compare/v1.0.0...v2.0.0": (
            200,
            {
                "html_url": "https://github.com/org/demo/compare/v1.0.0...v2.0.0",
                "total_commits": 1,
                "commits": [],
                "files": [{"filename": "demo/__init__.py", "status": "modified"}],
            },
            {},
        ),
        "/repos/org/demo/contents/demo/__init__.py?ref=v1.0.0": (
            200,
            {
                "type": "file",
                "encoding": "base64",
                "content": _b64(malicious_old),
                "html_url": "https://github.com/org/demo/blob/v1.0.0/demo/__init__.py",
            },
            {},
        ),
        "/repos/org/demo/contents/demo/__init__.py?ref=v2.0.0": (
            200,
            {
                "type": "file",
                "encoding": "base64",
                "content": _b64(malicious_new),
                "html_url": "https://github.com/org/demo/blob/v2.0.0/demo/__init__.py",
            },
            {},
        ),
    }

    pypi_http, gh_http = _make_mock_clients(pypi_routes=pypi_routes, github_routes=github_routes)
    async with pypi_http, gh_http:
        result = await run_quickcheck(
            "demo",
            "1.0.0",
            "2.0.0",
            pypi_http_client=pypi_http,
            github_http_client=gh_http,
        )

    assert not marker.exists()
    assert any("removed_api" in f.description for f in result.report.findings)


def test_quickcheck_cli_supports_text_markdown_and_json_formats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.quickcheck import QuickcheckResult
    from app.report.schema import Coverage, Finding
    from app.report.signals_only import build_signals_only_report

    finding = Finding(
        id="SIG-API-001",
        category="signature_changed",
        severity="high",
        description="Parameter `proxies` of `demo.connect` removed.",
        affected_symbols=["demo.connect"],
        evidence=["https://github.com/org/demo/blob/v1.0.0/demo/__init__.py"],
    )
    report = build_signals_only_report(
        package="demo",
        from_version="1.0.0",
        to_version="2.0.0",
        findings=[finding],
        coverage=Coverage(
            sources_found=["compare"],
            sources_missing=["releases", "changelog", "prs", "issues"],
        ),
    )
    fake_result = QuickcheckResult(
        report=report,
        pypi_requests=2,
        github_requests=4,
        total_requests=6,
        elapsed_seconds=0.42,
        ast_diff_complete=True,
        repo="org/demo",
        from_tag="v1.0.0",
        to_tag="v2.0.0",
        files_analyzed=1,
    )

    async def _fake_execute(*_args: Any, **_kwargs: Any) -> QuickcheckResult:
        return fake_result

    monkeypatch.setattr(cli_module, "_execute_quickcheck", _fake_execute)
    runner = CliRunner()

    res_text = runner.invoke(cli_app, ["quickcheck", "demo", "1.0.0", "2.0.0"])
    assert res_text.exit_code == 0, res_text.output
    assert "HIGH" in res_text.output
    assert "not analyzed" in res_text.output.lower()
    assert "https://github.com/org/demo/blob/v1.0.0/demo/__init__.py" in res_text.output
    assert "Requests: 6" in res_text.output

    res_md = runner.invoke(
        cli_app, ["quickcheck", "demo", "1.0.0", "2.0.0", "--format", "markdown"]
    )
    assert res_md.exit_code == 0, res_md.output
    assert "# Upgrade Risk Report" in res_md.output
    assert "not analyzed" in res_md.output.lower()

    res_json = runner.invoke(cli_app, ["quickcheck", "demo", "1.0.0", "2.0.0", "--format", "json"])
    assert res_json.exit_code == 0, res_json.output
    parsed = UpgradeReport.model_validate(json.loads(res_json.output))
    assert parsed.verdict == "high"
    assert parsed.mode == "signals-only"
    assert len(parsed.findings) == 1


@pytest.mark.asyncio
async def test_quickcheck_disk_cache_avoids_repeat_github_file_fetches(tmp_path) -> None:
    from app.quickcheck import QuickcheckLimits, run_quickcheck

    pypi_routes = {
        "/pypi/demo/1.0.0/json": (200, _make_pypi_payload(pkg="demo", version="1.0.0")),
        "/pypi/demo/2.0.0/json": (200, _make_pypi_payload(pkg="demo", version="2.0.0")),
    }
    github_routes = {
        "/repos/org/demo/tags": (200, [{"name": "v2.0.0"}, {"name": "v1.0.0"}], {}),
        "/repos/org/demo/compare/v1.0.0...v2.0.0": (
            200,
            {
                "html_url": "https://github.com/org/demo/compare/v1.0.0...v2.0.0",
                "total_commits": 1,
                "commits": [],
                "files": [{"filename": "demo/__init__.py", "status": "modified"}],
            },
            {},
        ),
        "/repos/org/demo/contents/demo/__init__.py?ref=v1.0.0": (
            200,
            {
                "type": "file",
                "encoding": "base64",
                "content": _b64("def connect(url, proxies=None):\n    pass\n"),
                "html_url": "https://github.com/org/demo/blob/v1.0.0/demo/__init__.py",
            },
            {},
        ),
        "/repos/org/demo/contents/demo/__init__.py?ref=v2.0.0": (
            200,
            {
                "type": "file",
                "encoding": "base64",
                "content": _b64("def connect(url):\n    pass\n"),
                "html_url": "https://github.com/org/demo/blob/v2.0.0/demo/__init__.py",
            },
            {},
        ),
    }

    cache_dir = tmp_path / "qc_cache"
    pypi1, gh1 = _make_mock_clients(pypi_routes=pypi_routes, github_routes=github_routes)
    async with pypi1, gh1:
        res1 = await run_quickcheck(
            "demo",
            "1.0.0",
            "2.0.0",
            limits=QuickcheckLimits(max_github_requests=20, max_files=10),
            cache_dir=cache_dir,
            pypi_http_client=pypi1,
            github_http_client=gh1,
        )

    pypi2, gh2 = _make_mock_clients(pypi_routes=pypi_routes, github_routes=github_routes)
    async with pypi2, gh2:
        res2 = await run_quickcheck(
            "demo",
            "1.0.0",
            "2.0.0",
            limits=QuickcheckLimits(max_github_requests=20, max_files=10),
            cache_dir=cache_dir,
            pypi_http_client=pypi2,
            github_http_client=gh2,
        )

    assert res1.github_requests == 4
    assert res2.github_requests == 0
    assert res2.github_cache_hits >= 4
    assert len(res2.report.findings) == len(res1.report.findings)


@pytest.mark.asyncio
async def test_quickcheck_skips_wasted_fetches_for_added_and_removed_files(tmp_path) -> None:
    from app.quickcheck import run_quickcheck

    seen_github_urls: list[str] = []

    def _pypi_handler(request: httpx.Request) -> httpx.Response:
        ver = "1.0.0" if "1.0.0" in request.url.path else "2.0.0"
        return httpx.Response(
            200, json=_make_pypi_payload(pkg="demo", version=ver), request=request
        )

    def _gh_handler(request: httpx.Request) -> httpx.Response:
        full = f"{request.url.path}?{request.url.query.decode('ascii')}"
        seen_github_urls.append(full)
        if request.url.path == "/repos/org/demo/tags":
            return httpx.Response(
                200, json=[{"name": "v2.0.0"}, {"name": "v1.0.0"}], request=request
            )
        if request.url.path == "/repos/org/demo/compare/v1.0.0...v2.0.0":
            return httpx.Response(
                200,
                json={
                    "html_url": "https://github.com/org/demo/compare/v1.0.0...v2.0.0",
                    "total_commits": 2,
                    "commits": [],
                    "files": [
                        {"filename": "demo/new_mod.py", "status": "added"},
                        {"filename": "demo/old_mod.py", "status": "removed"},
                    ],
                },
                request=request,
            )
        if "new_mod.py" in request.url.path and "ref=v2.0.0" in full:
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "encoding": "base64",
                    "content": _b64("def fresh():\n    pass\n"),
                    "html_url": "https://github.com/org/demo/blob/v2.0.0/demo/new_mod.py",
                },
                request=request,
            )
        if "old_mod.py" in request.url.path and "ref=v1.0.0" in full:
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "encoding": "base64",
                    "content": _b64("def legacy():\n    pass\n"),
                    "html_url": "https://github.com/org/demo/blob/v1.0.0/demo/old_mod.py",
                },
                request=request,
            )
        return httpx.Response(404, json={"message": "not found"}, request=request)

    pypi_http = httpx.AsyncClient(
        base_url="https://pypi.org", transport=httpx.MockTransport(_pypi_handler)
    )
    gh_http = httpx.AsyncClient(
        base_url="https://api.github.com", transport=httpx.MockTransport(_gh_handler)
    )
    async with pypi_http, gh_http:
        await run_quickcheck(
            "demo",
            "1.0.0",
            "2.0.0",
            cache_dir=tmp_path / "no_prev_cache",
            pypi_http_client=pypi_http,
            github_http_client=gh_http,
        )

    assert not any("new_mod.py" in u and "ref=v1.0.0" in u for u in seen_github_urls)
    assert not any("old_mod.py" in u and "ref=v2.0.0" in u for u in seen_github_urls)


@pytest.mark.asyncio
async def test_quickcheck_higher_budget_with_token_and_hint_when_partial_without_token(
    tmp_path,
) -> None:
    from app.quickcheck import QuickcheckLimits, default_quickcheck_limits, run_quickcheck

    anon = default_quickcheck_limits(has_github_token=False)
    authed = default_quickcheck_limits(has_github_token=True)
    assert authed.max_github_requests > anon.max_github_requests
    assert authed.max_files >= anon.max_files

    pypi_routes = {
        "/pypi/demo/1.0.0/json": (200, _make_pypi_payload(pkg="demo", version="1.0.0")),
        "/pypi/demo/2.0.0/json": (200, _make_pypi_payload(pkg="demo", version="2.0.0")),
    }
    files = [{"filename": f"demo/m{i}.py", "status": "modified"} for i in range(6)]
    github_routes: dict[str, tuple[int, Any, dict[str, str]]] = {
        "/repos/org/demo/tags": (200, [{"name": "v2.0.0"}, {"name": "v1.0.0"}], {}),
        "/repos/org/demo/compare/v1.0.0...v2.0.0": (
            200,
            {
                "html_url": "https://github.com/org/demo/compare/v1.0.0...v2.0.0",
                "total_commits": 1,
                "commits": [],
                "files": files,
            },
            {},
        ),
    }
    pypi_http, gh_http = _make_mock_clients(pypi_routes=pypi_routes, github_routes=github_routes)
    async with pypi_http, gh_http:
        res = await run_quickcheck(
            "demo",
            "1.0.0",
            "2.0.0",
            github_token=None,
            limits=QuickcheckLimits(max_github_requests=4, max_files=10),
            cache_dir=tmp_path / "cache",
            pypi_http_client=pypi_http,
            github_http_client=gh_http,
        )

    assert res.request_budget_hit is True
    combined_notes = " ".join([*res.report.coverage.truncation_notes, *res.report.not_found])
    assert "GITHUB_TOKEN" in combined_notes


@pytest.mark.asyncio
async def test_quickcheck_removed_param_cites_both_old_and_new_with_line_anchors(tmp_path) -> None:
    from app.quickcheck import render_quickcheck_text, run_quickcheck

    old_init = (
        "# header\n"
        "class Client:\n"
        "    def __init__(self, proxies=None):\n"
        "        pass\n\n"
        "def get(url, proxies=None):\n"
        "    return url\n"
    )
    new_init = (
        "# header\n"
        "# extra comment\n"
        "class Client:\n"
        "    def __init__(self):\n"
        "        pass\n\n"
        "def get(url):\n"
        "    return url\n"
    )
    pypi_routes = {
        "/pypi/demo/1.0.0/json": (200, _make_pypi_payload(pkg="demo", version="1.0.0")),
        "/pypi/demo/2.0.0/json": (200, _make_pypi_payload(pkg="demo", version="2.0.0")),
    }
    github_routes = {
        "/repos/org/demo/tags": (200, [{"name": "v2.0.0"}, {"name": "v1.0.0"}], {}),
        "/repos/org/demo/compare/v1.0.0...v2.0.0": (
            200,
            {
                "html_url": "https://github.com/org/demo/compare/v1.0.0...v2.0.0",
                "total_commits": 1,
                "commits": [],
                "files": [{"filename": "demo/__init__.py", "status": "modified"}],
            },
            {},
        ),
        "/repos/org/demo/contents/demo/__init__.py?ref=v1.0.0": (
            200,
            {
                "type": "file",
                "encoding": "base64",
                "content": _b64(old_init),
                "html_url": "https://github.com/org/demo/blob/v1.0.0/demo/__init__.py",
            },
            {},
        ),
        "/repos/org/demo/contents/demo/__init__.py?ref=v2.0.0": (
            200,
            {
                "type": "file",
                "encoding": "base64",
                "content": _b64(new_init),
                "html_url": "https://github.com/org/demo/blob/v2.0.0/demo/__init__.py",
            },
            {},
        ),
    }

    pypi_http, gh_http = _make_mock_clients(pypi_routes=pypi_routes, github_routes=github_routes)
    async with pypi_http, gh_http:
        res = await run_quickcheck(
            "demo",
            "1.0.0",
            "2.0.0",
            cache_dir=tmp_path / "cache",
            pypi_http_client=pypi_http,
            github_http_client=gh_http,
        )

    param_findings = [f for f in res.report.findings if f.change_kind == "param_removed"]
    assert len(param_findings) == 1
    ev = param_findings[0].evidence
    assert any("blob/v1.0.0/demo/__init__.py#L3" in u for u in ev), ev
    assert any("blob/v2.0.0/demo/__init__.py#L4" in u for u in ev), ev
    assert any("blob/v1.0.0/demo/__init__.py#L6" in u for u in ev), ev
    assert any("blob/v2.0.0/demo/__init__.py#L7" in u for u in ev), ev
    rendered = render_quickcheck_text(res)
    assert "blob/v1.0.0/demo/__init__.py#L3" in rendered
    assert "blob/v2.0.0/demo/__init__.py#L4" in rendered


@pytest.mark.parametrize("reason", ["rate_limited", "request_budget_hit"])
def test_quickcheck_partial_coverage_warns_at_top(reason: str) -> None:
    from app.quickcheck import QuickcheckResult, render_quickcheck_text
    from app.report.schema import Coverage
    from app.report.signals_only import build_signals_only_report

    report = build_signals_only_report(
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        findings=[],
        coverage=Coverage(
            sources_found=[],
            sources_missing=["compare", "releases", "changelog", "prs", "issues"],
            truncation_notes=["GitHub API rate limit exceeded; AST diff skipped or partial."],
            low_coverage=True,
        ),
    )
    qc = QuickcheckResult(
        report=report,
        pypi_requests=2,
        github_requests=2,
        total_requests=4,
        elapsed_seconds=1.2,
        rate_limited=(reason == "rate_limited"),
        request_budget_hit=(reason == "request_budget_hit"),
        repo="encode/httpx",
    )

    text = render_quickcheck_text(qc)
    top_text_lines = [line for line in text.splitlines() if line.strip()][:3]
    assert any("partial coverage" in line.lower() for line in top_text_lines), top_text_lines
    assert text.lower().index("partial coverage") < text.lower().index("verdict:")
    assert "0 found so far - analysis incomplete" in text.lower()
    assert "no deterministic pypi metadata or static ast public api breaks detected" not in (
        text.lower()
    )

    from app.quickcheck import render_quickcheck_markdown

    md = render_quickcheck_markdown(qc)
    top_md_lines = [line for line in md.splitlines() if line.strip()][:3]
    assert any("partial coverage" in line.lower() for line in top_md_lines), top_md_lines


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "gh_403_non_ratelimit",
        "gh_401",
        "gh_500",
        "gh_network_error",
        "no_repo",
        "unmapped_tags",
    ],
)
async def test_quickcheck_incomplete_ast_diff_always_warns_at_top(scenario: str) -> None:
    from app.quickcheck import (
        render_quickcheck_markdown,
        render_quickcheck_text,
        run_quickcheck,
    )

    if scenario == "no_repo":
        pypi_routes = {
            "/pypi/demo/1.0.0/json": (
                200,
                {
                    "info": {
                        "name": "demo",
                        "version": "1.0.0",
                        "requires_python": ">=3.10",
                        "requires_dist": [],
                        "project_urls": {"Homepage": "https://example.org/demo"},
                    },
                    "urls": [{"upload_time_iso_8601": "2024-01-01T00:00:00Z"}],
                },
            ),
            "/pypi/demo/2.0.0/json": (
                200,
                {
                    "info": {
                        "name": "demo",
                        "version": "2.0.0",
                        "requires_python": ">=3.10",
                        "requires_dist": [],
                        "project_urls": {"Homepage": "https://example.org/demo"},
                    },
                    "urls": [{"upload_time_iso_8601": "2024-06-01T00:00:00Z"}],
                },
            ),
        }
    else:
        pypi_routes = {
            "/pypi/demo/1.0.0/json": (200, _make_pypi_payload(pkg="demo", version="1.0.0")),
            "/pypi/demo/2.0.0/json": (200, _make_pypi_payload(pkg="demo", version="2.0.0")),
        }

    def _pypi_handler(request: httpx.Request) -> httpx.Response:
        status, body = pypi_routes[request.url.path]
        return httpx.Response(status, json=body, request=request)

    def _gh_handler(request: httpx.Request) -> httpx.Response:
        if scenario == "gh_403_non_ratelimit":
            return httpx.Response(403, json={"message": "Forbidden"}, request=request)
        if scenario == "gh_401":
            return httpx.Response(401, json={"message": "Bad credentials"}, request=request)
        if scenario == "gh_500":
            return httpx.Response(500, json={"message": "Internal Server Error"}, request=request)
        if scenario == "gh_network_error":
            raise httpx.ConnectError("DNS failure", request=request)
        if scenario == "unmapped_tags":
            return httpx.Response(200, json=[{"name": "unrelated-tag"}], request=request)
        return httpx.Response(404, json={"message": "Not Found"}, request=request)

    pypi_http = httpx.AsyncClient(
        base_url="https://pypi.org", transport=httpx.MockTransport(_pypi_handler)
    )
    gh_http = httpx.AsyncClient(
        base_url="https://api.github.com", transport=httpx.MockTransport(_gh_handler)
    )
    async with pypi_http, gh_http:
        res = await run_quickcheck(
            "demo",
            "1.0.0",
            "2.0.0",
            use_cache=False,
            pypi_http_client=pypi_http,
            github_http_client=gh_http,
        )

    assert res.ast_diff_complete is False
    text = render_quickcheck_text(res)
    top_text = [line for line in text.splitlines() if line.strip()][:3]
    assert any("analysis incomplete" in line.lower() for line in top_text), top_text
    assert text.lower().index("analysis incomplete") < text.lower().index("verdict:")
    assert "0 found so far - analysis incomplete" in text.lower()
    assert "no deterministic pypi metadata or static ast public api breaks detected" not in (
        text.lower()
    )

    md = render_quickcheck_markdown(res)
    top_md = [line for line in md.splitlines() if line.strip()][:3]
    assert any("analysis incomplete" in line.lower() for line in top_md), top_md
