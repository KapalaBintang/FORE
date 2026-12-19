from pathlib import Path

MIGRATION_PATH = Path("db/migrations/0001_enable_pgvector.sql")


def test_pgvector_migration_exists_and_enables_extension() -> None:
    assert MIGRATION_PATH.is_file()
    sql = MIGRATION_PATH.read_text(encoding="utf-8")
    assert "CREATE EXTENSION IF NOT EXISTS vector;" in sql
