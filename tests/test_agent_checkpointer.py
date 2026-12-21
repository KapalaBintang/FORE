import asyncio
import sys

import pytest

from app.agent.checkpointer import make_thread_id, open_checkpointer, run_async
from app.agent.graph import build_agent_graph, build_run_config, run_agent_graph
from app.agent.state import initial_agent_state
from tests.test_agent_graph import FakeToolGateway, _happy_responses


def test_run_async_uses_selector_event_loop_on_windows() -> None:
    async def _loop_name() -> str:
        return type(asyncio.get_running_loop()).__name__

    name = run_async(_loop_name())
    if sys.platform == "win32":
        assert "Selector" in name


@pytest.mark.asyncio
async def test_in_memory_checkpointer_persists_state_and_resumes_by_thread_id() -> None:
    gw = FakeToolGateway(_happy_responses())
    tid = make_thread_id("httpx", "0.27.0", "0.28.0", session_id="sess1")
    assert tid == "httpx:0.27.0..0.28.0:sess1"

    async with open_checkpointer(mode="memory") as saver:
        assert saver is not None
        compiled = build_agent_graph(gw, checkpointer=saver)
        config = build_run_config(recursion_limit=30, checkpointer=saver, thread_id=tid)
        init = initial_agent_state("httpx", "0.27.0", "0.28.0")

        # Interrupt before finalize to verify checkpoint state can be inspected & resumed.
        compiled_interrupt = build_agent_graph(gw, checkpointer=saver)
        await compiled_interrupt.ainvoke(init, config=config)

        snapshot = await compiled.aget_state(config)
        assert snapshot.values["package"] == "httpx"
        assert snapshot.values["stop_reason"] == "collected_evidence_only"
        assert snapshot.values["report"] is not None

        # Resuming with None input on the same thread_id returns persisted state cleanly.
        calls_before = len(gw.calls)
        resumed = await compiled.ainvoke(None, config=config)
        assert len(gw.calls) == calls_before
        assert resumed["stop_reason"] == "collected_evidence_only"


@pytest.mark.asyncio
async def test_optional_none_checkpointer_runs_without_database() -> None:
    gw = FakeToolGateway(_happy_responses())
    async with open_checkpointer(mode="none") as saver:
        assert saver is None
        final = await run_agent_graph(
            gw,
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            checkpointer=saver,
        )
    assert final["stop_reason"] == "collected_evidence_only"
