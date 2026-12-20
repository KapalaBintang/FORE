from pathlib import Path

from app.db.migrations import list_migration_files

MIGRATION_DIR = Path("db/migrations")


def test_pgvector_migration_exists_and_enables_extension() -> None:
    path = MIGRATION_DIR / "0001_enable_pgvector.sql"
    assert path.is_file()
    sql = path.read_text(encoding="utf-8")
    assert "CREATE EXTENSION IF NOT EXISTS vector;" in sql


def test_ingestion_schema_migration_defines_required_tables() -> None:
    files = [p.name for p in list_migration_files(MIGRATION_DIR)]
    assert files[:6] == [
        "0001_enable_pgvector.sql",
        "0002_ingestion_schema.sql",
        "0003_llm_tables.sql",
        "0004_chunks_table.sql",
        "0005_chunk_index_token_guard.sql",
        "0006_named_indexes_and_fts.sql",
    ]

    sql = (MIGRATION_DIR / "0002_ingestion_schema.sql").read_text(encoding="utf-8")
    for table in (
        "packages",
        "versions",
        "releases",
        "changelog_sections",
        "compare_results",
        "pull_requests",
        "issues",
        "sync_state",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
    assert sql.count("version_window TEXT NOT NULL") >= 7


def test_llm_tables_migration_defines_quota_cache_and_usage() -> None:
    sql = (MIGRATION_DIR / "0003_llm_tables.sql").read_text(encoding="utf-8")
    for table in ("llm_daily_quota", "llm_cache", "llm_usage"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql


def test_chunks_table_migration_defines_hnsw_cosine_index() -> None:
    sql = (MIGRATION_DIR / "0004_chunks_table.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS chunk_indexes" in sql
    assert "CREATE TABLE IF NOT EXISTS chunks" in sql
    assert "USING hnsw" in sql
    assert "vector_cosine_ops" in sql


def test_named_indexes_and_fts_migration_uses_simple_config_and_gin() -> None:
    sql = (MIGRATION_DIR / "0006_named_indexes_and_fts.sql").read_text(encoding="utf-8")
    assert "to_tsvector('simple'" in sql
    assert "USING gin (fts_vector)" in sql
    assert "PRIMARY KEY (index_name, chunk_id)" in sql
