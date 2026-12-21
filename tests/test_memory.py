from datetime import UTC, datetime, timedelta

import pytest

from app.ingestion.models import PackageVersion
from app.ingestion.repo_resolver import resolve_github_repo_cached
from app.memory.policy import (
    MemoryWriteError,
    PackageRepoCacheEntry,
    SessionProjectProfile,
    make_repo_cache_entry,
    validate_long_term_write,
    validate_session_write,
)
from app.memory.store import InMemoryMemoryStore


def test_long_term_write_policy_accepts_verified_mapping_and_rejects_forbidden_writes() -> None:
    now = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
    valid = make_repo_cache_entry(
        package="HTTPX",
        repo_owner="encode",
        repo_name="httpx",
        source="project_urls",
        ttl_days=30,
        now=now,
    )
    assert valid.package == "httpx"
    assert valid.unverified_context is True
    assert valid.citable_as_evidence is False

    # Rejects non-PackageRepoCacheEntry objects (e.g. session profile, dict, source code).
    with pytest.raises(MemoryWriteError):
        validate_long_term_write(SessionProjectProfile(session_id="s1", python_version="3.12"))
    with pytest.raises(MemoryWriteError):
        validate_long_term_write({"verdict": "high"})

    # Rejects unverified override source in long-term memory.
    with pytest.raises(MemoryWriteError, match="verified PyPI source"):
        validate_long_term_write(
            PackageRepoCacheEntry(
                package="httpx",
                repo_owner="encode",
                repo_name="httpx",
                repo_url="https://github.com/encode/httpx",
                source="override",
                last_verified_at=now,
                expires_at=now + timedelta(days=10),
            )
        )

    # Rejects non-canonical or non-GitHub URLs.
    with pytest.raises(MemoryWriteError, match="canonical GitHub URL"):
        validate_long_term_write(
            PackageRepoCacheEntry(
                package="httpx",
                repo_owner="encode",
                repo_name="httpx",
                repo_url="https://evil.example.com/encode/httpx",
                source="project_urls",
                last_verified_at=now,
                expires_at=now + timedelta(days=10),
            )
        )

    # Rejects non-positive expiry window.
    with pytest.raises(MemoryWriteError, match="expires_at"):
        validate_long_term_write(
            PackageRepoCacheEntry(
                package="httpx",
                repo_owner="encode",
                repo_name="httpx",
                repo_url="https://github.com/encode/httpx",
                source="project_urls",
                last_verified_at=now,
                expires_at=now,
            )
        )


def test_session_profile_write_policy_and_clear_at_session_end() -> None:
    store = InMemoryMemoryStore()

    with store.session_scope("sess-42") as sid:
        saved = store.put_session_profile(
            SessionProjectProfile(
                session_id=sid,
                python_version="3.12.4",
                pinned_packages={"HTTPX": "==0.27.0", "pydantic": ">=2.8,<3"},
            )
        )
        assert saved.pinned_packages == {"httpx": "==0.27.0", "pydantic": ">=2.8,<3"}

        ctx = store.read_session_context(sid)
        assert ctx is not None
        assert ctx.unverified_context is True
        assert ctx.citable_as_evidence is False
        assert "never cite" in ctx.label

    # Cleared automatically at session end.
    assert store.get_session_profile("sess-42") is None

    # Rejects secrets and user source code in session memory.
    with pytest.raises(MemoryWriteError):
        validate_session_write(
            SessionProjectProfile(
                session_id="sess-bad",
                python_version="3.12",
                pinned_packages={"httpx": "sk-or-secret-token-123"},
            )
        )
    with pytest.raises(MemoryWriteError):
        validate_session_write(
            SessionProjectProfile(
                session_id="sess-bad",
                python_version="def leak():\n    pass",
            )
        )


def test_repo_resolver_uses_cache_and_reverifies_when_expired() -> None:
    store = InMemoryMemoryStore()
    t0 = datetime(2026, 3, 1, 0, 0, tzinfo=UTC)

    pkg_v1 = PackageVersion(
        package="demo-pkg",
        version="1.0.0",
        project_urls={"Source": "https://github.com/old-org/demo-pkg"},
        pypi_url="https://pypi.org/project/demo-pkg/1.0.0/",
    )
    # 1. First call misses cache -> verifies from PyPI and populates cache.
    first = resolve_github_repo_cached(pkg_v1, cache=store, ttl_days=7, now=t0)
    assert first.owner == "old-org"
    assert first.source == "project_urls"

    ctx = store.read_repo_context("demo-pkg", now=t0 + timedelta(days=1))
    assert ctx is not None
    assert ctx.unverified_context is True
    assert ctx.citable_as_evidence is False

    # 2. Within TTL, returns cached mapping even if package_version metadata differs.
    pkg_moved = PackageVersion(
        package="demo-pkg",
        version="2.0.0",
        project_urls={"Source": "https://github.com/new-org/demo-pkg"},
        pypi_url="https://pypi.org/project/demo-pkg/2.0.0/",
    )
    cached_ref = resolve_github_repo_cached(
        pkg_moved,
        cache=store,
        ttl_days=7,
        now=t0 + timedelta(days=3),
    )
    assert cached_ref.owner == "old-org"
    assert cached_ref.source == "cache"

    # 3. After expiry, re-verifies from PyPI metadata and refreshes the cache.
    t_expired = t0 + timedelta(days=8)
    refreshed = resolve_github_repo_cached(
        pkg_moved,
        cache=store,
        ttl_days=7,
        now=t_expired,
    )
    assert refreshed.owner == "new-org"
    assert refreshed.source == "project_urls"
    stored_after = store.get_repo_cache("demo-pkg", now=t_expired + timedelta(days=1))
    assert stored_after is not None
    assert stored_after.repo_owner == "new-org"
    assert stored_after.last_verified_at == t_expired

    # 4. Ad-hoc --repo override bypasses and never overwrites the long-term cache.
    override_ref = resolve_github_repo_cached(
        pkg_moved,
        cache=store,
        repo_override="fork-org/demo-fork",
        now=t_expired + timedelta(days=1),
    )
    assert override_ref.owner == "fork-org"
    assert override_ref.source == "override"
    still_verified = store.get_repo_cache("demo-pkg", now=t_expired + timedelta(days=1))
    assert still_verified is not None
    assert still_verified.repo_owner == "new-org"
