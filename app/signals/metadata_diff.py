from collections.abc import Sequence

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

from app.agent.evidence_store import StoredEvidence
from app.ingestion.models import PackageVersion
from app.mcp_server.models import make_evidence_id, make_snippet
from app.report.schema import Finding, Severity
from app.retrieval.urls import normalize_url
from app.signals.models import SignalBatch

DEFAULT_PYTHON_VERSIONS: tuple[str, ...] = (
    "3.7",
    "3.8",
    "3.9",
    "3.10",
    "3.11",
    "3.12",
    "3.13",
    "3.14",
    "3.15",
)

# Sample versions used to classify whether a dependency bound tightened or loosened.
_PROBE_VERSIONS: tuple[Version, ...] = tuple(
    Version(v)
    for v in (
        "0.1.0",
        "0.5.0",
        "0.9.0",
        "1.0.0",
        "1.5.0",
        "2.0.0",
        "2.5.0",
        "3.0.0",
        "4.0.0",
        "5.0.0",
        "10.0.0",
    )
)


def _is_optional_extra_requirement(req: Requirement) -> bool:
    if req.marker is None:
        return False
    return "extra" in str(req.marker).lower()


def _parse_base_requirements(
    requires_dist: Sequence[str],
) -> tuple[dict[str, list[Requirement]], list[str]]:
    """Parse base (non-extra) requirements keyed by canonicalized package name."""
    grouped: dict[str, list[Requirement]] = {}
    parse_notes: list[str] = []
    for raw in requires_dist:
        cleaned = raw.strip()
        if not cleaned:
            continue
        try:
            req = Requirement(cleaned)
        except InvalidRequirement:
            parse_notes.append(f"Skipped unparsable requires_dist entry: {cleaned!r}")
            continue
        if _is_optional_extra_requirement(req):
            continue
        key = canonicalize_name(req.name)
        grouped.setdefault(key, []).append(req)
    return grouped, parse_notes


def _combine_specifier(reqs: Sequence[Requirement]) -> SpecifierSet:
    combined = SpecifierSet()
    for req in reqs:
        combined &= req.specifier
    return combined


def _classify_specifier_change(old_spec: SpecifierSet, new_spec: SpecifierSet) -> str:
    """Classify whether new_spec tightened, loosened, or shifted old_spec."""
    if str(old_spec) == str(new_spec):
        return "unchanged"
    # Collect probe points plus all boundary versions mentioned in either specifier.
    probes: set[Version] = set(_PROBE_VERSIONS)
    for spec in (*old_spec, *new_spec):
        try:
            v = Version(spec.version.replace(".*", ".0"))
            probes.add(v)
        except Exception:
            continue

    old_allowed = {v for v in probes if v in old_spec}
    new_allowed = {v for v in probes if v in new_spec}
    if new_allowed == old_allowed:
        return "changed"
    if new_allowed < old_allowed:
        return "tightened"
    if new_allowed > old_allowed:
        return "loosened"
    return "changed"


def _make_signal_record(
    *,
    key: str,
    url: str,
    version_window: str,
    title: str,
    description: str,
) -> StoredEvidence:
    norm_url = normalize_url(url)
    ev_id = make_evidence_id(f"signal:{key}", norm_url, version_window)
    return StoredEvidence(
        evidence_id=ev_id,
        source_group="signals",
        source_type="signal",
        url=norm_url,
        title=title,
        snippet=make_snippet(description),
        full_text=description,
        untrusted=False,
        metadata={"signal_key": key},
    )


def diff_package_metadata(
    from_meta: PackageVersion | None,
    to_meta: PackageVersion | None,
    *,
    version_window: str,
    python_versions: Sequence[str] | None = None,
) -> SignalBatch:
    """Deterministically diff requires_python and requires_dist between two PyPI versions."""
    resolved_python_versions = (
        tuple(python_versions) if python_versions else DEFAULT_PYTHON_VERSIONS
    )
    if from_meta is None or to_meta is None:
        return SignalBatch(
            coverage_notes=[
                "Metadata diff skipped: PyPI metadata missing for one or both versions."
            ],
            complete=False,
        )

    package = to_meta.package
    pypi_json_url = normalize_url(f"https://pypi.org/pypi/{package}/{to_meta.version}/json")
    findings: list[Finding] = []
    evidence: list[StoredEvidence] = []
    notes: list[str] = []

    # 1. requires_python diff against configurable Python 3.x list.
    old_py_raw = (from_meta.requires_python or "").strip()
    new_py_raw = (to_meta.requires_python or "").strip()
    if old_py_raw != new_py_raw:
        try:
            old_py_spec = SpecifierSet(old_py_raw) if old_py_raw else SpecifierSet()
            new_py_spec = SpecifierSet(new_py_raw) if new_py_raw else SpecifierSet()
            dropped = [
                v for v in resolved_python_versions if (v in old_py_spec) and (v not in new_py_spec)
            ]
            added = [
                v for v in resolved_python_versions if (v not in old_py_spec) and (v in new_py_spec)
            ]
            if dropped:
                desc = (
                    f"Dropped Python support for {', '.join(dropped)} "
                    f"(requires_python changed from {old_py_raw or 'any'!r} to "
                    f"{new_py_raw or 'any'!r})."
                )
                ev = _make_signal_record(
                    key=f"python_dropped:{','.join(dropped)}",
                    url=pypi_json_url,
                    version_window=version_window,
                    title="requires_python diff",
                    description=desc,
                )
                evidence.append(ev)
                findings.append(
                    Finding(
                        id="SIG-PY-001",
                        category="python_support_dropped",
                        severity="high",
                        description=desc,
                        affected_symbols=[f"python:{v}" for v in dropped],
                        evidence=[ev.url],
                        evidence_ids=[ev.evidence_id],
                        confidence="high",
                        deterministic=True,
                        change_kind="python_dropped",
                    )
                )
            elif added:
                notes.append(
                    f"requires_python expanded to support Python {', '.join(added)} "
                    f"({old_py_raw or 'any'} -> {new_py_raw or 'any'})."
                )
        except InvalidSpecifier:
            notes.append(
                f"Could not parse requires_python specifiers ({old_py_raw!r} -> {new_py_raw!r})."
            )

    # 2. requires_dist diff (base requirements only; ignore optional extra-only changes).
    old_reqs, old_notes = _parse_base_requirements(from_meta.requires_dist)
    new_reqs, new_notes = _parse_base_requirements(to_meta.requires_dist)
    notes.extend(old_notes)
    notes.extend(new_notes)

    all_dep_names = sorted(set(old_reqs) | set(new_reqs))
    dep_idx = 1
    for dep_name in all_dep_names:
        in_old = dep_name in old_reqs
        in_new = dep_name in new_reqs

        if in_old and not in_new:
            old_spec_str = str(_combine_specifier(old_reqs[dep_name])) or "*"
            desc = f"Removed base dependency `{dep_name}` (previously `{dep_name}{old_spec_str}`)."
            severity: Severity = "medium"
            key = f"dep_removed:{dep_name}"
        elif in_new and not in_old:
            new_spec_str = str(_combine_specifier(new_reqs[dep_name])) or "*"
            desc = f"Added new base dependency `{dep_name}` (`{dep_name}{new_spec_str}`)."
            severity = "medium"
            key = f"dep_added:{dep_name}"
        else:
            old_spec = _combine_specifier(old_reqs[dep_name])
            new_spec = _combine_specifier(new_reqs[dep_name])
            change_kind = _classify_specifier_change(old_spec, new_spec)
            if change_kind == "unchanged":
                continue
            old_s = str(old_spec) or "*"
            new_s = str(new_spec) or "*"
            desc = f"Dependency `{dep_name}` version bound {change_kind}: `{old_s}` -> `{new_s}`."
            severity = "low" if change_kind == "loosened" else "medium"
            key = f"dep_{change_kind}:{dep_name}:{old_s}->{new_s}"

        ev = _make_signal_record(
            key=key,
            url=pypi_json_url,
            version_window=version_window,
            title=f"requires_dist diff: {dep_name}",
            description=desc,
        )
        evidence.append(ev)
        findings.append(
            Finding(
                id=f"SIG-DEP-{dep_idx:03d}",
                category="dependency_changed",
                severity=severity,
                description=desc,
                affected_symbols=[dep_name],
                evidence=[ev.url],
                evidence_ids=[ev.evidence_id],
                confidence="high",
                deterministic=True,
                change_kind=key.split(":", 1)[0],
            )
        )
        dep_idx += 1

    return SignalBatch(
        findings=findings,
        evidence=evidence,
        coverage_notes=notes,
        truncated=False,
        complete=True,
    )
