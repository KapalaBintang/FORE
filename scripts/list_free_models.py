from collections.abc import Sequence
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


def format_models_table(models: Sequence[FreeModelInfo]) -> str:
    if not models:
        return "No free models found."

    id_width = max(len("MODEL ID"), *(len(m.id) for m in models))
    ctx_width = max(len("CONTEXT"), *(len(f"{m.context_length:,}") for m in models))
    header = (
        f"{'MODEL ID':<{id_width}}  {'CONTEXT':>{ctx_width}}  {'TOOLS':<5}  {'STRUCTURED OUTPUT'}"
    )
    divider = "-" * len(header)
    lines = [header, divider]
    for model in models:
        tools_flag = "yes" if model.supports_tools else "no"
        structured_flag = "yes" if model.supports_structured_output else "no"
        lines.append(
            f"{model.id:<{id_width}}  "
            f"{model.context_length:>{ctx_width},}  "
            f"{tools_flag:<5}  "
            f"{structured_flag}"
        )
    lines.append("")
    lines.append(
        "Note: 'openrouter/free' auto-router is excluded. Pin an explicit ':free' model in .env."
    )
    return "\n".join(lines)


def main() -> None:
    models = fetch_free_models()
    print(format_models_table(models))


if __name__ == "__main__":
    main()
