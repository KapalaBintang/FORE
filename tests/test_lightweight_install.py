from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest

HEAVY_OR_OPTIONAL_BASE_DENYLIST = {
    "torch",
    "sentence-transformers",
    "psycopg",
    "fastapi",
    "uvicorn",
    "langgraph",
    "langgraph-checkpoint-postgres",
    "langchain-openai",
    "mcp",
    "langfuse",
    "pyyaml",
}


def _dep_name(spec: str) -> str:
    for sep in ("[", ">=", "<=", "==", "!=", "~=", ">", "<", ";", " "):
        if sep in spec:
            spec = spec.split(sep, 1)[0]
    return spec.strip().lower()


def test_pyproject_base_dependencies_exclude_heavy_packages() -> None:
    data = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    base_deps = {_dep_name(d) for d in data["project"]["dependencies"]}
    leaked = sorted(base_deps & HEAVY_OR_OPTIONAL_BASE_DENYLIST)
    assert leaked == [], f"Base dependencies must stay lightweight, found: {leaked}"

    extras = data["project"].get("optional-dependencies", {})
    for required_extra in ("db", "retrieval", "agent", "mcp", "server", "obs", "eval", "all"):
        assert required_extra in extras, f"Missing optional extra: {required_extra}"

    wheel_packages = data["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"]
    assert "app" in wheel_packages
    assert "evals" not in wheel_packages
    assert "tests" not in wheel_packages


def test_importing_cli_does_not_load_optional_packages() -> None:
    code = """
import sys
import app.cli
forbidden = [
    "torch",
    "sentence_transformers",
    "psycopg",
    "fastapi",
    "uvicorn",
    "langgraph",
    "langchain_openai",
    "langchain_core",
    "openai",
    "mcp",
    "langfuse",
    "evals",
    "yaml",
]
loaded = [m for m in forbidden if m in sys.modules]
assert not loaded, f"Eagerly loaded optional modules: {loaded}"
"""
    env = dict(os.environ)
    env["LANGFUSE_ENABLED"] = "false"
    res = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"


@pytest.mark.parametrize(
    ("blocked_roots", "cli_args", "expected_extra"),
    [
        (["fastapi", "uvicorn"], ["serve"], "server"),
        (["mcp"], ["mcp"], "mcp"),
        (["psycopg"], ["ingest", "httpx", "--from", "0.27.0", "--to", "0.28.0"], "db"),
        (["psycopg", "sentence_transformers", "torch"], ["index"], "db"),
        (["langchain_openai", "openai", "psycopg"], ["llm-check"], "agent"),
    ],
)
def test_cli_reports_missing_extra_when_optional_dependency_unavailable(
    blocked_roots: list[str],
    cli_args: list[str],
    expected_extra: str,
) -> None:
    code = f"""
import importlib.abc
import sys

BLOCKED = set({blocked_roots!r})

class _Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        root = fullname.split(".")[0]
        if root in BLOCKED:
            raise ModuleNotFoundError(f"No module named {{fullname!r}}", name=fullname)
        return None

sys.meta_path.insert(0, _Blocker())
from typer.testing import CliRunner
from app.cli import app

runner = CliRunner()
res = runner.invoke(app, {cli_args!r})
assert res.exit_code != 0, f"Expected failure, got {{res.exit_code}}: {{res.output}}"
out = (res.output or "").lower()
assert "{expected_extra}" in out, f"Missing '{expected_extra}' in: {{res.output}}"
assert 'repo-analyst[{expected_extra}]' in out, (
    f"Expected PyPI extra install hint in: {{res.output}}"
)
assert "not yet published" not in out, (
    f"Unexpected 'not yet published' wording in: {{res.output}}"
)
"""
    env = dict(os.environ)
    env["LANGFUSE_ENABLED"] = "false"
    res = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"


def test_base_core_imports_work_with_all_optional_dependencies_blocked() -> None:
    code = """
import importlib.abc
import sys

BLOCKED = {
    "torch",
    "sentence_transformers",
    "psycopg",
    "psycopg_pool",
    "fastapi",
    "uvicorn",
    "langgraph",
    "langchain_openai",
    "langchain_core",
    "openai",
    "mcp",
    "langfuse",
    "yaml",
    "evals",
}

class _Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname.split(".")[0] in BLOCKED:
            raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
        return None

sys.meta_path.insert(0, _Blocker())

from typer.testing import CliRunner
from app.cli import app
from app.db.repository import InMemoryIngestionStore
from app.impact.scan import scan_impact
from app.report.signals_only import build_signals_only_report
from app.signals.api_diff import diff_public_api
from app.signals.metadata_diff import diff_package_metadata

assert InMemoryIngestionStore() is not None
assert callable(scan_impact)
assert callable(build_signals_only_report)
assert callable(diff_public_api)
assert callable(diff_package_metadata)

runner = CliRunner()
res = runner.invoke(app, ["version"])
assert res.exit_code == 0, res.output
"""
    env = dict(os.environ)
    env["LANGFUSE_ENABLED"] = "false"
    res = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"


def test_built_wheel_excludes_evals_and_tests(tmp_path: Path) -> None:
    uv_bin = shutil.which("uv")
    if uv_bin is None:
        pytest.skip("uv executable not found on PATH")
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    res = subprocess.run(
        [uv_bin, "build", "--wheel", "--out-dir", str(dist_dir)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert res.returncode == 0, res.stderr
    wheels = list(dist_dir.glob("repo_analyst-*.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0]) as zf:
        names = zf.namelist()
    assert any(n.startswith("app/") for n in names)
    assert not any(n.startswith("evals/") for n in names)
    assert not any(n.startswith("tests/") for n in names)
    assert not any(n == ".env" or n.endswith("/.env") for n in names)


def test_mcp_live_and_snapshot_start_without_db_extra() -> None:
    code = """
import importlib.abc
import sys

BLOCKED = {"psycopg", "psycopg_pool", "torch", "sentence_transformers", "fastapi", "uvicorn"}

class _Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        root = fullname.split(".")[0]
        if root in BLOCKED:
            raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
        return None

sys.meta_path.insert(0, _Blocker())

import app.mcp_server.server as mcp_server_mod
from app.config import get_settings
from app.extras import MissingExtraError
from app.mcp_server.__main__ import main as mcp_main
from app.mcp_server.data_source import EvidenceDataSource

settings = get_settings()

# live and snapshot modes must construct cleanly without psycopg installed.
for mode in ("live", "snapshot"):
    ds = EvidenceDataSource.from_settings(settings, mode_override=mode)
    assert ds.mode == mode

# db mode must still require the db extra.
try:
    EvidenceDataSource.from_settings(settings, mode_override="db")
except MissingExtraError as exc:
    assert exc.extra == "db"
else:
    raise AssertionError("Expected MissingExtraError for mode='db' without psycopg")

# repo-analyst-mcp entrypoint must start cleanly in live mode.
started = []
mcp_server_mod.run_stdio_server = lambda srv: started.append(srv.name)
rc = mcp_main(["--data-source", "live"])
assert rc == 0, f"Expected exit 0, got {rc}"
assert started == ["repo-analyst"], f"Unexpected started servers: {started}"
"""
    env = dict(os.environ)
    env["LANGFUSE_ENABLED"] = "false"
    res = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
