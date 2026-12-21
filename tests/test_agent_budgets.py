import pytest

from app.agent.budgets import (
    check_budget_stop_reason,
    make_route_after_assess,
    make_route_after_synthesize,
    make_route_after_verify,
)
from app.agent.state import AgentBudgets, initial_agent_state
from app.report.schema import Finding


def test_budget_checks_and_edge_skips_prioritize_skipping_optional_nodes() -> None:
    budgets = AgentBudgets(
        max_llm_requests=4,
        max_steps=15,
        max_tokens=1000,
        max_wall_seconds=10.0,
        max_replan_loops=1,
    )
    state = initial_agent_state("pkg", "1.0", "2.0", budgets=budgets, started_at=100.0)
    state["followup_queries"] = ["Client.proxies"]
    state["findings"] = [
        Finding(
            id="F-001",
            category="api_removed",
            severity="high",
            description="Removed proxies",
            evidence_ids=["ev_1"],
        )
    ]

    # With 3/4 requests used, follow-up is skipped first to save budget for synthesize.
    state["requests_used"] = 3
    assert check_budget_stop_reason(state, now=101.0) is None
    assert make_route_after_assess(lambda: 101.0)(state) == "synthesize"

    # With 4/4 requests used, verify is skipped and stop_reason is budget_requests_exhausted.
    state["requests_used"] = 4
    assert check_budget_stop_reason(state, now=101.0) == "budget_requests_exhausted"
    assert make_route_after_synthesize(lambda: 101.0)(state) == "finalize"

    # Revision after verify is skipped when token budget is exhausted.
    state["requests_used"] = 2
    state["tokens_used"] = 1000
    state["unsupported_finding_ids"] = ["F-001"]
    state["revision_count"] = 1
    assert check_budget_stop_reason(state, now=101.0) == "budget_tokens_exhausted"
    assert make_route_after_verify(lambda: 101.0)(state) == "finalize"

    # Wall time exhaustion triggers budget_time_exhausted.
    state["tokens_used"] = 100
    assert check_budget_stop_reason(state, now=115.0) == "budget_time_exhausted"

    # Step exhaustion triggers budget_steps_exhausted.
    state["steps_used"] = 15
    assert check_budget_stop_reason(state, now=101.0) == "budget_steps_exhausted"


@pytest.mark.asyncio
async def test_existing_session_a_stub_graph_still_runs_when_llm_is_none() -> None:
    from app.agent.graph import run_agent_graph
    from tests.test_agent_graph import FakeToolGateway, _happy_responses

    gw = FakeToolGateway(_happy_responses())
    final = await run_agent_graph(gw, package="httpx", from_version="0.27.0", to_version="0.28.0")
    assert final["stop_reason"] == "collected_evidence_only"
    assert final["requests_used"] == 0
