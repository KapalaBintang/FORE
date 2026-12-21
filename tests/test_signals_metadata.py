from app.ingestion.models import PackageVersion
from app.signals.metadata_diff import diff_package_metadata


def _meta(
    version: str,
    *,
    requires_python: str | None = None,
    requires_dist: list[str] | None = None,
) -> PackageVersion:
    return PackageVersion(
        package="httpx",
        version=version,
        requires_python=requires_python,
        requires_dist=requires_dist or [],
        pypi_url=f"https://pypi.org/project/httpx/{version}/",
    )


def test_metadata_diff_detects_python_drop_dep_changes_and_ignores_extra_only_changes() -> None:
    v_from = _meta(
        "0.27.0",
        requires_python=">=3.8",
        requires_dist=[
            "anyio>=3.0,<5.0",
            "certifi",
            "httpcore==1.*",
            "sniffio>=1.0",
            'h2>=3,<5; extra == "http2"',
            "not a valid %%% requirement",
        ],
    )
    v_to = _meta(
        "0.28.0",
        requires_python=">=3.9",
        requires_dist=[
            "anyio>=4.0,<5.0",  # tightened
            "certifi",  # unchanged
            "httpcore>=1.0,<3.0",  # loosened
            "idna>=3.0",  # added
            # sniffio removed
            'h2>=4,<5; extra == "http2"',  # extra-only change -> ignored
            'socksio==1.*; extra == "socks"',  # extra-only addition -> ignored
        ],
    )

    batch = diff_package_metadata(v_from, v_to, version_window="0.27.0..0.28.0")
    assert batch.complete is True
    assert len(batch.findings) == len(batch.evidence)
    assert all(f.deterministic is True for f in batch.findings)
    assert all(ev.source_type == "signal" for ev in batch.evidence)

    # Python 3.8 dropped
    py_findings = [f for f in batch.findings if f.category == "python_support_dropped"]
    assert len(py_findings) == 1
    assert py_findings[0].severity == "high"
    assert "3.8" in py_findings[0].description
    assert "python:3.8" in py_findings[0].affected_symbols

    # Base dependency changes only; optional extra-only changes (h2/socksio) are ignored.
    dep_findings = {
        f.affected_symbols[0]: f for f in batch.findings if f.category == "dependency_changed"
    }
    assert set(dep_findings) == {"anyio", "httpcore", "idna", "sniffio"}
    assert "tightened" in dep_findings["anyio"].description
    assert dep_findings["anyio"].severity == "medium"
    assert "loosened" in dep_findings["httpcore"].description
    assert dep_findings["httpcore"].severity == "low"
    assert "Added" in dep_findings["idna"].description
    assert "Removed" in dep_findings["sniffio"].description
    assert any("unparsable" in note for note in batch.coverage_notes)

    # Determinism: running twice produces identical IDs, order, and descriptions.
    batch2 = diff_package_metadata(v_from, v_to, version_window="0.27.0..0.28.0")
    assert batch.model_dump() == batch2.model_dump()
