import json

import pytest
from pydantic import ValidationError

from app.obs.pricing import (
    DEFAULT_PRICE_TABLE,
    ModelPrice,
    estimate_generation_cost,
    load_price_table,
)
from app.obs.tracing import InMemoryTraceBackend, ReportTracer


def test_default_price_table_is_empty_and_hypothetical_cost_is_none_for_free_model() -> None:
    assert DEFAULT_PRICE_TABLE == {}

    est = estimate_generation_cost(
        "nvidia/nemotron-3-ultra-550b-a55b:free",
        prompt_tokens=10_000,
        completion_tokens=2_000,
    )
    assert est.actual_cost_usd == 0.0
    assert est.hypothetical_cost_usd is None
    assert est.matched_price_key is None


def test_load_price_table_rejects_entries_missing_source_or_as_of() -> None:
    missing_both = json.dumps({"demo/model": {"input_per_1m": 0.5, "output_per_1m": 1.0}})
    with pytest.raises((ValueError, ValidationError)):
        load_price_table(overrides_json=missing_both)

    missing_as_of = json.dumps(
        {
            "demo/model": {
                "input_per_1m": 0.5,
                "output_per_1m": 1.0,
                "source": "https://openrouter.ai/models/demo/model",
            }
        }
    )
    with pytest.raises((ValueError, ValidationError)):
        load_price_table(overrides_json=missing_as_of)

    missing_source = json.dumps(
        {
            "demo/model": {
                "input_per_1m": 0.5,
                "output_per_1m": 1.0,
                "as_of": "2026-12-23",
            }
        }
    )
    with pytest.raises((ValueError, ValidationError)):
        load_price_table(overrides_json=missing_source)

    bad_date = json.dumps(
        {
            "demo/model": {
                "input_per_1m": 0.5,
                "output_per_1m": 1.0,
                "source": "https://openrouter.ai/models/demo/model",
                "as_of": "not-a-date",
            }
        }
    )
    with pytest.raises((ValueError, ValidationError)):
        load_price_table(overrides_json=bad_date)


def test_load_price_table_accepts_sourced_entries_and_computes_hypothetical_cost() -> None:
    raw = json.dumps(
        {
            "demo/model": {
                "input_per_1m": 1.0,
                "output_per_1m": 2.0,
                "source": "https://openrouter.ai/models/demo/model",
                "as_of": "2026-12-23",
            }
        }
    )
    table = load_price_table(overrides_json=raw)
    assert isinstance(table["demo/model"], ModelPrice)

    est = estimate_generation_cost(
        "demo/model:free",
        prompt_tokens=100_000,
        completion_tokens=50_000,
        price_table=table,
    )
    assert est.actual_cost_usd == 0.0
    assert est.hypothetical_cost_usd == pytest.approx(0.20, rel=1e-6)
    assert est.price_source == "https://openrouter.ai/models/demo/model"
    assert est.price_as_of == "2026-12-23"


def test_tracer_records_unknown_hypothetical_cost_when_no_price_configured() -> None:
    backend = InMemoryTraceBackend()
    tracer = ReportTracer(backend=backend)
    with tracer.report_trace(package="httpx", from_version="0.27.0", to_version="0.28.0"):
        tracer.record_generation(
            name="llm:synthesize",
            model="demo/model:free",
            messages=[{"role": "user", "content": "hi"}],
            output_text="ok",
            prompt_tokens=100,
            completion_tokens=50,
            requests_made=1,
            latency_s=0.1,
            cache_hit=False,
        )

    assert tracer.stats.actual_cost_usd_total == 0.0
    assert tracer.stats.hypothetical_cost_usd_total is None
    gen = next(r for r in backend.records if r.as_type == "generation")
    assert gen.metadata["actual_cost_usd"] == 0.0
    assert gen.metadata["hypothetical_cost_usd"] is None
    assert gen.metadata["hypothetical_cost_status"] == "unknown"
