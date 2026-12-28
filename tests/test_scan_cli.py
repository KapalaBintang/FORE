from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from app import cli as cli_module
from app.cli import app as cli_app


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _pypi_payload(pkg: str, version: str, *, req_py: str = ">=3.8") -> dict[str, Any]:
    return {
        "info": {
            "name": pkg,
            "version": version,
            "requires_python": req_py,
            "requires_dist": [],
            "project_urls": {"Source": f"https://github.com/org/{pkg}"},
            "home_page": f"https://github.com/org/{pkg}",
        },
        "urls": [{"upload_time_iso_8601": "2024-01-01T00:00:00Z"}],
    }


def _build_recording_transports(
    *,
    pkg: str = "httpx",
    old_ver: str = "0.27.0",
    new_ver: str = "0.28.0",
    latest_ver: str | None = None,
    recorded_requests: list[dict[str, str]] | None = None,
) -> tuple[httpx.AsyncClient, httpx.AsyncClient]:
    target_latest = latest_ver or new_ver

    def _record(request: httpx.Request) -> None:
        if recorded_requests is not None:
            recorded_requests.append(
                {
                    "url": str(request.url),
                    "headers": json.dumps(dict(request.headers)),
                    "body": request.content.decode("utf-8", errors="replace"),
                }
            )

    def _pypi_handler(request: httpx.Request) -> httpx.Response:
        _record(request)
        path = request.url.path
        if path == f"/pypi/{pkg}/json":
            return httpx.Response(
                200, json=_pypi_payload(pkg, target_latest, req_py=">=3.10"), request=request
            )
        if path == f"/pypi/{pkg}/{old_ver}/json":
            return httpx.Response(
                200, json=_pypi_payload(pkg, old_ver, req_py=">=3.8"), request=request
            )
        if path == f"/pypi/{pkg}/{new_ver}/json":
            return httpx.Response(
                200, json=_pypi_payload(pkg, new_ver, req_py=">=3.10"), request=request
            )
        return httpx.Response(404, json={"message": "not found"}, request=request)

    old_src = (
        "class Client:\n"
        "    def __init__(self, proxies=None, timeout=5.0):\n"
        "        self.proxies = proxies\n"
    )
    new_src = "class Client:\n    def __init__(self, proxy=None, timeout=5.0):\n        pass\n"

    def _gh_handler(request: httpx.Request) -> httpx.Response:
        _record(request)
        path = request.url.path
        query = request.url.query.decode("ascii")
        if path == f"/repos/org/{pkg}/tags":
            return httpx.Response(200, json=[{"name": new_ver}, {"name": old_ver}], request=request)
        if path == f"/repos/org/{pkg}/compare/{old_ver}...{new_ver}":
            return httpx.Response(
                200,
                json={
                    "html_url": f"https://github.com/org/{pkg}/compare/{old_ver}...{new_ver}",
                    "total_commits": 1,
                    "commits": [],
                    "files": [{"filename": f"{pkg}/__init__.py", "status": "modified"}],
                },
                request=request,
            )
        if path == f"/repos/org/{pkg}/contents/{pkg}/__init__.py" and f"ref={old_ver}" in query:
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "encoding": "base64",
                    "content": _b64(old_src),
                    "html_url": f"https://github.com/org/{pkg}/blob/{old_ver}/{pkg}/__init__.py",
                },
                request=request,
            )
        if path == f"/repos/org/{pkg}/contents/{pkg}/__init__.py" and f"ref={new_ver}" in query:
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "encoding": "base64",
                    "content": _b64(new_src),
                    "html_url": f"https://github.com/org/{pkg}/blob/{new_ver}/{pkg}/__init__.py",
                },
                request=request,
            )
        return httpx.Response(404, json={"message": "not found"}, request=request)

    return (
        httpx.AsyncClient(
            base_url="https://pypi.org", transport=httpx.MockTransport(_pypi_handler)
        ),
        httpx.AsyncClient(
            base_url="https://api.github.com", transport=httpx.MockTransport(_gh_handler)
        ),
    )


@pytest.mark.asyncio
async def test_scan_reads_requirements_and_pyproject_and_splits_affected_vs_no_usage(
    tmp_path: Path,
) -> None:
    from app.scan import render_scan_text, run_project_scan

    proj = tmp_path / "sample_app"
    proj.mkdir()
    (proj / "requirements.txt").write_text("httpx==0.27.0\n", encoding="utf-8")
    (proj / "pyproject.toml").write_text(
        '[project]\nname = "sample"\ndependencies = ["demo==1.0.0"]\n',
        encoding="utf-8",
    )
    (proj / "client.py").write_text(
        "import httpx\n\ndef fetch():\n    return httpx.Client(proxies={'http://': 'http://x'})\n",
        encoding="utf-8",
    )

    pypi_http, gh_http = _build_recording_transports(
        pkg="httpx", old_ver="0.27.0", new_ver="0.28.0"
    )
    async with pypi_http, gh_http:
        result = await run_project_scan(
            proj,
            to_specs=["httpx==0.28.0"],
            use_cache=False,
            pypi_http_client=pypi_http,
            github_http_client=gh_http,
        )

    assert len(result.packages) == 1
    entry = result.packages[0]
    assert entry.status == "checked"
    assert entry.from_version == "0.27.0"
    assert entry.to_version == "0.28.0"
    assert entry.impact is not None
    assert any(h.file_path == "client.py" and h.line == 4 for h in entry.impact.affects_project)
    assert len(entry.impact.no_usage_found) >= 1

    text = render_scan_text(result)
    assert "client.py:4" in text
    assert "Affected code lines" in text
    assert "No usage found" in text
    assert "dynamic" in text.lower()
    assert "not analyzed" in text.lower()


@pytest.mark.asyncio
async def test_scan_reports_unpinned_and_unresolvable_without_guessing(tmp_path: Path) -> None:
    from app.scan import render_scan_text, run_project_scan

    proj = tmp_path / "unpinned_app"
    proj.mkdir()
    (proj / "requirements.txt").write_text("requests>=2.31.0\nrich\n", encoding="utf-8")
    (proj / "main.py").write_text("import requests\n", encoding="utf-8")

    result = await run_project_scan(
        proj,
        to_specs=["requests==2.32.0", "missingpkg==1.0.0"],
        use_cache=False,
    )

    by_pkg = {p.package: p for p in result.packages}
    assert by_pkg["requests"].status == "unpinned"
    assert by_pkg["requests"].from_version is None
    assert by_pkg["missingpkg"].status == "unresolvable"
    assert by_pkg["missingpkg"].from_version is None

    text = render_scan_text(result)
    assert "unpinned" in text.lower()
    assert "unresolvable" in text.lower() or "not found" in text.lower()


@pytest.mark.asyncio
async def test_scan_requirements_caps_packages_and_reports_skipped(tmp_path: Path) -> None:
    from app.scan import render_scan_text, run_project_scan

    proj = tmp_path / "multi_pkg"
    proj.mkdir()
    reqs = proj / "reqs.txt"
    reqs.write_text(
        "httpx==0.27.0\npkg-b==1.0.0\npkg-c==1.0.0\nrequests>=2.31.0\n",
        encoding="utf-8",
    )
    (proj / "app.py").write_text("import httpx\nhttpx.Client(proxies={})\n", encoding="utf-8")

    pypi_http, gh_http = _build_recording_transports(
        pkg="httpx", old_ver="0.27.0", new_ver="0.28.0", latest_ver="0.28.0"
    )
    async with pypi_http, gh_http:
        result = await run_project_scan(
            proj,
            requirements_file=reqs,
            max_packages=1,
            use_cache=False,
            pypi_http_client=pypi_http,
            github_http_client=gh_http,
        )

    assert len([p for p in result.packages if p.status == "checked"]) == 1
    assert "pkg-b" in result.skipped_packages
    assert "pkg-c" in result.skipped_packages
    assert any(p.package == "requests" and p.status == "unpinned" for p in result.packages)

    text = render_scan_text(result)
    assert "pkg-b" in text
    assert "pkg-c" in text
    assert "skipped" in text.lower()
    assert "latest on pypi" in text.lower()
    assert result.packages[0].to_version_source == "pypi_latest"


@pytest.mark.asyncio
async def test_scan_user_source_never_leaves_machine_in_any_outbound_request(
    tmp_path: Path,
) -> None:
    from app.scan import run_project_scan

    sentinel = "PRIVATE_USER_SOURCE_SENTINEL_9f3c7e2a"
    proj = tmp_path / "private_repo"
    proj.mkdir()
    (proj / "requirements.txt").write_text(
        f"# internal comment {sentinel}\nhttpx==0.27.0\n",
        encoding="utf-8",
    )
    (proj / f"billing_{sentinel}.py").write_text(
        f'import httpx\nSECRET_VAR_{sentinel} = "{sentinel}"\n'
        f"client = httpx.Client(proxies={{'http://': 'http://internal.{sentinel}'}})\n",
        encoding="utf-8",
    )

    outbound: list[dict[str, str]] = []
    pypi_http, gh_http = _build_recording_transports(
        pkg="httpx",
        old_ver="0.27.0",
        new_ver="0.28.0",
        recorded_requests=outbound,
    )
    async with pypi_http, gh_http:
        result = await run_project_scan(
            proj,
            to_specs=["httpx==0.28.0"],
            use_cache=False,
            pypi_http_client=pypi_http,
            github_http_client=gh_http,
        )

    assert len(outbound) >= 4
    for req in outbound:
        assert sentinel not in req["url"], f"User source leaked in URL: {req['url']}"
        assert sentinel not in req["headers"], f"User source leaked in headers: {req['headers']}"
        assert sentinel not in req["body"], f"User source leaked in body: {req['body']}"

    # Confirm the local AST scanner STILL scanned the private file locally!
    assert result.packages[0].impact is not None
    assert any(
        f"billing_{sentinel}.py" in h.file_path for h in result.packages[0].impact.affects_project
    )


def test_scan_cli_supports_to_requirements_and_formats(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.impact.models import ImpactHit, ImpactResult, ImpactScanCoverage
    from app.quickcheck import QuickcheckResult
    from app.report.schema import Coverage, Finding
    from app.report.signals_only import build_signals_only_report
    from app.scan import PackageScanEntry, ProjectScanResult

    proj = tmp_path / "proj"
    proj.mkdir()
    reqs = proj / "requirements.txt"
    reqs.write_text("httpx==0.27.0\n", encoding="utf-8")

    finding = Finding(
        id="SIG-API-001",
        category="signature_changed",
        severity="high",
        description="Removed parameter `proxies` from `httpx.Client.__init__`.",
        affected_symbols=["httpx.Client.__init__"],
        evidence=[
            "https://github.com/encode/httpx/blob/0.27.0/httpx/_client.py#L618",
            "https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py#L641",
        ],
    )
    report = build_signals_only_report(
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        findings=[finding],
        coverage=Coverage(
            sources_found=["compare"],
            sources_missing=["releases", "changelog", "prs", "issues"],
        ),
    )
    impact = ImpactResult(
        target=str(proj),
        affects_project=[
            ImpactHit(
                finding_id="SIG-API-001",
                file_path="app.py",
                line=7,
                symbol="httpx.Client.__init__",
                reason="call passes removed keyword argument 'proxies'",
            )
        ],
        no_usage_found=[],
        coverage=ImpactScanCoverage(files_scanned=1),
    )
    fake_result = ProjectScanResult(
        project_path=str(proj),
        requirements_sources=["requirements.txt"],
        max_packages=5,
        packages=[
            PackageScanEntry(
                package="httpx",
                source_file="requirements.txt",
                specifier="==0.27.0",
                from_version="0.27.0",
                to_version="0.28.0",
                status="checked",
                quickcheck=QuickcheckResult(
                    report=report,
                    pypi_requests=2,
                    github_requests=4,
                    total_requests=6,
                    elapsed_seconds=0.5,
                    ast_diff_complete=True,
                    repo="encode/httpx",
                    from_tag="0.27.0",
                    to_tag="0.28.0",
                    files_analyzed=1,
                ),
                impact=impact,
            )
        ],
    )

    async def _fake_exec(*_args: Any, **_kwargs: Any) -> ProjectScanResult:
        return fake_result

    monkeypatch.setattr(cli_module, "_execute_scan", _fake_exec)
    runner = CliRunner()

    res_text = runner.invoke(cli_app, ["scan", str(proj), "--to", "httpx==0.28.0"])
    assert res_text.exit_code == 0, res_text.output
    assert "app.py:7" in res_text.output
    assert "dynamic" in res_text.output.lower()

    res_req = runner.invoke(cli_app, ["scan", str(proj), "--requirements", str(reqs)])
    assert res_req.exit_code == 0, res_req.output
    assert "httpx" in res_req.output

    res_json = runner.invoke(
        cli_app, ["scan", str(proj), "--to", "httpx==0.28.0", "--format", "json"]
    )
    assert res_json.exit_code == 0, res_json.output
    parsed = json.loads(res_json.output)
    assert parsed["packages"][0]["package"] == "httpx"
    assert parsed["packages"][0]["impact"]["affects_project"][0]["line"] == 7


def test_parse_requirements_strips_utf8_bom(tmp_path: Path) -> None:
    from app.impact.requirements import parse_requirements_file

    req_file = tmp_path / "requirements.txt"
    req_file.write_bytes(b"\xef\xbb\xbfhttpx==0.27.0\nrequests>=2.31.0\n")
    parsed = parse_requirements_file(req_file)
    assert "httpx" in parsed
    assert str(parsed["httpx"].specifier) == "==0.27.0"


@pytest.mark.parametrize("reason", ["rate_limited", "request_budget_hit"])
def test_scan_partial_coverage_warns_at_top_and_never_reads_clean(
    tmp_path: Path, reason: str
) -> None:
    from app.impact.models import ImpactResult, ImpactScanCoverage
    from app.quickcheck import QuickcheckResult
    from app.report.schema import Coverage
    from app.report.signals_only import build_signals_only_report
    from app.scan import PackageScanEntry, ProjectScanResult, render_scan_markdown, render_scan_text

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
        elapsed_seconds=1.1,
        rate_limited=(reason == "rate_limited"),
        request_budget_hit=(reason == "request_budget_hit"),
        repo="encode/httpx",
    )
    impact = ImpactResult(
        target=str(tmp_path),
        coverage=ImpactScanCoverage(files_scanned=1),
    )
    scan_res = ProjectScanResult(
        project_path=str(tmp_path),
        requirements_sources=["requirements.txt"],
        max_packages=5,
        packages=[
            PackageScanEntry(
                package="httpx",
                source_file="requirements.txt",
                specifier="==0.27.0",
                from_version="0.27.0",
                to_version="0.28.0",
                to_version_source="explicit",
                status="checked",
                quickcheck=qc,
                impact=impact,
            )
        ],
    )

    text = render_scan_text(scan_res)
    top_text_lines = [line for line in text.splitlines() if line.strip()][:3]
    assert any("partial coverage" in line.lower() for line in top_text_lines), top_text_lines
    assert text.lower().index("partial coverage") < text.lower().index("package: httpx")
    assert "0 found so far - analysis incomplete" in text.lower()
    assert "no static matches found" not in text.lower()
    assert "affected code lines (0):" not in text.lower()

    md = render_scan_markdown(scan_res)
    top_md_lines = [line for line in md.splitlines() if line.strip()][:3]
    assert any("partial coverage" in line.lower() for line in top_md_lines), top_md_lines
    assert md.lower().index("partial coverage") < md.lower().index("## `httpx`")
    assert "0 found so far - analysis incomplete" in md.lower()
    assert "none found by static ast scan" not in md.lower()
    assert "affected code lines (0)" not in md.lower()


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
async def test_scan_and_action_never_render_clean_when_ast_diff_did_not_run(
    tmp_path: Path, scenario: str
) -> None:
    from app.action import render_pr_comment
    from app.scan import render_scan_markdown, render_scan_text, run_project_scan

    proj = tmp_path / f"app_{scenario}"
    proj.mkdir()
    (proj / "requirements.txt").write_text("demo==1.0.0\n", encoding="utf-8")
    (proj / "main.py").write_text("import demo\ndemo.run()\n", encoding="utf-8")

    project_urls = (
        {"Homepage": "https://example.org/demo"}
        if scenario == "no_repo"
        else {"Source": "https://github.com/org/demo"}
    )

    def _pypi_handler(request: httpx.Request) -> httpx.Response:
        ver = "1.0.0" if "1.0.0" in request.url.path else "2.0.0"
        return httpx.Response(
            200,
            json={
                "info": {
                    "name": "demo",
                    "version": ver,
                    "requires_python": ">=3.10",
                    "requires_dist": [],
                    "project_urls": project_urls,
                },
                "urls": [{"upload_time_iso_8601": "2024-01-01T00:00:00Z"}],
            },
            request=request,
        )

    def _gh_handler(request: httpx.Request) -> httpx.Response:
        if scenario == "gh_403_non_ratelimit":
            return httpx.Response(403, json={"message": "Forbidden"}, request=request)
        if scenario == "gh_401":
            return httpx.Response(401, json={"message": "Bad credentials"}, request=request)
        if scenario == "gh_500":
            return httpx.Response(500, json={"message": "Server error"}, request=request)
        if scenario == "gh_network_error":
            raise httpx.ConnectError("network down", request=request)
        if scenario == "unmapped_tags":
            return httpx.Response(200, json=[{"name": "unrelated"}], request=request)
        return httpx.Response(404, json={"message": "Not Found"}, request=request)

    pypi_http = httpx.AsyncClient(
        base_url="https://pypi.org", transport=httpx.MockTransport(_pypi_handler)
    )
    gh_http = httpx.AsyncClient(
        base_url="https://api.github.com", transport=httpx.MockTransport(_gh_handler)
    )
    async with pypi_http, gh_http:
        res = await run_project_scan(
            proj,
            to_specs=["demo==2.0.0"],
            use_cache=False,
            pypi_http_client=pypi_http,
            github_http_client=gh_http,
        )

    assert len(res.packages) == 1
    assert res.packages[0].quickcheck is not None
    assert res.packages[0].quickcheck.ast_diff_complete is False

    text = render_scan_text(res)
    top_text = [line for line in text.splitlines() if line.strip()][:3]
    assert any("analysis incomplete" in line.lower() for line in top_text), top_text
    assert "0 found so far - analysis incomplete" in text.lower()
    assert "no static matches found" not in text.lower()
    assert "affected code lines (0):" not in text.lower()

    md = render_scan_markdown(res)
    top_md = [line for line in md.splitlines() if line.strip()][:3]
    assert any("analysis incomplete" in line.lower() for line in top_md), top_md
    assert "0 found so far - analysis incomplete" in md.lower()
    assert "none found by static ast scan" not in md.lower()
    assert "affected code lines (0)" not in md.lower()

    comment = render_pr_comment(res)
    top_comment = [line for line in comment.splitlines() if line.strip()][:4]
    assert any("analysis incomplete" in line.lower() for line in top_comment), top_comment
    assert "0 found so far - analysis incomplete" in comment.lower()
    assert "none detected by static ast scan" not in comment.lower()
    assert "affected code lines (0)" not in comment.lower()
