from typing import Any

import pytest

from app.agent.evidence_store import EvidenceStore
from app.agent.gateway import ToolResult
from app.agent.nodes import make_collect_node, make_gather_node
from app.agent.state import (
    CollectionCaps,
    CollectionTask,
    CollectTaskInput,
    ResolvedMeta,
    initial_agent_state,
)


class _PagedGateway:
    def __init__(self, pages: dict[str | None, dict[str, Any]]) -> None:
        self._pages = pages
        self.cursors_seen: list[str | None] = []

    async def call(self, tool_name: str, arguments: dict[str, Any]) -> ToolResult:
        cursor = arguments.get("cursor")
        self.cursors_seen.append(cursor)
        return ToolResult(tool_name=tool_name, ok=True, data=self._pages[cursor])


@pytest.mark.asyncio
async def test_collect_follows_cursors_stores_full_text_and_records_truncation() -> None:
    long_body = "detailed breaking change explanation " * 180
    pages: dict[str | None, dict[str, Any]] = {
        None: {
            "items": [
                {
                    "evidence_id": "ev_pr_1",
                    "source_type": "pr",
                    "url": "https://github.com/org/pkg/pull/1",
                    "snippet": "PR 1",
                    "number": 1,
                    "title": "Break API A",
                    "body": long_body,
                    "untrusted": True,
                },
                {
                    "evidence_id": "ev_pr_2",
                    "source_type": "pr",
                    "url": "https://github.com/org/pkg/pull/2",
                    "snippet": "PR 2",
                    "number": 2,
                    "title": "Break API B",
                    "body": "Second PR body.",
                    "untrusted": True,
                },
            ],
            "total_items": 5,
            "truncated": True,
            "next_cursor": "page2",
        },
        "page2": {
            "items": [
                {
                    "evidence_id": "ev_pr_3",
                    "source_type": "pr",
                    "url": "https://github.com/org/pkg/pull/3",
                    "snippet": "PR 3",
                    "number": 3,
                    "title": "Break API C",
                    "body": "Third PR body.",
                    "untrusted": True,
                }
            ],
            "total_items": 5,
            "truncated": True,
            "next_cursor": "page3",
        },
    }

    gw = _PagedGateway(pages)
    store = EvidenceStore()
    task = CollectionTask(
        source="prs",
        tool_name="search_prs",
        arguments={"package": "pkg", "from_version": "1.0", "to_version": "2.0", "limit": 2},
    )
    out = await make_collect_node(gw, evidence_store=store)(
        CollectTaskInput(
            task=task,
            package="pkg",
            from_version="1.0",
            to_version="2.0",
            repo_override=None,
            collection_caps=CollectionCaps(max_pages_per_source=2, max_items_per_source=10),
        )
    )

    # Followed cursor from None -> "page2", then stopped at max_pages_per_source=2.
    assert gw.cursors_seen == [None, "page2"]
    assert len(out["evidence"]) == 3
    outcome = out["source_outcomes"][0]
    assert outcome.pages_fetched == 2
    assert outcome.item_count == 3
    assert outcome.available_count == 5
    assert outcome.truncated is True
    assert "seen 3 of 5 available" in (outcome.truncation_note or "")

    # Full text lives in EvidenceStore outside state; state excerpt stays bounded.
    stored = store.get("ev_pr_1")
    assert stored is not None
    assert long_body.strip() in stored.full_text
    assert len(out["evidence"][0].excerpt) < len(stored.full_text)

    # Gather propagates the seen-vs-available truncation note into Coverage.
    state = initial_agent_state("pkg", "1.0", "2.0")
    state["resolved"] = ResolvedMeta(tags_mapped=True)
    state["evidence"] = out["evidence"]
    state["source_outcomes"] = out["source_outcomes"]
    gathered = await make_gather_node()(state)
    assert gathered["coverage"].truncated is True
    assert any("seen 3 of 5 available" in note for note in gathered["coverage"].truncation_notes)
