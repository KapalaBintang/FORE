from __future__ import annotations

import re
import shutil
import subprocess
import tarfile
import tomllib
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from app import __version__


def test_pyproject_has_complete_pypi_metadata() -> None:
    data = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]

    assert project["name"] == "repo-analyst"
    assert project["version"] == __version__
    assert len(project["description"].strip()) >= 20
    assert project["readme"] == "README.md"
    assert project.get("license") is not None
    assert project.get("authors") and project["authors"][0].get("name")
    assert len(project.get("keywords", [])) >= 5
    assert project["requires-python"] == ">=3.12"

    classifiers = project.get("classifiers", [])
    assert any("Python :: 3.12" in c for c in classifiers), classifiers
    assert any("Intended Audience :: Developers" in c for c in classifiers), classifiers

    urls = project.get("urls", {})
    for key in ("Homepage", "Repository", "Documentation", "Issues"):
        assert key in urls and urls[key].startswith("https://"), (
            f"Missing/invalid URL {key}: {urls}"
        )


def test_readme_is_pypi_ready_no_relative_links_no_mermaid_no_unreleased_wording() -> None:
    readme = Path("README.md").read_text(encoding="utf-8")

    # Mermaid blocks do not render on PyPI.
    assert "```mermaid" not in readme.lower()
    # Frozen PyPI description must not claim the package is not yet published.
    assert "not yet published" not in readme.lower()
    assert "pip install repo-analyst" in readme

    # Strip fenced code blocks, then assert all markdown links and HTML src/href are absolute URLs.
    stripped = re.sub(r"```.*?```", "", readme, flags=re.DOTALL)
    md_links = re.findall(r"!?\[[^\]]*\]\(([^)]+)\)", stripped)
    html_links = re.findall(r'(?:src|href)="([^"]+)"', stripped)
    for raw in [*md_links, *html_links]:
        target = raw.strip().split()[0]
        if target.startswith("#"):
            continue
        assert target.startswith(("https://", "http://")), (
            f"Relative link/image in README.md will break on PyPI: {target!r}"
        )


def test_sdist_and_wheel_contents_are_clean(tmp_path: Path) -> None:
    uv_bin = shutil.which("uv")
    if uv_bin is None:
        pytest.skip("uv executable not found on PATH")

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    build = subprocess.run(
        [uv_bin, "build", "--sdist", "--wheel", "--out-dir", str(dist_dir)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert build.returncode == 0, f"uv build failed:\n{build.stdout}\n{build.stderr}"

    sdists = list(dist_dir.glob("repo_analyst-*.tar.gz"))
    wheels = list(dist_dir.glob("repo_analyst-*.whl"))
    assert len(sdists) == 1
    assert len(wheels) == 1

    with tarfile.open(sdists[0], "r:gz") as tf:
        sdist_members = [m.name for m in tf.getmembers() if m.isfile()]
    with zipfile.ZipFile(wheels[0]) as zf:
        wheel_members = zf.namelist()

    forbidden_prefixes = ("evals/", "tests/", "web/", "docs/", "data/", ".cache/", "prompts/")
    for label, members in (("sdist", sdist_members), ("wheel", wheel_members)):
        for member in members:
            # Strip top-level sdist folder prefix `repo_analyst-<ver>/`
            rel = member.split("/", 1)[1] if label == "sdist" and "/" in member else member
            assert rel != ".env" and not rel.endswith("/.env"), f"{label} leaked .env: {member}"
            assert not any(rel.startswith(p) for p in forbidden_prefixes), (
                f"{label} included forbidden directory file: {member}"
            )
            assert not rel.endswith((".gif", ".png", ".jpg", ".jpeg", ".sqlite")), (
                f"{label} included large/binary asset: {member}"
            )

    assert any(m.endswith("/pyproject.toml") for m in sdist_members)
    assert any(m.endswith("/LICENSE") for m in sdist_members)
    assert any(m.endswith("/README.md") for m in sdist_members)
    assert any("/app/" in m for m in sdist_members)
    assert any(m.startswith("app/") for m in wheel_members)


def test_publish_workflow_uses_trusted_publishing_and_strict_guards() -> None:
    wf_path = Path(".github/workflows/publish.yml")
    assert wf_path.is_file(), "Missing .github/workflows/publish.yml"
    raw = wf_path.read_text(encoding="utf-8")
    data: dict[str, Any] = yaml.safe_load(raw)

    # Trigger: manual workflow_dispatch with testpypi/pypi choice.
    on_block = data.get("on", data.get(True))
    assert "workflow_dispatch" in on_block
    target_input = on_block["workflow_dispatch"]["inputs"]["target"]
    assert target_input["type"] == "choice"
    assert set(target_input["options"]) == {"testpypi", "pypi"}

    # No PyPI token or secret anywhere.
    assert "PYPI_API_TOKEN" not in raw
    assert "TWINE_PASSWORD" not in raw
    assert "secrets." not in raw

    jobs = data["jobs"]
    assert "build" in jobs
    build_job = jobs["build"]
    build_perms = build_job.get("permissions", {})
    assert build_perms.get("id-token") != "write", "build job must not have id-token: write"
    build_runs = "\n".join(str(s.get("run", "")) for s in build_job["steps"])
    assert "pytest" in build_runs
    assert "twine check" in build_runs
    assert "ref_type" in build_runs or "GITHUB_REF_TYPE" in build_runs

    # Separate publish jobs with protected environment per target and id-token: write only there.
    publish_jobs = [name for name in jobs if name != "build"]
    assert len(publish_jobs) >= 2
    seen_envs: set[str] = set()
    sha_re = re.compile(r"^pypa/gh-action-pypi-publish@[0-9a-f]{40}$")
    for name in publish_jobs:
        job = jobs[name]
        assert "build" in (job.get("needs") or [])
        assert job.get("permissions", {}).get("id-token") == "write"
        env_cfg = job.get("environment")
        env_name = env_cfg["name"] if isinstance(env_cfg, dict) else str(env_cfg)
        seen_envs.add(env_name)
        uses_list = [str(s.get("uses", "")) for s in job["steps"]]
        pypi_uses = [u for u in uses_list if u.startswith("pypa/gh-action-pypi-publish@")]
        assert pypi_uses, f"Job {name} must use pypa/gh-action-pypi-publish"
        for u in pypi_uses:
            assert sha_re.match(u), (
                f"pypa/gh-action-pypi-publish must be pinned to 40-char SHA: {u}"
            )

    assert seen_envs == {"testpypi", "pypi"}
