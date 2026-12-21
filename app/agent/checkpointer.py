import asyncio
import sys
import uuid
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from typing import Any, Literal

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver

CheckpointerMode = Literal["memory", "postgres", "none"]


def run_async[T](coro: Coroutine[Any, Any, T]) -> T:
    """Run an async coroutine using SelectorEventLoop on Windows for async psycopg compatibility."""
    if sys.platform == "win32":
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            return runner.run(coro)
    return asyncio.run(coro)


def make_thread_id(
    package: str,
    from_version: str,
    to_version: str,
    *,
    session_id: str | None = None,
) -> str:
    """Build a deterministic or session-scoped LangGraph checkpoint thread_id."""
    suffix = session_id.strip() if session_id and session_id.strip() else uuid.uuid4().hex[:12]
    return f"{package.strip().lower()}:{from_version.strip()}..{to_version.strip()}:{suffix}"


@asynccontextmanager
async def open_checkpointer(
    *,
    mode: CheckpointerMode = "memory",
    database_url: str | None = None,
) -> AsyncIterator[BaseCheckpointSaver[Any] | None]:
    """Yield an optional LangGraph checkpointer (memory, postgres, or None)."""
    if mode == "none":
        yield None
        return
    if mode == "memory":
        yield InMemorySaver()
        return

    if not database_url:
        raise ValueError("database_url is required when checkpointer mode is 'postgres'.")

    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    async with AsyncPostgresSaver.from_conn_string(database_url) as saver:
        await saver.setup()
        yield saver
