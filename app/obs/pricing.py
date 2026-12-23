from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class ModelPrice(BaseModel):
    """Reference pricing in USD per 1,000,000 tokens."""

    input_per_1m: float = Field(ge=0.0)
    output_per_1m: float = Field(ge=0.0)


class CostEstimate(BaseModel):
    actual_cost_usd: float = Field(ge=0.0)
    hypothetical_cost_usd: float = Field(ge=0.0)
    matched_price_key: str
    input_per_1m_usd: float = Field(ge=0.0)
    output_per_1m_usd: float = Field(ge=0.0)


# Configurable reference price table (USD per 1M tokens) used to compute hypothetical cost
# for ':free' models whose actual billed cost is $0.00.
DEFAULT_PRICE_TABLE: dict[str, ModelPrice] = {
    "default": ModelPrice(input_per_1m=0.50, output_per_1m=1.50),
    "nvidia/nemotron": ModelPrice(input_per_1m=0.60, output_per_1m=1.80),
    "meta-llama/llama-3.3-70b": ModelPrice(input_per_1m=0.40, output_per_1m=0.80),
    "meta-llama/llama-3.1-8b": ModelPrice(input_per_1m=0.05, output_per_1m=0.10),
    "google/gemma-3-27b": ModelPrice(input_per_1m=0.20, output_per_1m=0.60),
    "qwen/qwen": ModelPrice(input_per_1m=0.30, output_per_1m=0.90),
    "deepseek/deepseek": ModelPrice(input_per_1m=0.30, output_per_1m=1.00),
    "mistralai/mistral": ModelPrice(input_per_1m=0.25, output_per_1m=0.75),
}


def load_price_table(
    *,
    overrides_json: str | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> dict[str, ModelPrice]:
    """Merge optional JSON or dict price overrides onto DEFAULT_PRICE_TABLE."""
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
                "'input_per_1m' and 'output_per_1m'."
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
) -> tuple[str, ModelPrice]:
    table = price_table if price_table is not None else DEFAULT_PRICE_TABLE
    raw_lower = model.strip().lower()
    base = _normalize_model_key(model)

    if raw_lower in table:
        return raw_lower, table[raw_lower]
    if base in table:
        return base, table[base]

    # Longest prefix match (ignoring the fallback 'default' key).
    prefix_matches = [
        key
        for key in table
        if key != "default" and (base.startswith(key) or raw_lower.startswith(key))
    ]
    if prefix_matches:
        best = max(prefix_matches, key=len)
        return best, table[best]

    default_price = table.get("default") or DEFAULT_PRICE_TABLE["default"]
    return "default", default_price


def estimate_generation_cost(
    model: str,
    *,
    prompt_tokens: int,
    completion_tokens: int,
    price_table: Mapping[str, ModelPrice] | None = None,
) -> CostEstimate:
    """Compute actual cost ($0.00 on ':free' models) and hypothetical cost from price_table."""
    matched_key, price = resolve_model_price(model, price_table)
    in_toks = max(0, int(prompt_tokens))
    out_toks = max(0, int(completion_tokens))
    hypothetical = (in_toks * price.input_per_1m + out_toks * price.output_per_1m) / 1_000_000.0
    is_free = model.strip().lower().endswith(":free")
    actual = 0.0 if is_free else hypothetical
    return CostEstimate(
        actual_cost_usd=round(actual, 8),
        hypothetical_cost_usd=round(hypothetical, 8),
        matched_price_key=matched_key,
        input_per_1m_usd=price.input_per_1m,
        output_per_1m_usd=price.output_per_1m,
    )
