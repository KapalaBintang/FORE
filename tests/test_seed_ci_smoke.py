import json
import uuid
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
from psycopg import sql

import scripts.seed_ci_smoke as seed_mod
from app.config import Settings
from app.db.chunk_store import InMemoryChunkStore
from app.db.llm_store import InMemoryLLMStore
from app.db.repository import InMemoryIngestionStore
from app.retrieval.embedder import HashEmbedder


def _base_postgres_url_or_skip() -> str:
    url = Settings().database_url
    try:
        with psycopg.connect(url, connect_timeout=2):
            return url
    except psycopg.OperationalError:
        pytest.skip("Postgres is not reachable at DATABASE_URL")


def _replace_db_name(database_url: str, db_name: str) -> str:
    parsed = urlparse(database_url)
    return urlunparse(parsed._replace(path=f"/{db_name}"))


def test_seed_ci_smoke_uses_current_index_service_api_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ing_store = InMemoryIngestionStore()
    chunk_store = InMemoryChunkStore()
    llm_store = InMemoryLLMStore()
    migrated_urls: list[str] = []

    monkeypatch.setenv("DATABASE_URL", "postgresql://unused:unused@127.0.0.1:5432/empty_test")
    monkeypatch.setattr(seed_mod, "run_migrations", lambda url: migrated_urls.append(url) or [])
    monkeypatch.setattr(seed_mod, "PostgresIngestionStore", lambda _url: ing_store)
    monkeypatch.setattr(seed_mod, "PostgresChunkStore", lambda _url: chunk_store)
    monkeypatch.setattr(seed_mod, "PostgresLLMStore", lambda _url: llm_store)
    monkeypatch.setattr(
        seed_mod,
        "SentenceTransformerEmbedder",
        lambda model_name: HashEmbedder(dimension=16),
    )

    seed_mod.seed_ci_smoke(seed_mod.DEFAULT_SMOKE_DIR)

    assert len(migrated_urls) == 1
    assert "httpx" in ing_store.packages
    assert ("httpx", "0.27.0..0.28.0") in ing_store.sync_states
    assert chunk_store.count_chunks(index_name="default") > 0
    expected_cache_lines = [
        line
        for line in (seed_mod.DEFAULT_SMOKE_DIR / "llm_cache.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert len(llm_store.cache) == len(expected_cache_lines)


def test_seed_ci_smoke_against_isolated_empty_postgres_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_url = _base_postgres_url_or_skip()
    temp_db = f"repo_analyst_smoke_test_{uuid.uuid4().hex[:10]}"
    temp_url = _replace_db_name(base_url, temp_db)

    with psycopg.connect(base_url, autocommit=True) as admin_conn:
        admin_conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(temp_db)))

    try:
        monkeypatch.setenv("DATABASE_URL", temp_url)
        monkeypatch.setattr(
            seed_mod,
            "SentenceTransformerEmbedder",
            lambda model_name: HashEmbedder(dimension=384),
        )
        seed_mod.seed_ci_smoke(seed_mod.DEFAULT_SMOKE_DIR)
        seed_mod.seed_ci_smoke(seed_mod.DEFAULT_SMOKE_DIR)

        expected_cache_count = sum(
            1
            for line in (Path("evals/ci_smoke/llm_cache.jsonl"))
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip() and json.loads(line)
        )

        with psycopg.connect(temp_url) as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM packages WHERE name = 'httpx'")
            assert cur.fetchone()[0] == 1
            cur.execute(
                "SELECT COUNT(*) FROM sync_state "
                "WHERE package = 'httpx' AND version_window = '0.27.0..0.28.0'"
            )
            assert cur.fetchone()[0] == 1
            cur.execute(
                "SELECT COUNT(*) FROM chunks "
                "WHERE package = 'httpx' AND version_window = '0.27.0..0.28.0'"
            )
            assert cur.fetchone()[0] > 0
            cur.execute("SELECT COUNT(*) FROM llm_cache")
            assert cur.fetchone()[0] == expected_cache_count
    finally:
        with psycopg.connect(base_url, autocommit=True) as admin_conn:
            admin_conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (temp_db,),
            )
            admin_conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(temp_db))
            )
