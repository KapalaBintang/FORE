import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Protocol

from packaging.utils import canonicalize_name

from app.extras import require_psycopg
from app.memory.policy import (
    MemoryContext,
    PackageRepoCacheEntry,
    SessionProjectProfile,
    validate_long_term_write,
    validate_session_write,
)


class MemoryStore(Protocol):
    def get_repo_cache(
        self,
        package: str,
        *,
        now: datetime | None = None,
    ) -> PackageRepoCacheEntry | None: ...

    def get_repo_cache_raw(self, package: str) -> PackageRepoCacheEntry | None: ...

    def put_repo_cache(self, entry: PackageRepoCacheEntry) -> PackageRepoCacheEntry: ...

    def get_session_profile(self, session_id: str) -> SessionProjectProfile | None: ...

    def put_session_profile(self, profile: SessionProjectProfile) -> SessionProjectProfile: ...

    def clear_session_profile(self, session_id: str) -> bool: ...

    def read_repo_context(
        self,
        package: str,
        *,
        now: datetime | None = None,
    ) -> MemoryContext | None: ...

    def read_session_context(self, session_id: str) -> MemoryContext | None: ...


class InMemoryMemoryStore:
    """In-memory MemoryStore enforcing the exact same write policy as PostgresMemoryStore."""

    def __init__(self) -> None:
        self._repo_cache: dict[str, PackageRepoCacheEntry] = {}
        self._sessions: dict[str, SessionProjectProfile] = {}

    def get_repo_cache_raw(self, package: str) -> PackageRepoCacheEntry | None:
        return self._repo_cache.get(canonicalize_name(package))

    def get_repo_cache(
        self,
        package: str,
        *,
        now: datetime | None = None,
    ) -> PackageRepoCacheEntry | None:
        entry = self.get_repo_cache_raw(package)
        if entry is None or entry.is_expired(now=now):
            return None
        return entry

    def put_repo_cache(self, entry: PackageRepoCacheEntry) -> PackageRepoCacheEntry:
        validated = validate_long_term_write(entry)
        self._repo_cache[validated.package] = validated
        return validated

    def get_session_profile(self, session_id: str) -> SessionProjectProfile | None:
        return self._sessions.get(session_id.strip())

    def put_session_profile(self, profile: SessionProjectProfile) -> SessionProjectProfile:
        validated = validate_session_write(profile)
        self._sessions[validated.session_id] = validated
        return validated

    def clear_session_profile(self, session_id: str) -> bool:
        return self._sessions.pop(session_id.strip(), None) is not None

    def read_repo_context(
        self,
        package: str,
        *,
        now: datetime | None = None,
    ) -> MemoryContext | None:
        entry = self.get_repo_cache(package, now=now)
        if entry is None:
            return None
        return MemoryContext(scope="long_term", repo_cache=entry)

    def read_session_context(self, session_id: str) -> MemoryContext | None:
        profile = self.get_session_profile(session_id)
        if profile is None:
            return None
        return MemoryContext(scope="session", session_profile=profile)

    @contextmanager
    def session_scope(self, session_id: str) -> Iterator[str]:
        try:
            yield session_id
        finally:
            self.clear_session_profile(session_id)


class PostgresMemoryStore:
    """Synchronous psycopg MemoryStore backed by migration 0007 tables."""

    def __init__(self, database_url: str) -> None:
        self._psycopg, _, _, self._jsonb = require_psycopg("Postgres memory store")
        self._database_url = database_url

    def get_repo_cache_raw(self, package: str) -> PackageRepoCacheEntry | None:
        pkg = canonicalize_name(package)
        with self._psycopg.connect(self._database_url) as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT package, repo_owner, repo_name, repo_url, source,
                       last_verified_at, expires_at
                FROM package_repo_cache
                WHERE package = %s
                """,
                (pkg,),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return PackageRepoCacheEntry(
            package=row[0],
            repo_owner=row[1],
            repo_name=row[2],
            repo_url=row[3],
            source=row[4],
            last_verified_at=row[5],
            expires_at=row[6],
        )

    def get_repo_cache(
        self,
        package: str,
        *,
        now: datetime | None = None,
    ) -> PackageRepoCacheEntry | None:
        entry = self.get_repo_cache_raw(package)
        if entry is None or entry.is_expired(now=now):
            return None
        return entry

    def put_repo_cache(self, entry: PackageRepoCacheEntry) -> PackageRepoCacheEntry:
        validated = validate_long_term_write(entry)
        with self._psycopg.connect(self._database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO package_repo_cache (
                        package, repo_owner, repo_name, repo_url, source,
                        last_verified_at, expires_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (package) DO UPDATE SET
                        repo_owner = EXCLUDED.repo_owner,
                        repo_name = EXCLUDED.repo_name,
                        repo_url = EXCLUDED.repo_url,
                        source = EXCLUDED.source,
                        last_verified_at = EXCLUDED.last_verified_at,
                        expires_at = EXCLUDED.expires_at
                    """,
                    (
                        validated.package,
                        validated.repo_owner,
                        validated.repo_name,
                        validated.repo_url,
                        validated.source,
                        validated.last_verified_at,
                        validated.expires_at,
                    ),
                )
            conn.commit()
        return validated

    def get_session_profile(self, session_id: str) -> SessionProjectProfile | None:
        with self._psycopg.connect(self._database_url) as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT session_id, python_version, pinned_packages
                FROM session_project_profiles
                WHERE session_id = %s
                """,
                (session_id.strip(),),
            )
            row = cur.fetchone()
        if row is None:
            return None
        raw_pins = row[2]
        if isinstance(raw_pins, str):
            raw_pins = json.loads(raw_pins)
        return SessionProjectProfile(
            session_id=row[0],
            python_version=row[1],
            pinned_packages=dict(raw_pins or {}),
        )

    def put_session_profile(self, profile: SessionProjectProfile) -> SessionProjectProfile:
        validated = validate_session_write(profile)
        now = datetime.now(UTC)
        with self._psycopg.connect(self._database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO session_project_profiles (
                        session_id, python_version, pinned_packages, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (session_id) DO UPDATE SET
                        python_version = EXCLUDED.python_version,
                        pinned_packages = EXCLUDED.pinned_packages,
                        updated_at = EXCLUDED.updated_at
                    """,
                    (
                        validated.session_id,
                        validated.python_version,
                        self._jsonb(validated.pinned_packages),
                        now,
                        now,
                    ),
                )
            conn.commit()
        return validated

    def clear_session_profile(self, session_id: str) -> bool:
        with self._psycopg.connect(self._database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM session_project_profiles WHERE session_id = %s",
                    (session_id.strip(),),
                )
                deleted = cur.rowcount > 0
            conn.commit()
        return deleted

    def read_repo_context(
        self,
        package: str,
        *,
        now: datetime | None = None,
    ) -> MemoryContext | None:
        entry = self.get_repo_cache(package, now=now)
        if entry is None:
            return None
        return MemoryContext(scope="long_term", repo_cache=entry)

    def read_session_context(self, session_id: str) -> MemoryContext | None:
        profile = self.get_session_profile(session_id)
        if profile is None:
            return None
        return MemoryContext(scope="session", session_profile=profile)

    @contextmanager
    def session_scope(self, session_id: str) -> Iterator[str]:
        try:
            yield session_id
        finally:
            self.clear_session_profile(session_id)
