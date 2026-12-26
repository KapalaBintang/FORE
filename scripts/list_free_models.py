from collections.abc import Sequence

from app.llm.models import (
    AUTO_ROUTER_ID,
    OPENROUTER_MODELS_URL,
    FreeModelInfo,
    extract_free_models,
    fetch_free_models,
    is_free_model,
)

__all__ = [
    "AUTO_ROUTER_ID",
    "OPENROUTER_MODELS_URL",
    "FreeModelInfo",
    "extract_free_models",
    "fetch_free_models",
    "format_models_table",
    "is_free_model",
    "main",
]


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
