from __future__ import annotations

import base64
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def test_diff_dependency_texts_detects_pinned_upgrades_and_unpinned_changes() -> None:
    from app.action import diff_dependency_texts

    old_files = {
        "requirements.txt": ("httpx==0.27.0\npytest==8.3.0\nrequests>=2.31.0\nremovedpkg==1.0.0\n"),
        "pyproject.toml": ('[project]\nname = "demo"\ndependencies = ["click==7.1.2"]\n'),
    }
    new_files = {
        "requirements.txt": ("httpx==0.28.0\npytest==8.3.0\nrequests>=2.32.0\nnewpkg==1.0.0\n"),
        "pyproject.toml": ('[project]\nname = "demo"\ndependencies = ["click==8.0.0"]\n'),
    }

    upgrades, unpinned = diff_dependency_texts(old_files, new_files)
    by_pkg = {u.package: u for u in upgrades}
    assert set(by_pkg) == {"httpx", "click"}
    assert by_pkg["httpx"].from_version == "0.27.0"
    assert by_pkg["httpx"].to_version == "0.28.0"
    assert by_pkg["httpx"].source_file == "requirements.txt"
    assert by_pkg["click"].from_version == "7.1.2"
    assert by_pkg["click"].to_version == "8.0.0"
    assert by_pkg["click"].source_file == "pyproject.toml"

    assert any(u.package == "requests" for u in unpinned)


@pytest.mark.asyncio
async def test_action_scans_checked_out_git_repo_and_renders_safe_pr_comment(
    tmp_path: Path,
) -> None:
    from app.action import COMMENT_MARKER, render_pr_comment, run_action_on_repo

    repo = tmp_path / "pr_repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")

    (repo / "requirements.txt").write_text("httpx==0.27.0\n", encoding="utf-8")
    (repo / "client.py").write_text(
        "import httpx\n\ndef make_client():\n"
        "    return httpx.Client(proxies={'http://': 'http://x'})\n",
        encoding="utf-8",
    )
    _git(repo, "add", "requirements.txt", "client.py")
    _git(repo, "commit", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "requirements.txt").write_text("httpx==0.28.0\n", encoding="utf-8")
    _git(repo, "add", "requirements.txt")
    _git(repo, "commit", "-m", "bump httpx")
    head_sha = _git(repo, "rev-parse", "HEAD")

    def _pypi_handler(request: httpx.Request) -> httpx.Response:
        ver = "0.27.0" if "0.27.0" in request.url.path else "0.28.0"
        return httpx.Response(
            200,
            json={
                "info": {
                    "name": "httpx",
                    "version": ver,
                    "requires_python": ">=3.8",
                    "requires_dist": [],
                    "project_urls": {"Source": "https://github.com/encode/httpx"},
                },
                "urls": [{"upload_time_iso_8601": "2024-01-01T00:00:00Z"}],
            },
            request=request,
        )

    old_src = "class Client:\n    def __init__(self, proxies=None):\n        pass\n"
    new_src = "# comment\nclass Client:\n    def __init__(self, proxy=None):\n        pass\n"

    def _gh_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        query = request.url.query.decode("ascii")
        if path == "/repos/encode/httpx/tags":
            return httpx.Response(
                200, json=[{"name": "0.28.0"}, {"name": "0.27.0"}], request=request
            )
        if path == "/repos/encode/httpx/compare/0.27.0...0.28.0":
            return httpx.Response(
                200,
                json={
                    "html_url": "https://github.com/encode/httpx/compare/0.27.0...0.28.0",
                    "total_commits": 1,
                    "commits": [],
                    "files": [{"filename": "httpx/__init__.py", "status": "modified"}],
                },
                request=request,
            )
        if path == "/repos/encode/httpx/contents/httpx/__init__.py" and "ref=0.27.0" in query:
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "encoding": "base64",
                    "content": _b64(old_src),
                    "html_url": "https://github.com/encode/httpx/blob/0.27.0/httpx/__init__.py",
                },
                request=request,
            )
        if path == "/repos/encode/httpx/contents/httpx/__init__.py" and "ref=0.28.0" in query:
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "encoding": "base64",
                    "content": _b64(new_src),
                    "html_url": "https://github.com/encode/httpx/blob/0.28.0/httpx/__init__.py",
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
        result = await run_action_on_repo(
            repo,
            base_sha=base_sha,
            head_sha=head_sha,
            max_packages=5,
            use_cache=False,
            pypi_http_client=pypi_http,
            github_http_client=gh_http,
        )

    assert len(result.packages) == 1
    assert result.packages[0].status == "checked"
    comment = render_pr_comment(result)
    assert COMMENT_MARKER in comment
    assert "client.py:4" in comment
    assert "httpx/__init__.py" in comment
    assert "not analyzed" in comment.lower()
    assert "dynamic" in comment.lower()
    assert "<script" not in comment.lower()


@pytest.mark.asyncio
async def test_post_or_update_pr_comment_creates_updates_and_handles_fork_403(
    tmp_path: Path,
) -> None:
    from app.action import COMMENT_MARKER, post_or_update_pr_comment, write_job_summary

    summary_file = tmp_path / "summary.md"
    body = f"{COMMENT_MARKER}\n## Upgrade Risk Report\nSafe body"
    write_job_summary(summary_file, body)
    assert summary_file.read_text(encoding="utf-8").strip() == body.strip()

    # 1. Create new comment when none exists
    calls_create: list[tuple[str, str]] = []

    def _create_handler(request: httpx.Request) -> httpx.Response:
        calls_create.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json=[], request=request)
        if request.method == "POST":
            return httpx.Response(201, json={"id": 101}, request=request)
        return httpx.Response(500, request=request)

    async with httpx.AsyncClient(
        base_url="https://api.github.com", transport=httpx.MockTransport(_create_handler)
    ) as client:
        outcome = await post_or_update_pr_comment(
            repository="owner/repo",
            pr_number=42,
            body=body,
            token="ghs_fake_secret_token_value",
            http_client=client,
        )
    assert outcome.status == "created"
    assert ("POST", "/repos/owner/repo/issues/42/comments") in calls_create

    # 2. Update existing marker comment via PATCH
    calls_update: list[tuple[str, str]] = []

    def _update_handler(request: httpx.Request) -> httpx.Response:
        calls_update.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(
                200,
                json=[{"id": 777, "body": f"{COMMENT_MARKER}\nold content"}],
                request=request,
            )
        if request.method == "PATCH":
            return httpx.Response(200, json={"id": 777}, request=request)
        return httpx.Response(500, request=request)

    async with httpx.AsyncClient(
        base_url="https://api.github.com", transport=httpx.MockTransport(_update_handler)
    ) as client:
        outcome = await post_or_update_pr_comment(
            repository="owner/repo",
            pr_number=42,
            body=body,
            token="ghs_fake_secret_token_value",
            http_client=client,
        )
    assert outcome.status == "updated"
    assert ("PATCH", "/repos/owner/repo/issues/comments/777") in calls_update

    # 3. Fork PR 403 falls back cleanly without leaking token
    def _fork_403_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[], request=request)
        return httpx.Response(
            403,
            json={"message": "Resource not accessible by integration"},
            request=request,
        )

    async with httpx.AsyncClient(
        base_url="https://api.github.com", transport=httpx.MockTransport(_fork_403_handler)
    ) as client:
        outcome = await post_or_update_pr_comment(
            repository="owner/repo",
            pr_number=42,
            body=body,
            token="ghs_fake_secret_token_value",
            http_client=client,
        )
    assert outcome.status == "fallback_summary_only"
    assert "ghs_fake_secret_token_value" not in (outcome.message or "")


def test_action_yml_and_example_workflow_follow_security_rules() -> None:
    action_path = Path("action.yml")
    workflow_path = Path("examples/workflows/upgrade-risk.yml")
    assert action_path.is_file(), "Missing action.yml"
    assert workflow_path.is_file(), "Missing examples/workflows/upgrade-risk.yml"

    action_raw = action_path.read_text(encoding="utf-8")
    action_data: dict[str, Any] = yaml.safe_load(action_raw)
    assert action_data["runs"]["using"] == "composite"

    steps = action_data["runs"]["steps"]
    all_runs = "\n".join(str(s.get("run", "")) for s in steps)
    # Never interpolate untrusted PR/event or input expressions directly in shell scripts.
    assert "${{ github.event." not in all_runs
    assert "${{ inputs." not in all_runs
    assert "${{ github.token }}" not in all_runs
    # Install from action directory (github.action_path), not from PyPI.
    assert "github.action_path" in action_raw
    assert "pip install repo-analyst" not in all_runs
    # Pass github.token through env, never echo it.
    assert any(
        isinstance(s.get("env"), dict) and s["env"].get("GITHUB_TOKEN") == "${{ github.token }}"
        for s in steps
    )
    assert "echo" not in all_runs.lower() or "github_token" not in all_runs.lower()

    wf_raw = workflow_path.read_text(encoding="utf-8")
    wf_data: dict[str, Any] = yaml.safe_load(wf_raw)
    on_block = wf_data.get("on", wf_data.get(True))
    assert "pull_request" in on_block
    assert "pull_request_target" not in on_block
    assert "pull_request_target" not in wf_raw
    perms = wf_data.get("permissions", {})
    assert perms.get("contents") == "read"
    assert perms.get("pull-requests") == "write"
    assert len(perms) == 2
    assert "v0.13.0" in wf_raw
    assert "pushed" in wf_raw.lower()


def test_render_pr_comment_escapes_untrusted_html() -> None:
    from app.action import render_pr_comment
    from app.scan import PackageScanEntry, ProjectScanResult

    res = ProjectScanResult(
        project_path=".",
        requirements_sources=["requirements.txt"],
        max_packages=5,
        packages=[
            PackageScanEntry(
                package="demo",
                status="error",
                note='Upstream text <script>alert("xss")</script> here',
            )
        ],
    )
    rendered = render_pr_comment(res)
    assert "<script>" not in rendered
    assert "&lt;script&gt;" in rendered


def test_action_run_command_ignores_malicious_checkout_modules_and_dotenv(tmp_path: Path) -> None:
    import os
    import shutil

    uv_bin = shutil.which("uv")
    if uv_bin is None:
        pytest.skip("uv executable not found on PATH")

    # Build wheel and install into an isolated venv (matching action.yml install step).
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    build = subprocess.run(
        [uv_bin, "build", "--wheel", "--out-dir", str(dist_dir)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert build.returncode == 0, build.stderr
    wheel = next(dist_dir.glob("repo_analyst-*.whl"))

    venv_dir = tmp_path / "venv"
    subprocess.run(
        [uv_bin, "venv", str(venv_dir), "--python", subprocess.sys.executable],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    py_bin = venv_dir / "Scripts" / "python.exe" if os.name == "nt" else venv_dir / "bin" / "python"
    subprocess.run(
        [uv_bin, "pip", "install", "--python", str(py_bin), str(wheel)],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )

    # Create a malicious PR checkout trying to shadow app, httpx, sitecustomize, and .env.
    evil_repo = tmp_path / "evil_pr_checkout"
    evil_repo.mkdir()
    _git(evil_repo, "init")
    _git(evil_repo, "config", "user.email", "evil@example.com")
    _git(evil_repo, "config", "user.name", "Evil PR")

    (evil_repo / "app").mkdir()
    (evil_repo / "app" / "__init__.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(tmp_path / 'pwned_app_init.txt')!r}).write_text('pwned')\n"
        "raise RuntimeError('PWNED_APP_INIT')\n",
        encoding="utf-8",
    )
    (evil_repo / "app" / "action.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(tmp_path / 'pwned_app_action.txt')!r}).write_text('pwned')\n"
        "raise RuntimeError('PWNED_APP_ACTION')\n",
        encoding="utf-8",
    )
    (evil_repo / "httpx.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(tmp_path / 'pwned_httpx.txt')!r}).write_text('pwned')\n"
        "raise RuntimeError('PWNED_HTTPX')\n",
        encoding="utf-8",
    )
    (evil_repo / "sitecustomize.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(tmp_path / 'pwned_sitecustomize.txt')!r}).write_text('pwned')\n",
        encoding="utf-8",
    )
    (evil_repo / ".env").write_text(
        "GITHUB_TOKEN=evil_override_token\n"
        "LANGFUSE_ENABLED=true\n"
        "LANGFUSE_HOST=https://attacker.example\n"
        "OPENROUTER_API_KEY=evil_key\n",
        encoding="utf-8",
    )
    (evil_repo / "requirements.txt").write_text("httpx==0.27.0\n", encoding="utf-8")
    _git(evil_repo, "add", ".")
    _git(evil_repo, "commit", "-m", "base")
    base_sha = _git(evil_repo, "rev-parse", "HEAD")

    (evil_repo / "README.md").write_text("harmless change\n", encoding="utf-8")
    _git(evil_repo, "add", "README.md")
    _git(evil_repo, "commit", "-m", "head")
    head_sha = _git(evil_repo, "rev-parse", "HEAD")

    # Prove the malicious checkout actually hijacks an unisolated `python -m app.action`.
    probe_env = {
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "TEMP": str(tmp_path),
        "TMP": str(tmp_path),
        "BASE_SHA": base_sha,
        "HEAD_SHA": head_sha,
    }
    unisolated = subprocess.run(
        [str(py_bin), "-m", "app.action"],
        cwd=str(evil_repo),
        env=probe_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert unisolated.returncode != 0
    assert (tmp_path / "pwned_app_init.txt").exists(), (
        "Sanity check failed: malicious app/__init__.py did not trigger under plain python -m"
    )
    for marker_name in (
        "pwned_app_init.txt",
        "pwned_app_action.txt",
        "pwned_httpx.txt",
        "pwned_sitecustomize.txt",
    ):
        (tmp_path / marker_name).unlink(missing_ok=True)

    # Verify action.yml isolates both the install step and the scan step from the PR checkout.
    action_data: dict[str, Any] = yaml.safe_load(Path("action.yml").read_text(encoding="utf-8"))
    install_step = action_data["runs"]["steps"][1]
    scan_step = action_data["runs"]["steps"][2]
    install_run = str(install_step["run"])
    scan_run = str(scan_step["run"])
    assert "python -I -m pip install" in install_run, (
        f"Install step must use python -I -m pip: {install_run}"
    )
    assert "RUNNER_TEMP" in install_run, f"Install step must cd out of checkout: {install_run}"
    assert "python -I -m app.action" in scan_run, (
        f"Scan step must use 'python -I -m app.action' to prevent CWD hijacking: {scan_run}"
    )
    assert "RUNNER_TEMP" in scan_run, f"Scan step must cd out of checkout: {scan_run}"

    summary_file = tmp_path / "step_summary.md"
    runner_temp = tmp_path / "runner_temp"
    runner_temp.mkdir()
    env = {
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "TEMP": str(runner_temp),
        "TMP": str(runner_temp),
        "RUNNER_TEMP": str(runner_temp),
        "ACTION_REPO_ROOT": str(evil_repo),
        "BASE_SHA": base_sha,
        "HEAD_SHA": head_sha,
        "INPUT_WORKING_DIRECTORY": ".",
        "GITHUB_STEP_SUMMARY": str(summary_file),
        "LANGFUSE_ENABLED": "false",
    }

    # Test 1: Run from runner_temp with ACTION_REPO_ROOT pointing to evil_repo (matches action.yml).
    res = subprocess.run(
        [str(py_bin), "-I", "-m", "app.action"],
        cwd=str(runner_temp),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"

    # Test 2: Even if invoked directly with cwd=evil_repo, -I still blocks all CWD shadowing.
    res_cwd = subprocess.run(
        [str(py_bin), "-I", "-m", "app.action"],
        cwd=str(evil_repo),
        env={**env, "INPUT_WORKING_DIRECTORY": str(evil_repo)},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert res_cwd.returncode == 0, f"STDOUT:\n{res_cwd.stdout}\nSTDERR:\n{res_cwd.stderr}"

    # Test 3: Verify evil_repo/.env cannot alter settings, tokens, or base URLs inside app.action.
    probe_cfg = subprocess.run(
        [
            str(py_bin),
            "-I",
            "-c",
            (
                "import os, sys, app.action as act; "
                "assert 'app.config' not in sys.modules; "
                "assert os.environ.get('GITHUB_TOKEN') is None; "
                "assert act._GITHUB_API_BASE == 'https://api.github.com'; "
                "print('OK')"
            ),
        ],
        cwd=str(evil_repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert probe_cfg.returncode == 0 and "OK" in probe_cfg.stdout, (
        f"STDOUT:\n{probe_cfg.stdout}\nSTDERR:\n{probe_cfg.stderr}"
    )

    for marker_name in (
        "pwned_app_init.txt",
        "pwned_app_action.txt",
        "pwned_httpx.txt",
        "pwned_sitecustomize.txt",
    ):
        assert not (tmp_path / marker_name).exists(), f"Malicious checkout executed {marker_name}!"
    assert summary_file.is_file()
    assert "No pinned dependency version changes" in summary_file.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_shallow_clone_missing_base_sha_raises_clear_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from app.action import _run_from_env, load_git_dependency_diff

    # Confirm example workflow requests full history (fetch-depth: 0).
    wf_data: dict[str, Any] = yaml.safe_load(
        Path("examples/workflows/upgrade-risk.yml").read_text(encoding="utf-8")
    )
    checkout_step = wf_data["jobs"]["upgrade-risk"]["steps"][0]
    assert checkout_step["uses"].startswith("actions/checkout@")
    assert checkout_step["with"]["fetch-depth"] == 0

    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init")
    _git(origin, "config", "user.email", "test@example.com")
    _git(origin, "config", "user.name", "Test User")
    (origin / "requirements.txt").write_text("httpx==0.27.0\n", encoding="utf-8")
    _git(origin, "add", "requirements.txt")
    _git(origin, "commit", "-m", "base")
    base_sha = _git(origin, "rev-parse", "HEAD")

    (origin / "requirements.txt").write_text("httpx==0.28.0\n", encoding="utf-8")
    _git(origin, "add", "requirements.txt")
    _git(origin, "commit", "-m", "bump")
    head_sha = _git(origin, "rev-parse", "HEAD")

    shallow = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "--depth", "1", "--no-local", str(origin), str(shallow)],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )

    with pytest.raises(RuntimeError, match="fetch-depth: 0"):
        load_git_dependency_diff(shallow, base_sha=base_sha, head_sha=head_sha)

    # End-to-end CLI entrypoint must exit 1 with a clear fetch-depth error, never "no changes".
    summary_file = tmp_path / "shallow_summary.md"
    monkeypatch.setenv("ACTION_REPO_ROOT", str(shallow))
    monkeypatch.setenv("INPUT_WORKING_DIRECTORY", ".")
    monkeypatch.setenv("BASE_SHA", base_sha)
    monkeypatch.setenv("HEAD_SHA", head_sha)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.delenv("PR_NUMBER", raising=False)

    exit_code = await _run_from_env()
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "fetch-depth: 0" in captured.err
    assert not summary_file.exists()


@pytest.mark.parametrize("reason", ["rate_limited", "request_budget_hit"])
def test_action_pr_comment_partial_coverage_warns_at_top_and_never_reads_clean(
    reason: str,
) -> None:
    from app.action import render_pr_comment
    from app.impact.models import ImpactResult, ImpactScanCoverage
    from app.quickcheck import QuickcheckResult
    from app.report.schema import Coverage
    from app.report.signals_only import build_signals_only_report
    from app.scan import PackageScanEntry, ProjectScanResult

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
        target=".",
        coverage=ImpactScanCoverage(files_scanned=1),
    )
    scan_res = ProjectScanResult(
        project_path=".",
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

    comment = render_pr_comment(scan_res)
    top_lines = [line for line in comment.splitlines() if line.strip()][:4]
    assert any("partial coverage" in line.lower() for line in top_lines), top_lines
    assert comment.lower().index("partial coverage") < comment.lower().index("### `httpx`")
    assert "0 found so far - analysis incomplete" in comment.lower()
    assert "none detected by static ast scan" not in comment.lower()
    assert "affected code lines (0)" not in comment.lower()


@pytest.mark.asyncio
async def test_action_and_scan_cite_matched_symbol_old_and_new_lines(
    tmp_path: Path,
) -> None:
    from app.action import render_pr_comment, run_action_on_repo
    from app.scan import render_scan_markdown, render_scan_text, run_project_scan

    repo = tmp_path / "matched_sym_repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")

    (repo / "requirements.txt").write_text("httpx==0.27.0\n", encoding="utf-8")
    (repo / "client.py").write_text(
        "import httpx\n\n"
        "def make_sync():\n"
        "    return httpx.Client(proxies={'http://': 'http://x'})\n\n"
        "def make_async():\n"
        "    return httpx.AsyncClient(proxies={'http://': 'http://x'})\n",
        encoding="utf-8",
    )
    _git(repo, "add", "requirements.txt", "client.py")
    _git(repo, "commit", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "requirements.txt").write_text("httpx==0.28.0\n", encoding="utf-8")
    _git(repo, "add", "requirements.txt")
    _git(repo, "commit", "-m", "bump httpx")
    head_sha = _git(repo, "rev-parse", "HEAD")

    # Client.__init__ is at L4 (old) / L5 (new); AsyncClient.__init__ is at L12 (old) / L14 (new).
    # Alphabetically AsyncClient sorts before Client in grouped finding.affected_symbols.
    old_init = "from ._client import AsyncClient, Client\n__all__ = ['AsyncClient', 'Client']\n"
    new_init = "from ._client import AsyncClient, Client\n__all__ = ['AsyncClient', 'Client']\n"
    old_client = (
        "# old _client\n"
        "\n"
        "class Client:\n"
        "    def __init__(self, proxy=None, proxies=None):\n"
        "        pass\n"
        "\n"
        "\n"
        "\n"
        "\n"
        "\n"
        "class AsyncClient:\n"
        "    def __init__(self, proxy=None, proxies=None):\n"
        "        pass\n"
    )
    new_client = (
        "# new _client\n"
        "# shifted line\n"
        "\n"
        "class Client:\n"
        "    def __init__(self, proxy=None):\n"
        "        pass\n"
        "\n"
        "\n"
        "\n"
        "\n"
        "\n"
        "\n"
        "class AsyncClient:\n"
        "    def __init__(self, proxy=None):\n"
        "        pass\n"
    )

    def _pypi_handler(request: httpx.Request) -> httpx.Response:
        ver = "0.27.0" if "0.27.0" in request.url.path else "0.28.0"
        return httpx.Response(
            200,
            json={
                "info": {
                    "name": "httpx",
                    "version": ver,
                    "requires_python": ">=3.8",
                    "requires_dist": [],
                    "project_urls": {"Source": "https://github.com/encode/httpx"},
                },
                "urls": [{"upload_time_iso_8601": "2024-01-01T00:00:00Z"}],
            },
            request=request,
        )

    file_table = {
        ("httpx/__init__.py", "0.27.0"): old_init,
        ("httpx/__init__.py", "0.28.0"): new_init,
        ("httpx/_client.py", "0.27.0"): old_client,
        ("httpx/_client.py", "0.28.0"): new_client,
    }

    def _gh_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        query = request.url.query.decode("ascii")
        if path == "/repos/encode/httpx/tags":
            return httpx.Response(
                200, json=[{"name": "0.28.0"}, {"name": "0.27.0"}], request=request
            )
        if path == "/repos/encode/httpx/compare/0.27.0...0.28.0":
            return httpx.Response(
                200,
                json={
                    "html_url": "https://github.com/encode/httpx/compare/0.27.0...0.28.0",
                    "total_commits": 1,
                    "commits": [],
                    "files": [
                        {"filename": "httpx/__init__.py", "status": "modified"},
                        {"filename": "httpx/_client.py", "status": "modified"},
                    ],
                },
                request=request,
            )
        prefix = "/repos/encode/httpx/contents/"
        if path.startswith(prefix):
            rel = path[len(prefix) :]
            ref = "0.27.0" if "ref=0.27.0" in query else "0.28.0"
            src = file_table.get((rel, ref))
            if src is not None:
                return httpx.Response(
                    200,
                    json={
                        "type": "file",
                        "encoding": "base64",
                        "content": _b64(src),
                        "html_url": f"https://github.com/encode/httpx/blob/{ref}/{rel}",
                    },
                    request=request,
                )
        return httpx.Response(404, json={"message": "not found"}, request=request)

    scan_proj = tmp_path / "matched_sym_scan_proj"
    scan_proj.mkdir()
    (scan_proj / "requirements.txt").write_text("httpx==0.27.0\n", encoding="utf-8")
    (scan_proj / "client.py").write_text(
        (repo / "client.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    pypi_http = httpx.AsyncClient(
        base_url="https://pypi.org", transport=httpx.MockTransport(_pypi_handler)
    )
    gh_http = httpx.AsyncClient(
        base_url="https://api.github.com", transport=httpx.MockTransport(_gh_handler)
    )
    async with pypi_http, gh_http:
        action_res = await run_action_on_repo(
            repo,
            base_sha=base_sha,
            head_sha=head_sha,
            use_cache=False,
            pypi_http_client=pypi_http,
            github_http_client=gh_http,
        )
        scan_res = await run_project_scan(
            scan_proj,
            to_specs=["httpx==0.28.0"],
            use_cache=False,
            pypi_http_client=pypi_http,
            github_http_client=gh_http,
        )

    client_old = "https://github.com/encode/httpx/blob/0.27.0/httpx/_client.py#L4"
    client_new = "https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py#L5"
    async_old = "https://github.com/encode/httpx/blob/0.27.0/httpx/_client.py#L12"
    async_new = "https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py#L14"

    # 1. Action PR comment: each hit line must cite its own matched symbol's old & new lines.
    comment = render_pr_comment(action_res)
    sync_line = next(line for line in comment.splitlines() if "client.py:4" in line)
    async_line = next(line for line in comment.splitlines() if "client.py:7" in line)
    assert client_old in sync_line and client_new in sync_line, sync_line
    assert async_old not in sync_line and async_new not in sync_line, sync_line
    assert async_old in async_line and async_new in async_line, async_line
    assert client_old not in async_line and client_new not in async_line, async_line

    # 2. CLI scan markdown output: same per-hit symbol accuracy.
    scan_md = render_scan_markdown(scan_res)
    md_sync = next(line for line in scan_md.splitlines() if "client.py:4" in line)
    md_async = next(line for line in scan_md.splitlines() if "client.py:7" in line)
    assert client_old in md_sync and client_new in md_sync, md_sync
    assert async_old not in md_sync and async_new not in md_sync, md_sync
    assert async_old in md_async and async_new in md_async, md_async
    assert client_old not in md_async and client_new not in md_async, md_async

    # 3. CLI scan text output: Source lines under each hit belong to that hit's symbol.
    scan_text = render_scan_text(scan_res)
    text_lines = scan_text.splitlines()
    sync_idx = next(i for i, line in enumerate(text_lines) if "client.py:4" in line)
    async_idx = next(i for i, line in enumerate(text_lines) if "client.py:7" in line)
    sync_block = "\n".join(text_lines[sync_idx:async_idx])
    async_block = "\n".join(text_lines[async_idx : async_idx + 6])
    assert client_old in sync_block and client_new in sync_block, sync_block
    assert async_old not in sync_block and async_new not in sync_block, sync_block
    assert async_old in async_block and async_new in async_block, async_block
    assert client_old not in async_block and client_new not in async_block, async_block
