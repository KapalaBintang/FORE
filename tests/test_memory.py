from datetime import UTC, datetime, timedelta
from pathlib import Path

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


@pytest.mark.asyncio
async def test_live_resolve_uses_repo_cache_while_snapshot_mode_never_touches_it(
    tmp_path: Path,
) -> None:
    from app.config import Settings
    from app.db.repository import InMemoryIngestionStore
    from app.ingestion.models import RepoRef, SyncState
    from app.ingestion.snapshot import export_snapshot_with_stats
    from app.mcp_server.data_source import EvidenceDataSource
    from app.memory.store import PostgresMemoryStore

    class _SpyMemoryStore(InMemoryMemoryStore):
        def __init__(self) -> None:
            super().__init__()
            self.get_calls: list[str] = []
            self.put_calls: list[str] = []

        def get_repo_cache(self, package: str, *, now: datetime | None = None):  # type: ignore[override]
            self.get_calls.append(package)
            return super().get_repo_cache(package, now=now)

        def put_repo_cache(self, entry: PackageRepoCacheEntry) -> PackageRepoCacheEntry:
            self.put_calls.append(entry.package)
            return super().put_repo_cache(entry)

    class _FakePyPI:
        async def __aenter__(self) -> "_FakePyPI":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def fetch_version_pair(
            self, pkg: str, v_from: str, v_to: str
        ) -> tuple[PackageVersion, PackageVersion]:
            v1 = PackageVersion(
                package=pkg,
                version=v_from,
                project_urls={"Source": "https://github.com/encode/httpx"},
                pypi_url=f"https://pypi.org/project/{pkg}/{v_from}/",
            )
            v2 = PackageVersion(
                package=pkg,
                version=v_to,
                project_urls={"Source": "https://github.com/encode/httpx"},
                pypi_url=f"https://pypi.org/project/{pkg}/{v_to}/",
            )
            return v1, v2

    class _FakeGitHub:
        async def __aenter__(self) -> "_FakeGitHub":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def list_tags(
            self, owner: str, repo: str, *, max_tags: int = 500
        ) -> tuple[list[str], bool]:
            return ["0.27.0", "0.28.0"], False

        async def list_releases(
            self, owner: str, repo: str, *, max_releases: int = 200, use_etag: bool = False
        ):
            from app.ingestion.github_client import ListFetchResult

            return ListFetchResult(items=[], truncated=False)

    # 1. Live mode uses resolve_github_repo_cached (populates on miss, hits on second call).
    live_spy = _SpyMemoryStore()
    live_ds = EvidenceDataSource(
        mode="live",
        memory_store=live_spy,
        pypi_client_factory=_FakePyPI,  # type: ignore[arg-type]
        github_client_factory=_FakeGitHub,  # type: ignore[arg-type]
    )
    first = await live_ds.resolve_package("httpx", "0.27.0", "0.28.0")
    assert first.repo is not None
    assert first.repo.source == "project_urls"
    assert live_spy.get_calls == ["httpx"]
    assert live_spy.put_calls == ["httpx"]

    second = await live_ds.resolve_package("httpx", "0.27.0", "0.28.0")
    assert second.repo is not None
    assert second.repo.source == "cache"
    assert live_spy.get_calls == ["httpx", "httpx"]
    assert live_spy.put_calls == ["httpx"]

    # 2. Snapshot/eval mode NEVER touches memory_store even if one is passed.
    ing_store = InMemoryIngestionStore()
    window = "0.27.0..0.28.0"
    ing_store.upsert_package(
        "httpx",
        RepoRef(
            owner="encode",
            name="httpx",
            source="project_urls",
            url="https://github.com/encode/httpx",
        ),
    )
    ing_store.upsert_sync_state(
        SyncState(
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            version_window=window,
            repo_owner="encode",
            repo_name="httpx",
            from_tag="0.27.0",
            to_tag="0.28.0",
            from_tag_confidence="high",
            to_tag_confidence="high",
            status="complete",
            synced_at=datetime(2026, 3, 1, tzinfo=UTC),
        )
    )
    snap_dir = tmp_path / "snap"
    export_snapshot_with_stats(ing_store, "httpx", "0.27.0", "0.28.0", snap_dir)

    snap_spy = _SpyMemoryStore()
    snap_ds = EvidenceDataSource(mode="snapshot", snapshot_dir=snap_dir, memory_store=snap_spy)
    snap_res = await snap_ds.resolve_package("httpx", "0.27.0", "0.28.0")
    assert snap_res.source_mode_used == "snapshot"
    assert snap_spy.get_calls == []
    assert snap_spy.put_calls == []

    # 3. from_settings wires PostgresMemoryStore only for live / live-fallback, never snapshot.
    s = Settings(_env_file=None)
    ds_snap = EvidenceDataSource.from_settings(
        s, mode_override="snapshot", snapshot_dir_override=snap_dir
    )
    assert ds_snap._memory_store is None
    ds_live = EvidenceDataSource.from_settings(s, mode_override="live")
    assert isinstance(ds_live._memory_store, PostgresMemoryStore)
