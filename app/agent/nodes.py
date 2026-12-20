from collections.abc import Awaitable, Callable
from typing import Any, Literal

from langgraph.types import Send

from app.agent.gateway import ToolGateway, ToolResult
from app.agent.state import (
    AgentState,
    CollectionTask,
    CollectTaskInput,
    EvidenceRecord,
    ResolvedMeta,
)

NodeFn = Callable[[AgentState], Awaitable[dict[str, Any]]]


async def call_tool_with_retry(
    gateway: ToolGateway,
    tool_name: str,
    arguments: dict[str, Any],
) -> tuple[ToolResult, bool]:
    """Call a tool via ToolGateway, retrying once on failure."""
    first = await gateway.call(tool_name, arguments)
    if first.ok:
        return first, False
    second = await gateway.call(tool_name, arguments)
    return second, True


def make_resolve_node(gateway: ToolGateway) -> NodeFn:
    async def resolve_node(state: AgentState) -> dict[str, Any]:
        args: dict[str, Any] = {
            "package": state["package"],
            "from_version": state["from_version"],
            "to_version": state["to_version"],
        }
        if state.get("repo_override"):
            args["repo_override"] = state["repo_override"]

        result, _ = await call_tool_with_retry(gateway, "resolve_package", args)
        if not result.ok:
            err = result.error
            code = err.code if err is not None else "upstream_error"
            msg = err.message if err is not None else "Failed to resolve package metadata."
            return {
                "resolved": ResolvedMeta(
                    tags_mapped=False,
                    notes=[msg],
                    error_code=code,
                    error_message=msg,
                ),
                "stop_reason": "resolve_failed",
                "steps_used": 1,
            }

        data = result.data
        from_tag = data.get("from_tag")
        to_tag = data.get("to_tag")
        tags_mapped = bool(from_tag and to_tag)
        notes = [str(n) for n in data.get("notes", [])]
        if not tags_mapped:
            notes.append(
                f"Tag mapping incomplete: from_tag={from_tag or 'UNMATCHED'}, "
                f"to_tag={to_tag or 'UNMATCHED'}."
            )

        resolved = ResolvedMeta(
            repo_full_name=data.get("repo_full_name"),
            repo_url=data.get("repo_url"),
            from_tag=from_tag,
            from_tag_confidence=str(data.get("from_tag_confidence", "none")),
            to_tag=to_tag,
            to_tag_confidence=str(data.get("to_tag_confidence", "none")),
            tags_mapped=tags_mapped,
            from_requires_python=data.get("from_requires_python"),
            to_requires_python=data.get("to_requires_python"),
            dependency_changes=list(data.get("dependency_changes", [])),
            source_mode=str(data.get("source_mode", "db")),
            notes=notes,
        )

        evidence: list[EvidenceRecord] = []
        for raw_ev in data.get("evidence", []):
            ev_id = str(raw_ev.get("evidence_id", ""))
            url = str(raw_ev.get("url", ""))
            snippet = str(raw_ev.get("snippet", ""))
            if not ev_id or not url:
                continue
            evidence.append(
                EvidenceRecord.bounded(
                    evidence_id=ev_id,
                    source_group="pypi_metadata",
                    source_type=str(raw_ev.get("source_type", "pypi_metadata")),
                    url=url,
                    snippet=snippet,
                    raw_text=snippet,
                    untrusted=bool(raw_ev.get("untrusted", True)),
                )
            )

        update: dict[str, Any] = {
            "resolved": resolved,
            "evidence": evidence,
            "steps_used": 1,
        }
        if not tags_mapped:
            update["stop_reason"] = "tag_mapping_failed"
        return update

    return resolve_node


def route_after_resolve(state: AgentState) -> Literal["plan", "finalize"]:
    resolved = state.get("resolved")
    if resolved is None or not resolved.tags_mapped:
        return "finalize"
    return "plan"


def make_plan_node() -> NodeFn:
    """Deterministic fixed bounded collection plan (zero LLM calls)."""

    async def plan_node(state: AgentState) -> dict[str, Any]:
        base_args: dict[str, Any] = {
            "package": state["package"],
            "from_version": state["from_version"],
            "to_version": state["to_version"],
        }
        if state.get("repo_override"):
            base_args["repo_override"] = state["repo_override"]

        tasks = [
            CollectionTask(
                source="releases",
                tool_name="list_releases",
                arguments={**base_args, "limit": 10},
                rationale="Inspect GitHub release notes in the upgrade window.",
            ),
            CollectionTask(
                source="changelog",
                tool_name="get_changelog_section",
                arguments={**base_args, "limit": 5},
                rationale="Inspect official changelog and migration guide sections.",
            ),
            CollectionTask(
                source="compare",
                tool_name="compare_versions",
                arguments={**base_args, "view": "summary", "limit": 25},
                rationale="Inspect tag-to-tag file changes and commit counts.",
            ),
            CollectionTask(
                source="prs",
                tool_name="search_prs",
                arguments={**base_args, "limit": 15},
                rationale="Inspect merged PRs for undocumented breaking changes.",
            ),
            CollectionTask(
                source="issues",
                tool_name="search_issues",
                arguments={**base_args, "after_release_only": True, "limit": 15},
                rationale="Inspect post-release issues for regressions.",
            ),
        ]
        return {"plan": tasks, "steps_used": 1}

    return plan_node


def dispatch_collect(state: AgentState) -> list[Send]:
    """Fan out one parallel Send('collect', ...) branch per planned source."""
    return [
        Send(
            "collect",
            CollectTaskInput(
                task=task,
                package=state["package"],
                from_version=state["from_version"],
                to_version=state["to_version"],
                repo_override=state.get("repo_override"),
            ),
        )
        for task in state.get("plan", [])
    ]
