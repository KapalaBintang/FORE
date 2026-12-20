import hashlib
import json
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel

from app.db.llm_store import LLMStore
from app.llm.base import ChatMessage, LLMResponse
from app.llm.exceptions import CacheMissError

CacheMode = Literal["off", "readwrite", "replay"]


def build_cache_key(
    *,
    model: str,
    messages: Sequence[ChatMessage],
    tools: Sequence[dict[str, Any]] | None,
    response_schema: type[BaseModel] | None,
    temperature: float,
) -> str:
    payload = {
        "model": model,
        "messages": [msg.model_dump(mode="json", exclude_none=True) for msg in messages],
        "tools": list(tools) if tools else None,
        "schema": response_schema.model_json_schema() if response_schema is not None else None,
        "temperature": float(temperature),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class LLMResponseCache:
    def __init__(self, store: LLMStore, *, mode: CacheMode = "readwrite") -> None:
        self._store = store
        self.mode = mode

    def get(
        self,
        cache_key: str,
        *,
        response_schema: type[BaseModel] | None = None,
    ) -> LLMResponse | None:
        if self.mode == "off":
            return None

        payload = self._store.get_cached_response(cache_key)
        if payload is None:
            if self.mode == "replay":
                raise CacheMissError(f"LLM cache miss in replay mode for key {cache_key[:12]}.")
            return None

        response = LLMResponse.model_validate(payload)
        parsed = response.parsed
        if (
            response_schema is not None
            and parsed is not None
            and not isinstance(parsed, response_schema)
        ):
            parsed = response_schema.model_validate(parsed)

        return response.model_copy(
            update={
                "cache_hit": True,
                "latency": 0.0,
                "parsed": parsed,
            }
        )

    def put(self, cache_key: str, response: LLMResponse) -> None:
        if self.mode != "readwrite":
            return
        dumped = response.model_dump(mode="json")
        if isinstance(response.parsed, BaseModel):
            dumped["parsed"] = response.parsed.model_dump(mode="json")
        self._store.put_cached_response(cache_key, response.model, dumped)
