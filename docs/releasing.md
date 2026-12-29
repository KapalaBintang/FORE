# Releasing `repo-analyst` to TestPyPI and PyPI

This repository publishes `repo-analyst` using **PyPI Trusted Publishing (OIDC)** through `.github/workflows/publish.yml`. No PyPI API tokens or secrets are stored in GitHub.

> **Important:** A version uploaded to PyPI (or TestPyPI) can **never** be reused or re-uploaded, even if you delete the release. If a published version needs a fix, bump `version` in both `pyproject.toml` and `app/__init__.py` and cut a new `vX.Y.Z` tag.

---

## 1. One-time manual setup

Complete these three one-time configurations before your first release.

### A. TestPyPI — Add a Pending Publisher

1. Sign in to [TestPyPI](https://test.pypi.org/) (note: TestPyPI uses a separate account from PyPI) and enable 2FA.
2. Open **Your Account -> Publishing** (`https://test.pypi.org/manage/account/publishing/`).
3. Under **Add a new pending publisher**, fill in these exact fields:
   - **PyPI Project Name:** `repo-analyst`
   - **Owner:** `KapalaBintang`
   - **Repository name:** `FORE`
   - **Workflow name:** `publish.yml`
   - **Environment name:** `testpypi`
4. Click **Add**.

### B. PyPI — Add a Pending Publisher

1. Sign in to [PyPI](https://pypi.org/) and enable 2FA.
2. Open **Your Account -> Publishing** (`https://pypi.org/manage/account/publishing/`).
3. Under **Add a new pending publisher**, fill in these exact fields:
   - **PyPI Project Name:** `repo-analyst`
   - **Owner:** `KapalaBintang`
   - **Repository name:** `FORE`
   - **Workflow name:** `publish.yml`
   - **Environment name:** `pypi`
4. Click **Add**.

### C. GitHub — Create Protected Environments

1. Open `https://github.com/KapalaBintang/FORE/settings/environments`.
2. Create an environment named **`testpypi`**:
   - Under **Deployment branches and tags**, choose **Selected branches and tags** and add tag rule `v*`.
   - Optionally add yourself as a **Required reviewer**.
3. Create an environment named **`pypi`**:
   - Enable **Required reviewers** and add yourself so every production PyPI upload requires explicit approval.
   - Under **Deployment branches and tags**, choose **Selected branches and tags** and add tag rule `v*`.

---

## 2. Cutting a release and publishing to TestPyPI

1. Ensure the release PR (including `pyproject.toml` and `app/__init__.py` set to the target version, e.g. `0.13.0`, and `uv.lock` up to date) is merged into `main` and CI is green.
2. Create and push the matching tag from `main`:

   ```bash
   git checkout main
   git pull origin main
   git tag v0.13.0
   git push origin v0.13.0
   ```

3. Open **GitHub -> Actions -> Publish to PyPI -> Run workflow**:
   - **Use workflow from:** click **Tags** and select **`v0.13.0`** (the workflow refuses to run from a branch or mismatched tag).
   - **target:** `testpypi`.
   - Click **Run workflow**.
4. Wait for the `build` job (tag check, ruff, pytest, `uv build`, `twine check --strict`) and `publish-testpypi` job to succeed.

---

## 3. Verify the TestPyPI install in a clean virtual environment

Run these commands from an empty temporary directory outside this repository (so `.env` is not loaded and local `app/` cannot be shadowed).

### PowerShell (Windows)

```powershell
$tmp = Join-Path $env:TEMP "verify-testpypi-0.13.0"
New-Item -ItemType Directory -Force -Path $tmp | Out-Null
Push-Location $tmp
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install `
  --index-url https://test.pypi.org/simple/ `
  --extra-index-url https://pypi.org/simple/ `
  "repo-analyst==0.13.0"

.\.venv\Scripts\repo-analyst.exe version
.\.venv\Scripts\repo-analyst.exe quickcheck iniconfig 1.1.1 2.0.0
Pop-Location
```

### Bash (macOS / Linux)

```bash
tmp=$(mktemp -d)
cd "$tmp"
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install \
  --index-url https://test.pypi.org/simple/ \
  --extra-index-url https://pypi.org/simple/ \
  "repo-analyst==0.13.0"

.venv/bin/repo-analyst version
.venv/bin/repo-analyst quickcheck iniconfig 1.1.1 2.0.0
```

Also open `https://test.pypi.org/project/repo-analyst/0.13.0/` in your browser and confirm:
- The README renders cleanly (logo, hero screenshot, web UI GIF, links, ASCII flow diagram, tables).
- Metadata (description, license, authors, classifiers, project URLs, `Requires: Python >=3.12`) looks right.
- Download files show only `repo_analyst-0.13.0-py3-none-any.whl` and `repo_analyst-0.13.0.tar.gz`.

---

## 4. Publish to production PyPI

Only after the TestPyPI install and page rendering look good:

1. Open **GitHub -> Actions -> Publish to PyPI -> Run workflow**:
   - **Use workflow from:** select Tag **`v0.13.0`**.
   - **target:** `pypi`.
   - Click **Run workflow**.
2. Approve the **`pypi`** environment deployment review when prompted.
3. Verify the live PyPI page (`https://pypi.org/project/repo-analyst/0.13.0/`) and install in a fresh clean venv:

   ```bash
   python -m venv /tmp/verify-pypi
   /tmp/verify-pypi/bin/pip install "repo-analyst==0.13.0"
   /tmp/verify-pypi/bin/repo-analyst version
   /tmp/verify-pypi/bin/repo-analyst quickcheck iniconfig 1.1.1 2.0.0
   ```
