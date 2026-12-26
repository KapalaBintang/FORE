from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
AUTO_ROUTER_ID = "openrouter/free"


@dataclass(slots=True)
class FreeModelInfo:
    id: str
    context_length: int
    supports_tools: bool
    supports_structured_output: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "context_length": self.context_length,
            "supports_tools": self.supports_tools,
            "supports_structured_output": self.supports_structured_output,
        }


def _is_zero_price(raw: object) -> bool:
    if raw is None:
        return False
    try:
        return float(str(raw)) == 0.0
    except ValueError:
        return False


def is_free_model(entry: dict[str, Any]) -> bool:
    model_id = str(entry.get("id") or "").strip()
    if not model_id or model_id == AUTO_ROUTER_ID:
        return False
    pricing = entry.get("pricing")
    if not isinstance(pricing, dict):
        return False
    return _is_zero_price(pricing.get("prompt")) and _is_zero_price(pricing.get("completion"))


def extract_free_models(raw_models: Sequence[dict[str, Any]]) -> list[FreeModelInfo]:
    rows: list[FreeModelInfo] = []
    for entry in raw_models:
        if not is_free_model(entry):
            continue
        params = {str(p) for p in (entry.get("supported_parameters") or [])}
        context_length = int(entry.get("context_length") or 0)
        rows.append(
            FreeModelInfo(
                id=str(entry["id"]),
                context_length=context_length,
                supports_tools="tools" in params,
                supports_structured_output=(
                    "structured_outputs" in params or "response_format" in params
                ),
            )
        )
    rows.sort(
        key=lambda m: (
            not m.supports_tools,
            not m.supports_structured_output,
            -m.context_length,
            m.id,
        )
    )
    return rows


def fetch_free_models(http_client: httpx.Client | None = None) -> list[FreeModelInfo]:
    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=20.0)
    try:
        response = client.get(OPENROUTER_MODELS_URL)
        response.raise_for_status()
        payload = response.json()
        raw_models = payload.get("data") or []
        return extract_free_models(raw_models)
    finally:
        if owns_client:
            client.close()


class FreeModelsCache:
    """In-memory TTL cache for OpenRouter free models with stale fallback on upstream error."""

    def __init__(
        self,
        *,
        ttl_seconds: int = 900,
        fetcher: Callable[[], list[FreeModelInfo]] | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_seconds = max(1, ttl_seconds)
        self._fetcher = fetcher or fetch_free_models
        self._clock = clock_fn
        self._lock = threading.Lock()
        self._cached: list[FreeModelInfo] | None = None
        self._fetched_at: float = 0.0

    def get(self, *, force_refresh: bool = False) -> tuple[list[FreeModelInfo], bool, bool]:
        """Return (models, cache_hit, stale)."""
        with self._lock:
            now = self._clock()
            if (
                not force_refresh
                and self._cached is not None
                and (now - self._fetched_at) < self._ttl_seconds
            ):
                return list(self._cached), True, False

        try:
            fresh = list(self._fetcher())
        except Exception:
            with self._lock:
                if self._cached is not None:
                    return list(self._cached), True, True
            raise

        with self._lock:
            self._cached = fresh
            self._fetched_at = self._clock()
            return list(fresh), False, False
