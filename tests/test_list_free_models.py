import httpx
import respx

from scripts.list_free_models import (
    OPENROUTER_MODELS_URL,
    fetch_free_models,
    format_models_table,
)


@respx.mock
def test_fetch_free_models_filters_and_sorts_by_capabilities() -> None:
    respx.get(OPENROUTER_MODELS_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "openrouter/free",
                        "context_length": 200000,
                        "pricing": {"prompt": "0", "completion": "0"},
                        "supported_parameters": ["tools", "structured_outputs"],
                    },
                    {
                        "id": "paid/model",
                        "context_length": 128000,
                        "pricing": {"prompt": "0.000001", "completion": "0.000002"},
                        "supported_parameters": ["tools", "structured_outputs"],
                    },
                    {
                        "id": "demo/no-tools:free",
                        "context_length": 32768,
                        "pricing": {"prompt": "0", "completion": "0"},
                        "supported_parameters": ["temperature"],
                    },
                    {
                        "id": "demo/full-featured:free",
                        "context_length": 131072,
                        "pricing": {"prompt": "0", "completion": "0"},
                        "supported_parameters": ["tools", "structured_outputs"],
                    },
                ]
            },
        )
    )

    with httpx.Client(verify=False) as client:
        models = fetch_free_models(http_client=client)

    assert [m.id for m in models] == ["demo/full-featured:free", "demo/no-tools:free"]
    assert models[0].supports_tools is True
    assert models[0].supports_structured_output is True
    assert models[1].supports_tools is False
    assert models[1].supports_structured_output is False

    table = format_models_table(models)
    assert "demo/full-featured:free" in table
    assert "131,072" in table
    assert "MODEL ID" in table
