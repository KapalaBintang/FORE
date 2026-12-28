from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Protocol

from app.extras import require_psycopg


@dataclass(slots=True)
class LLMUsageRecord:
    utc_date: date
    model: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: float
    cache_hit: bool
    success: bool = True
    error_type: str | None = None

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class LLMStore(Protocol):
    def get_daily_count(self, utc_date: date) -> int: ...
    def increment_daily_count(self, utc_date: date, delta: int = 1) -> int: ...
    def get_cached_response(self, cache_key: str) -> dict[str, Any] | None: ...
    def put_cached_response(
        self,
        cache_key: str,
        model: str,
        payload: dict[str, Any],
    ) -> None: ...
    def record_usage(self, record: LLMUsageRecord) -> None: ...


class InMemoryLLMStore:
    def __init__(self) -> None:
        self.daily_counts: dict[date, int] = {}
        self.cache: dict[str, dict[str, Any]] = {}
        self.usage_records: list[LLMUsageRecord] = []

    def get_daily_count(self, utc_date: date) -> int:
        return self.daily_counts.get(utc_date, 0)

    def increment_daily_count(self, utc_date: date, delta: int = 1) -> int:
        updated = self.daily_counts.get(utc_date, 0) + delta
        self.daily_counts[utc_date] = updated
        return updated

    def get_cached_response(self, cache_key: str) -> dict[str, Any] | None:
        entry = self.cache.get(cache_key)
        return dict(entry) if entry is not None else None

    def put_cached_response(
        self,
        cache_key: str,
        model: str,
        payload: dict[str, Any],
    ) -> None:
        _ = model
        self.cache[cache_key] = dict(payload)

    def record_usage(self, record: LLMUsageRecord) -> None:
        self.usage_records.append(record)


class PostgresLLMStore:
    def __init__(self, database_url: str) -> None:
        self._psycopg, _, self._dict_row, self._jsonb = require_psycopg("Postgres LLM store")
        self._database_url = database_url

    def _connect(self) -> Any:
        return self._psycopg.connect(self._database_url, row_factory=self._dict_row)

    def get_daily_count(self, utc_date: date) -> int:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT request_count FROM llm_daily_quota WHERE utc_date = %s",
                (utc_date,),
            )
            row = cur.fetchone()
        return int(row["request_count"]) if row is not None else 0

    def increment_daily_count(self, utc_date: date, delta: int = 1) -> int:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO llm_daily_quota (utc_date, request_count, updated_at)
                VALUES (%s, %s, now())
                ON CONFLICT (utc_date) DO UPDATE SET
                    request_count = llm_daily_quota.request_count + EXCLUDED.request_count,
                    updated_at = now()
                RETURNING request_count
                """,
                (utc_date, delta),
            )
            row = cur.fetchone()
            conn.commit()
        return int(row["request_count"]) if row is not None else delta

    def get_cached_response(self, cache_key: str) -> dict[str, Any] | None:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT response_json FROM llm_cache WHERE cache_key = %s",
                (cache_key,),
            )
            row = cur.fetchone()
        if row is None:
            return None
        payload = row["response_json"]
        return dict(payload) if isinstance(payload, dict) else None

    def put_cached_response(
        self,
        cache_key: str,
        model: str,
        payload: dict[str, Any],
    ) -> None:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO llm_cache (cache_key, model, response_json, created_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (cache_key) DO UPDATE SET
                    model = EXCLUDED.model,
                    response_json = EXCLUDED.response_json,
                    created_at = EXCLUDED.created_at
                """,
                (cache_key, model, self._jsonb(payload), datetime.now(UTC)),
            )
            conn.commit()

    def record_usage(self, record: LLMUsageRecord) -> None:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO llm_usage (
                    utc_date, model, prompt_tokens, completion_tokens, total_tokens,
                    latency_ms, cache_hit, success, error_type
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    record.utc_date,
                    record.model,
                    record.prompt_tokens,
                    record.completion_tokens,
                    record.total_tokens,
                    record.latency_ms,
                    record.cache_hit,
                    record.success,
                    record.error_type,
                ),
            )
            conn.commit()
