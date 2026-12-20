from collections.abc import Awaitable, Callable
from typing import Any, Literal

from langgraph.types import Send

from app.agent.gateway import ToolGateway, ToolResult
from app.agent.state import (
    AgentState,
    CollectionTask,
    CollectTaskInput,
    EvidenceRecord,
    PlanSource,
    ResolvedMeta,
    SourceOutcome,
)
from app.report.schema import (
    Coverage,
    UpgradeReport,
    compute_coverage_from_sources,
)

NodeFn = Callable[[AgentState], Awaitable[dict[str, Any]]]
CollectNodeFn = Callable[[CollectTaskInput], Awaitable[dict[str, Any]]]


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


def _extract_evidence_from_tool(
    source: PlanSource,
    data: dict[str, Any],
) -> list[EvidenceRecord]:
    records: list[EvidenceRecord] = []

    if source == "compare":
        raw_entries: list[tuple[str, dict[str, Any]]] = [
            ("file", item) for item in data.get("files", [])
        ]
        raw_entries.extend(("commit", item) for item in data.get("commits", []))
        raw_entries.extend(("diff", item) for item in data.get("diff_chunks", []))
        for kind, item in raw_entries:
            ev_id = str(item.get("evidence_id", ""))
            url = str(item.get("url", ""))
            if not ev_id or not url:
                continue
            snippet = str(item.get("snippet", ""))
            if kind == "file":
                title = str(item.get("filename") or "")
                raw_text = snippet
                meta = {
                    "filename": title,
                    "status": item.get("status"),
                    "additions": item.get("additions", 0),
                    "deletions": item.get("deletions", 0),
                    "has_patch": bool(item.get("has_patch", False)),
                }
            elif kind == "commit":
                sha = str(item.get("sha") or "")[:10]
                title = f"Commit {sha}" if sha else None
                raw_text = str(item.get("message") or snippet)
                meta = {"sha": item.get("sha"), "author": item.get("author")}
            else:
                title = str(item.get("filename") or "")
                raw_text = str(item.get("diff_chunk") or snippet)
                meta = {
                    "filename": title,
                    "start_line": item.get("start_line"),
                    "end_line": item.get("end_line"),
                }
            records.append(
                EvidenceRecord.bounded(
                    evidence_id=ev_id,
                    source_group="compare",
                    source_type=str(item.get("source_type", "compare_file")),
                    url=url,
                    title=title,
                    snippet=snippet,
                    raw_text=raw_text,
                    untrusted=bool(item.get("untrusted", True)),
                    metadata=meta,
                )
            )
        return records

    for item in data.get("items", []):
        ev_id = str(item.get("evidence_id", ""))
        url = str(item.get("url", ""))
        if not ev_id or not url:
            continue
        snippet = str(item.get("snippet", ""))
        if source == "releases":
            title = str(item.get("name") or item.get("tag_name") or "") or None
            raw_text = str(item.get("body") or snippet)
            meta = {"tag_name": item.get("tag_name"), "published_at": item.get("published_at")}
        elif source == "changelog":
            title = str(item.get("heading") or item.get("source_path") or "") or None
            raw_text = str(item.get("body") or snippet)
            meta = {"source_path": item.get("source_path"), "version": item.get("version")}
        elif source == "prs":
            num = item.get("number")
            pr_title = str(item.get("title") or "")
            title = f"PR #{num}: {pr_title}" if num is not None else pr_title or None
            body = str(item.get("body") or "")
            raw_text = f"{pr_title}\n{body}".strip() if body else (pr_title or snippet)
            meta = {
                "number": num,
                "labels": list(item.get("labels", [])),
                "merged_at": item.get("merged_at"),
            }
        elif source == "issues":
            num = item.get("number")
            iss_title = str(item.get("title") or "")
            title = f"Issue #{num}: {iss_title}" if num is not None else iss_title or None
            body = str(item.get("body") or "")
            raw_text = f"{iss_title}\n{body}".strip() if body else (iss_title or snippet)
            meta = {
                "number": num,
                "state": item.get("state"),
                "labels": list(item.get("labels", [])),
                "comments": item.get("comments", 0),
            }
        else:
            title = str(item.get("title") or "") or None
            raw_text = str(item.get("content") or snippet)
            meta = {
                "chunk_id": item.get("chunk_id"),
                "origin_source_type": item.get("origin_source_type"),
                "score": item.get("score"),
            }

        records.append(
            EvidenceRecord.bounded(
                evidence_id=ev_id,
                source_group=source,
                source_type=str(item.get("source_type", source)),
                url=url,
                title=title,
                snippet=snippet,
                raw_text=raw_text,
                untrusted=bool(item.get("untrusted", True)),
                metadata=meta,
            )
        )
    return records


def make_collect_node(gateway: ToolGateway) -> CollectNodeFn:
    """Collect evidence for a single planned source (invoked in parallel via Send)."""

    async def collect_node(payload: CollectTaskInput) -> dict[str, Any]:
        task = payload["task"]
        result, retried = await call_tool_with_retry(gateway, task.tool_name, task.arguments)

        if not result.ok:
            err = result.error
            outcome = SourceOutcome(
                source=task.source,
                tool_name=task.tool_name,
                ok=False,
                item_count=0,
                error_code=err.code if err is not None else "upstream_error",
                error_message=err.message if err is not None else "Tool call failed.",
                retried=retried,
            )
            return {
                "evidence": [],
                "source_outcomes": [outcome],
                "steps_used": 1,
            }

        data = result.data
        records = _extract_evidence_from_tool(task.source, data)

        truncated = bool(
            data.get("truncated")
            or data.get("upstream_commits_truncated")
            or data.get("upstream_files_truncated")
        )
        trunc_note: str | None = None
        if truncated:
            trunc_note = (
                f"Source '{task.source}' ({task.tool_name}) was truncated at configured tool cap."
            )

        outcome = SourceOutcome(
            source=task.source,
            tool_name=task.tool_name,
            ok=True,
            item_count=len(records),
            truncated=truncated,
            truncation_note=trunc_note,
            retried=retried,
        )
        return {
            "evidence": records,
            "source_outcomes": [outcome],
            "steps_used": 1,
        }

    return collect_node


def compute_state_coverage(state: AgentState) -> Coverage:
    """Compute source coverage from merged graph state using shared report schema rules."""
    resolved = state.get("resolved")
    tags_mapped = bool(resolved and resolved.tags_mapped)
    evidence = state.get("evidence", [])
    outcomes = state.get("source_outcomes", [])

    groups_with_evidence = {rec.source_group for rec in evidence}
    ok_sources_with_items = {
        outcome.source for outcome in outcomes if outcome.ok and outcome.item_count > 0
    }

    def _has(source: str) -> bool:
        return source in groups_with_evidence or source in ok_sources_with_items

    availability: dict[str, bool] = {
        "mapped_tags": tags_mapped,
        "releases": _has("releases"),
        "changelog": _has("changelog"),
        "compare": _has("compare"),
        "prs": _has("prs"),
        "issues": _has("issues"),
    }

    truncation_notes: list[str] = []
    for outcome in outcomes:
        if outcome.truncation_note and outcome.truncation_note not in truncation_notes:
            truncation_notes.append(outcome.truncation_note)

    return compute_coverage_from_sources(
        availability,
        tags_mapped=tags_mapped,
        truncation_notes=truncation_notes,
    )


def make_gather_node() -> NodeFn:
    """Merge parallel collect results (already reduced in state) and compute coverage."""

    async def gather_node(state: AgentState) -> dict[str, Any]:
        coverage = compute_state_coverage(state)
        return {
            "coverage": coverage,
            "steps_used": 1,
        }

    return gather_node


def make_stub_finalize_node() -> NodeFn:
    """Deterministic Session-A finalize stub returning an unknown/partial report without LLM."""

    async def finalize_node(state: AgentState) -> dict[str, Any]:
        coverage = state.get("coverage") or compute_state_coverage(state)
        resolved = state.get("resolved")
        stop_reason = state.get("stop_reason") or "collected_evidence_only"

        evidence_count = len(state.get("evidence", []))
        failed_sources = [
            f"{o.source} ({o.error_code or 'error'})"
            for o in state.get("source_outcomes", [])
            if not o.ok
        ]

        if stop_reason == "resolve_failed":
            detail = (
                resolved.error_message
                if resolved and resolved.error_message
                else "package resolution failed"
            )
            summary = f"Unable to resolve package metadata ({detail}); verdict is unknown."
        elif stop_reason == "tag_mapping_failed":
            detail = "; ".join(resolved.notes) if resolved and resolved.notes else "unmapped tags"
            summary = f"Tag mapping failed ({detail}); verdict is unknown."
        elif coverage.is_low_coverage:
            reason = coverage.low_coverage_reason or "insufficient source coverage"
            summary = (
                f"Collected {evidence_count} evidence item(s), but coverage is low ({reason}); "
                "verdict is unknown."
            )
        else:
            summary = (
                f"Collected {evidence_count} deduplicated evidence item(s) across "
                f"{len(coverage.sources_found)} source(s); classification and synthesis are "
                "not enabled yet, so verdict remains unknown."
            )

        not_found = list(coverage.sources_missing)
        for failure in failed_sources:
            note = f"failed_collection:{failure}"
            if note not in not_found:
                not_found.append(note)

        report = UpgradeReport(
            package=state["package"],
            from_version=state["from_version"],
            to_version=state["to_version"],
            mode="agent-stub",
            verdict="unknown",
            summary=summary,
            findings=[],
            regressions=[],
            recommended_steps=[],
            coverage=coverage,
            not_found=not_found,
        )
        return {
            "coverage": coverage,
            "stop_reason": stop_reason,
            "report": report,
            "steps_used": 1,
        }

    return finalize_node
