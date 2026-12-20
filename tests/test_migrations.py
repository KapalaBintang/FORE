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
    assert files[:2] == ["0001_enable_pgvector.sql", "0002_ingestion_schema.sql"]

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
