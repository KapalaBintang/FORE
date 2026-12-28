import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from app.impact.models import DependencyMatch


def _extract_pinned_version(specifier: SpecifierSet) -> str | None:
    exact_versions: list[str] = []
    for spec in specifier:
        if spec.operator in ("==", "===") and not spec.version.endswith(".*"):
            exact_versions.append(spec.version)
    if len(exact_versions) == 1 and len(list(specifier)) == 1:
        return exact_versions[0]
    return None


def _strip_inline_comment(line: str) -> str:
    # Requirements comments start at '#' preceded by whitespace (or at column 0).
    for idx, ch in enumerate(line):
        if ch == "#" and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx].strip()
    return line.strip()


def parse_requirements_txt_text(text: str) -> dict[str, Requirement]:
    """Parse requirements.txt-style lines via packaging without following external includes."""
    text = text.lstrip("\ufeff")
    parsed: dict[str, Requirement] = {}
    logical_lines: list[str] = []
    buffer = ""

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.endswith("\\"):
            buffer += stripped[:-1].strip() + " "
            continue
        logical_lines.append((buffer + stripped).strip())
        buffer = ""
    if buffer.strip():
        logical_lines.append(buffer.strip())

    for line in logical_lines:
        clean = _strip_inline_comment(line)
        if not clean:
            continue
        # Skip pip flags/options (-r, -c, -e, --index-url, etc.) safely.
        if clean.startswith("-"):
            continue
        # Strip trailing hash options (--hash=...) that pip-compile adds.
        if " --" in clean:
            clean = clean.split(" --", 1)[0].strip()
        try:
            req = Requirement(clean)
        except InvalidRequirement:
            continue
        key = canonicalize_name(req.name)
        if key not in parsed:
            parsed[key] = req

    return parsed


def _poetry_spec_to_pep440(raw_spec: Any) -> str:
    """Convert simple Poetry version constraints (^, ~, exact, PEP 440) to a SpecifierSet string."""
    if isinstance(raw_spec, Mapping):
        raw_spec = raw_spec.get("version", "")
    if not isinstance(raw_spec, str):
        return ""
    spec = raw_spec.strip()
    if not spec or spec == "*":
        return ""
    if spec.startswith(("==", "!=", ">=", "<=", ">", "<", "~=")):
        return spec
    if spec.startswith("^"):
        ver_str = spec[1:].strip()
        parts = [int(p) for p in ver_str.split(".") if p.isdigit()]
        if not parts:
            return ""
        if parts[0] > 0:
            upper = f"{parts[0] + 1}.0.0"
        elif len(parts) > 1 and parts[1] > 0:
            upper = f"0.{parts[1] + 1}.0"
        elif len(parts) > 2:
            upper = f"0.0.{parts[2] + 1}"
        else:
            upper = "1.0.0"
        return f">={ver_str},<{upper}"
    if spec.startswith("~"):
        ver_str = spec[1:].strip()
        parts = [int(p) for p in ver_str.split(".") if p.isdigit()]
        if len(parts) >= 2:
            return f">={ver_str},<{parts[0]}.{parts[1] + 1}.0"
        if len(parts) == 1:
            return f">={ver_str},<{parts[0] + 1}.0.0"
        return ""
    try:
        Version(spec)
        return f"=={spec}"
    except InvalidVersion:
        return ""


def parse_pyproject_toml_text(text: str) -> dict[str, Requirement]:
    """Parse PEP 621 dependencies, optional-dependencies, dependency-groups, and Poetry deps."""
    try:
        data = tomllib.loads(text.lstrip("\ufeff"))
    except tomllib.TOMLDecodeError:
        return {}

    raw_specs: list[str] = []
    project = data.get("project")
    if isinstance(project, Mapping):
        deps = project.get("dependencies")
        if isinstance(deps, list):
            raw_specs.extend(item for item in deps if isinstance(item, str))
        opt = project.get("optional-dependencies")
        if isinstance(opt, Mapping):
            for group_deps in opt.values():
                if isinstance(group_deps, list):
                    raw_specs.extend(item for item in group_deps if isinstance(item, str))

    dep_groups = data.get("dependency-groups")
    if isinstance(dep_groups, Mapping):
        for group_deps in dep_groups.values():
            if isinstance(group_deps, list):
                raw_specs.extend(item for item in group_deps if isinstance(item, str))

    parsed: dict[str, Requirement] = {}
    for raw in raw_specs:
        try:
            req = Requirement(raw)
        except InvalidRequirement:
            continue
        key = canonicalize_name(req.name)
        if key not in parsed:
            parsed[key] = req

    # Best-effort support for [tool.poetry.dependencies].
    tool = data.get("tool")
    poetry = tool.get("poetry") if isinstance(tool, Mapping) else None
    poetry_deps = poetry.get("dependencies") if isinstance(poetry, Mapping) else None
    if isinstance(poetry_deps, Mapping):
        for name, spec_val in poetry_deps.items():
            if not isinstance(name, str) or name.lower() == "python":
                continue
            key = canonicalize_name(name)
            if key in parsed:
                continue
            pep_spec = _poetry_spec_to_pep440(spec_val)
            try:
                parsed[key] = Requirement(f"{name}{pep_spec}")
            except InvalidRequirement:
                continue

    return parsed


def check_target_dependency(
    requirements: Mapping[str, Requirement],
    *,
    package: str,
    to_version: str,
    source_file: str | None = None,
) -> DependencyMatch:
    """Check whether package is a direct dependency and whether its range allows to_version."""
    canonical = canonicalize_name(package)
    req = requirements.get(canonical)
    if req is None:
        return DependencyMatch(
            package=canonical,
            direct=False,
            source_file=source_file,
        )

    spec_str = str(req.specifier) or None
    pinned = _extract_pinned_version(req.specifier)
    extras = sorted(req.extras)
    allowed: bool | None = None
    warning: str | None = None

    if spec_str:
        try:
            target_ver = Version(to_version)
            spec_set = SpecifierSet(spec_str)
            allowed = target_ver in spec_set
            if not allowed:
                warning = (
                    f"Specified constraint '{canonical}{spec_str}' does not include "
                    f"target version '{to_version}'."
                )
        except (InvalidVersion, InvalidSpecifier):
            allowed = None

    return DependencyMatch(
        package=canonical,
        direct=True,
        specifier=spec_str,
        pinned_version=pinned,
        extras=extras,
        source_file=source_file,
        target_version_allowed=allowed,
        range_warning=warning,
    )


def parse_requirements_file(path: Path) -> dict[str, Requirement]:
    """Read and parse a single requirements.txt or pyproject.toml file."""
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    if path.name.lower() == "pyproject.toml":
        return parse_pyproject_toml_text(text)
    return parse_requirements_txt_text(text)


def extract_python_version_from_pyproject(text: str) -> str | None:
    """Extract requires-python from pyproject.toml if present."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None
    project = data.get("project")
    if isinstance(project, Mapping):
        req_py = project.get("requires-python")
        if isinstance(req_py, str) and req_py.strip():
            return req_py.strip()
    return None
