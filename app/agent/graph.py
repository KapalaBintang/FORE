from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from app.agent.evidence_store import EvidenceStore
from app.agent.gateway import ToolGateway
from app.agent.nodes import (
    dispatch_collect,
    make_collect_node,
    make_gather_node,
    make_plan_node,
    make_resolve_node,
    make_stub_finalize_node,
    route_after_resolve,
)
from app.agent.state import AgentBudgets, AgentState, initial_agent_state


def build_agent_graph(
    gateway: ToolGateway,
    *,
    evidence_store: EvidenceStore | None = None,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Build the explicit LangGraph StateGraph for evidence collection and reporting."""
    store = evidence_store if evidence_store is not None else EvidenceStore()
    builder: StateGraph[AgentState] = StateGraph(AgentState)

    builder.add_node("resolve", make_resolve_node(gateway, evidence_store=store))
    builder.add_node("plan", make_plan_node())
    builder.add_node("collect", make_collect_node(gateway, evidence_store=store))
    builder.add_node("gather", make_gather_node())
    builder.add_node("finalize", make_stub_finalize_node())

    builder.add_edge(START, "resolve")
    builder.add_conditional_edges(
        "resolve",
        route_after_resolve,
        {"plan": "plan", "finalize": "finalize"},
    )
    builder.add_conditional_edges("plan", dispatch_collect, ["collect"])
    builder.add_edge("collect", "gather")
    builder.add_edge("gather", "finalize")
    builder.add_edge("finalize", END)

    return builder.compile()


async def run_agent_graph(
    gateway: ToolGateway,
    *,
    package: str,
    from_version: str,
    to_version: str,
    repo_override: str | None = None,
    budgets: AgentBudgets | None = None,
    recursion_limit: int | None = None,
) -> AgentState:
    resolved_budgets = budgets or AgentBudgets()
    limit = (
        recursion_limit if recursion_limit is not None else max(25, resolved_budgets.max_steps + 5)
    )
    compiled = build_agent_graph(gateway)
    init = initial_agent_state(
        package,
        from_version,
        to_version,
        repo_override=repo_override,
        budgets=resolved_budgets,
    )
    result = await compiled.ainvoke(init, config={"recursion_limit": limit})
    return result  # type: ignore[return-value]
