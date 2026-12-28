import os
import shutil
import socket
import subprocess
import sys
import sysconfig
import time
import zipfile
from pathlib import Path

import httpx
import pytest


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _venv_script(venv_dir: Path, name: str) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / f"{name}.exe"
    return venv_dir / "bin" / name


def test_wheel_builds_cleanly_and_runs_entry_points_in_clean_venv(tmp_path: Path) -> None:
    uv_bin = shutil.which("uv")
    if uv_bin is None:
        pytest.skip("uv executable not found on PATH")

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    build = subprocess.run(
        [uv_bin, "build", "--wheel", "--out-dir", str(dist_dir)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert build.returncode == 0, f"uv build failed:\n{build.stdout}\n{build.stderr}"

    wheels = list(dist_dir.glob("repo_analyst-*.whl"))
    assert len(wheels) == 1
    wheel_path = wheels[0]

    # Verify wheel contains app + evals and excludes secrets/results/ci_smoke.
    with zipfile.ZipFile(wheel_path) as zf:
        names = zf.namelist()
    assert any(n.startswith("app/") for n in names)
    assert any(n.startswith("evals/") for n in names)
    assert not any(n == ".env" or n.endswith("/.env") for n in names)
    assert not any(n.startswith("evals/results/") for n in names)
    assert not any(n.startswith("evals/ci_smoke/") for n in names)

    # Install the wheel into an isolated clean venv and invoke console entry points.
    clean_venv = tmp_path / "clean-venv"
    mkvenv = subprocess.run(
        [uv_bin, "venv", str(clean_venv), "--python", sys.executable],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert mkvenv.returncode == 0, f"uv venv failed:\n{mkvenv.stdout}\n{mkvenv.stderr}"

    install = subprocess.run(
        [
            uv_bin,
            "pip",
            "install",
            "--python",
            str(_venv_script(clean_venv, "python")),
            "--no-deps",
            str(wheel_path),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert install.returncode == 0, f"uv pip install failed:\n{install.stdout}\n{install.stderr}"

    # Reuse installed third-party site-packages via a .pth file (so .pth-registered paths like
    # Windows pywin32/pywintypes work) while running the freshly installed wheel's console scripts.
    clean_site = (
        clean_venv / "Lib" / "site-packages"
        if os.name == "nt"
        else next((clean_venv / "lib").glob("python*/site-packages"))
    )
    host_site = Path(sysconfig.get_paths()["purelib"])
    pth_lines = [str(host_site)]
    for sub in ("win32", "win32/lib", "pywin32_system32"):
        candidate = host_site / sub
        if candidate.is_dir():
            pth_lines.append(str(candidate))
    (clean_site / "zz_host_deps.pth").write_text("\n".join(pth_lines) + "\n", encoding="utf-8")

    env = dict(os.environ)
    env["LANGFUSE_ENABLED"] = "false"

    cli_bin = _venv_script(clean_venv, "repo-analyst")
    mcp_bin = _venv_script(clean_venv, "repo-analyst-mcp")
    assert cli_bin.is_file(), f"Missing console script: {cli_bin}"
    assert mcp_bin.is_file(), f"Missing console script: {mcp_bin}"

    help_res = subprocess.run(
        [str(cli_bin), "--help"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert help_res.returncode == 0, help_res.stderr
    assert "serve" in help_res.stdout
    assert "mcp" in help_res.stdout

    mcp_help = subprocess.run(
        [str(mcp_bin), "--help"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert mcp_help.returncode == 0, mcp_help.stderr
    assert "--data-source" in mcp_help.stdout


def test_serve_command_answers_healthz_and_serves_spa_in_self_host_mode(tmp_path: Path) -> None:
    dist_dir = tmp_path / "web_dist"
    dist_dir.mkdir()
    (dist_dir / "index.html").write_text(
        '<!doctype html><html><body><div id="root">ok</div></body></html>',
        encoding="utf-8",
    )

    port = _free_loopback_port()
    cli_exe = _venv_script(Path(sys.executable).parent.parent, "repo-analyst")
    cmd = (
        [str(cli_exe)]
        if cli_exe.is_file()
        else [sys.executable, "-c", "from app.cli import app; app()"]
    )
    cmd.extend(
        [
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--self-host",
            "--web-dist",
            str(dist_dir),
        ]
    )

    env = dict(os.environ)
    env["LANGFUSE_ENABLED"] = "false"
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        base_url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 20.0
        health_resp: httpx.Response | None = None
        with httpx.Client(trust_env=False) as http:
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    out, err = proc.communicate(timeout=5)
                    raise AssertionError(f"serve exited early ({proc.returncode}):\n{out}\n{err}")
                try:
                    health_resp = http.get(f"{base_url}/healthz", timeout=1.0)
                    if health_resp.status_code == 200:
                        break
                except httpx.HTTPError:
                    time.sleep(0.25)

            assert health_resp is not None and health_resp.status_code == 200
            hjson = health_resp.json()
            assert hjson["status"] == "ok"
            assert hjson["mode"] == "self-host"

            root_resp = http.get(f"{base_url}/", timeout=2.0)
            assert root_resp.status_code == 200
            assert '<div id="root">ok</div>' in root_resp.text
            assert "script-src 'self'" in root_resp.headers.get("content-security-policy", "")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_serve_refuses_non_loopback_host_in_self_host_mode_without_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uvicorn
    from typer.testing import CliRunner

    from app.cli import app

    started = False

    def _fake_run(*_args: object, **_kwargs: object) -> None:
        nonlocal started
        started = True

    monkeypatch.setattr(uvicorn, "run", _fake_run)
    runner = CliRunner()
    result = runner.invoke(app, ["serve", "--host", "0.0.0.0", "--self-host"])
    assert not started, "uvicorn.run must not be called for non-loopback self-host without opt-in"
    assert result.exit_code != 0
    combined = (result.stdout or "") + (getattr(result, "stderr", "") or "")
    assert "allow-non-loopback" in combined.lower() or "loopback" in combined.lower()


def test_serve_allows_non_loopback_with_explicit_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn
    from typer.testing import CliRunner

    from app.cli import app

    called: dict[str, object] = {}

    def _fake_run(asgi_app: object, *, host: str, port: int, log_level: str) -> None:
        called["host"] = host
        called["port"] = port
        called["self_host"] = asgi_app.state.settings.self_host  # type: ignore[attr-defined]

    monkeypatch.setattr(uvicorn, "run", _fake_run)
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["serve", "--host", "0.0.0.0", "--self-host", "--allow-non-loopback"],
    )
    assert result.exit_code == 0, result.output
    assert called == {"host": "0.0.0.0", "port": 8000, "self_host": True}


def test_serve_allows_non_loopback_when_no_self_host(monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn
    from typer.testing import CliRunner

    from app.cli import app

    called: dict[str, object] = {}

    def _fake_run(asgi_app: object, *, host: str, port: int, log_level: str) -> None:
        called["host"] = host
        called["self_host"] = asgi_app.state.settings.self_host  # type: ignore[attr-defined]

    monkeypatch.setattr(uvicorn, "run", _fake_run)
    runner = CliRunner()
    result = runner.invoke(app, ["serve", "--host", "0.0.0.0", "--no-self-host"])
    assert result.exit_code == 0, result.output
    assert called == {"host": "0.0.0.0", "self_host": False}


def test_self_host_no_key_request_never_uses_server_openrouter_key_with_custom_base_url() -> None:
    from fastapi.testclient import TestClient

    from app.api.main import create_app
    from app.config import Settings

    cfg = Settings(
        self_host=True,
        openrouter_api_key="sk-or-server-secret-never-send",
        langfuse_enabled=False,
    )
    observed: dict[str, object] = {}

    async def _fake_runner(req: object, creds: object, emit: object) -> object:
        observed["llm_api_key"] = getattr(creds, "llm_api_key", None)
        observed["llm_base_url"] = getattr(creds, "llm_base_url", None)
        raise RuntimeError("stop-after-capture")

    api_app = create_app(settings=cfg, job_runner=_fake_runner)
    with TestClient(api_app) as client:
        resp = client.post(
            "/v1/reports",
            json={"package": "httpx", "from_version": "0.27.0", "to_version": "0.28.0"},
            headers={"X-LLM-Base-Url": "https://attacker.example/v1"},
        )
        assert resp.status_code == 202, resp.text
        body = resp.json()
        assert body["mode"] == "signals-only"
        # Wait briefly for worker to invoke _fake_runner
        deadline = time.monotonic() + 3.0
        while "llm_api_key" not in observed and time.monotonic() < deadline:
            time.sleep(0.05)
        assert observed.get("llm_api_key") is None
