from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import date
from typing import Any

from pydantic import BaseModel, Field, field_validator

logger = logging.getLogger(__name__)


class ModelPrice(BaseModel):
    """Sourced reference pricing in USD per 1,000,000 tokens."""

    input_per_1m: float = Field(ge=0.0)
    output_per_1m: float = Field(ge=0.0)
    source: str = Field(min_length=1)
    as_of: date

    @field_validator("source", mode="before")
    @classmethod
    def _strip_source(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("price entry 'source' must be a non-empty string")
            return stripped
        return value


class CostEstimate(BaseModel):
    actual_cost_usd: float | None = Field(default=None, ge=0.0)
    hypothetical_cost_usd: float | None = Field(default=None, ge=0.0)
    matched_price_key: str | None = None
    input_per_1m_usd: float | None = Field(default=None, ge=0.0)
    output_per_1m_usd: float | None = Field(default=None, ge=0.0)
    price_source: str | None = None
    price_as_of: str | None = None


# Intentionally empty: unsourced hypothetical prices must not ship as defaults.
# Supply sourced entries (with `source` and `as_of`) via LANGFUSE_PRICING_JSON.
DEFAULT_PRICE_TABLE: dict[str, ModelPrice] = {}


def load_price_table(
    *,
    overrides_json: str | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> dict[str, ModelPrice]:
    """Load sourced price entries from LANGFUSE_PRICING_JSON or an explicit mapping."""
    table = dict(DEFAULT_PRICE_TABLE)

    raw_map: dict[str, Any] = {}
    if overrides_json and overrides_json.strip():
        try:
            parsed = json.loads(overrides_json)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid LANGFUSE_PRICING_JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("LANGFUSE_PRICING_JSON must be a JSON object mapping model -> prices.")
        raw_map.update(parsed)

    if overrides:
        raw_map.update(overrides)

    for key, entry in raw_map.items():
        cleaned_key = str(key).strip().lower()
        if not cleaned_key:
            continue
        if isinstance(entry, ModelPrice):
            table[cleaned_key] = entry
        elif isinstance(entry, Mapping):
            table[cleaned_key] = ModelPrice.model_validate(entry)
        else:
            raise ValueError(
                f"Invalid price entry for {key!r}: expected object with "
                "'input_per_1m', 'output_per_1m', 'source', and 'as_of'."
            )

    return table


def _normalize_model_key(model: str) -> str:
    cleaned = model.strip().lower()
    if cleaned.endswith(":free"):
        return cleaned[: -len(":free")]
    return cleaned


def resolve_model_price(
    model: str,
    price_table: Mapping[str, ModelPrice] | None = None,
) -> tuple[str, ModelPrice] | None:
    table = price_table if price_table is not None else DEFAULT_PRICE_TABLE
    if not table:
        return None
    raw_lower = model.strip().lower()
    base = _normalize_model_key(model)

    if raw_lower in table:
        return raw_lower, table[raw_lower]
    if base in table:
        return base, table[base]

    # Longest prefix match (ignoring an explicit 'default' key).
    prefix_matches = [
        key
        for key in table
        if key != "default" and (base.startswith(key) or raw_lower.startswith(key))
    ]
    if prefix_matches:
        best = max(prefix_matches, key=len)
        return best, table[best]

    default_price = table.get("default")
    if default_price is not None:
        return "default", default_price
    return None


def estimate_generation_cost(
    model: str,
    *,
    prompt_tokens: int,
    completion_tokens: int,
    price_table: Mapping[str, ModelPrice] | None = None,
) -> CostEstimate:
    """Compute actual cost ($0.00 on ':free') and hypothetical cost if a sourced price exists."""
    is_free = model.strip().lower().endswith(":free")
    resolved = resolve_model_price(model, price_table)
    if resolved is None:
        return CostEstimate(
            actual_cost_usd=0.0 if is_free else None,
            hypothetical_cost_usd=None,
            matched_price_key=None,
        )

    matched_key, price = resolved
    in_toks = max(0, int(prompt_tokens))
    out_toks = max(0, int(completion_tokens))
    hypothetical = (in_toks * price.input_per_1m + out_toks * price.output_per_1m) / 1_000_000.0
    actual = 0.0 if is_free else hypothetical
    return CostEstimate(
        actual_cost_usd=round(actual, 8),
        hypothetical_cost_usd=round(hypothetical, 8),
        matched_price_key=matched_key,
        input_per_1m_usd=price.input_per_1m,
        output_per_1m_usd=price.output_per_1m,
        price_source=price.source,
        price_as_of=price.as_of.isoformat(),
    )
