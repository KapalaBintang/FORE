import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from langgraph.types import Send

from app.agent.evidence_store import EvidenceStore, StoredEvidence
from app.agent.gateway import ToolGateway, ToolResult
from app.agent.state import (
    AgentBudgets,
    AgentState,
    CollectionCaps,
    CollectionTask,
    CollectTaskInput,
    EvidenceRecord,
    PlanSource,
    ResolvedMeta,
    SourceOutcome,
)
from app.guardrails.injection import scan_text_for_injection
from app.guardrails.redaction import redact_report
from app.obs.tracing import get_current_tracer
from app.report.schema import (
    Coverage,
    UpgradeReport,
    compute_coverage_from_sources,
)

logger = logging.getLogger(__name__)

NodeFn = Callable[[AgentState], Awaitable[dict[str, Any]]]
CollectNodeFn = Callable[[CollectTaskInput], Awaitable[dict[str, Any]]]


def _tool_result_item_count(data: dict[str, Any]) -> int | None:
    for key in ("items", "files", "commits", "diff_chunks", "symbol_entries", "evidence"):
        val = data.get(key)
        if isinstance(val, list):
            return len(val)
    return None


async def call_tool_with_retry(
    gateway: ToolGateway,
    tool_name: str,
    arguments: dict[str, Any],
) -> tuple[ToolResult, bool]:
    """Call a tool via ToolGateway, retrying once on failure and recording tool spans."""
    tracer = get_current_tracer()

    t0 = time.perf_counter()
    first = await gateway.call(tool_name, arguments)
    elapsed1_ms = (time.perf_counter() - t0) * 1000.0
    tracer.record_tool_call(
        tool_name=tool_name,
        arguments=arguments,
        ok=first.ok,
        elapsed_ms=elapsed1_ms,
        attempt=1,
        item_count=_tool_result_item_count(first.data) if first.ok else None,
        error_code=first.error.code if first.error else None,
        error_message=first.error.message if first.error else None,
    )
    if first.ok:
        return first, False

    t1 = time.perf_counter()
    second = await gateway.call(tool_name, arguments)
    elapsed2_ms = (time.perf_counter() - t1) * 1000.0
    tracer.record_tool_call(
        tool_name=tool_name,
        arguments=arguments,
        ok=second.ok,
        elapsed_ms=elapsed2_ms,
        attempt=2,
        item_count=_tool_result_item_count(second.data) if second.ok else None,
        error_code=second.error.code if second.error else None,
        error_message=second.error.message if second.error else None,
    )
    return second, True


def make_resolve_node(
    gateway: ToolGateway,
    *,
    evidence_store: EvidenceStore | None = None,
) -> NodeFn:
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
        raw_evidence_list = data.get("evidence")
        if not isinstance(raw_evidence_list, list):
            raw_evidence_list = []
        for raw_ev in raw_evidence_list:
            if not isinstance(raw_ev, dict):
                continue
            ev_id = str(raw_ev.get("evidence_id", ""))
            url = str(raw_ev.get("url", ""))
            snippet = str(raw_ev.get("snippet", ""))
            if not ev_id or not url:
                continue
            dep_summary = ""
            if resolved.dependency_changes:
                dep_lines = [
                    f"{d.get('change')}: {d.get('requirement')}"
                    for d in resolved.dependency_changes
                    if isinstance(d, dict)
                ]
                dep_summary = "\nDependency changes:\n" + "\n".join(dep_lines)
            py_summary = (
                f"\nrequires_python: {resolved.from_requires_python} -> "
                f"{resolved.to_requires_python}"
                if (resolved.from_requires_python or resolved.to_requires_python)
                else ""
            )
            full_text = f"{snippet}{py_summary}{dep_summary}".strip()
            scan = scan_text_for_injection(
                full_text,
                source="pypi_metadata",
                evidence_id=ev_id,
            )
            meta: dict[str, Any] = {
                "injection_flagged": scan.flagged,
                "trust_weight": scan.weight,
            }
            if scan.flagged:
                meta["injection_rules"] = list(scan.rule_ids)
            if evidence_store is not None:
                evidence_store.put(
                    StoredEvidence(
                        evidence_id=ev_id,
                        source_group="pypi_metadata",
                        source_type=str(raw_ev.get("source_type", "pypi_metadata")),
                        url=url,
                        snippet=snippet,
                        full_text=full_text,
                        untrusted=bool(raw_ev.get("untrusted", True)),
                        metadata=meta,
                    )
                )
            evidence.append(
                EvidenceRecord.bounded(
                    evidence_id=ev_id,
                    source_group="pypi_metadata",
                    source_type=str(raw_ev.get("source_type", "pypi_metadata")),
                    url=url,
                    snippet=snippet,
                    raw_text=full_text,
                    untrusted=bool(raw_ev.get("untrusted", True)),
                    metadata=meta,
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
        budgets = state.get("budgets")
        get_current_tracer().record_planning(
            package=state["package"],
            from_version=state["from_version"],
            to_version=state["to_version"],
            tasks=[
                {
                    "source": t.source,
                    "tool_name": t.tool_name,
                    "rationale": t.rationale,
                }
                for t in tasks
            ],
            budgets=budgets.model_dump(mode="json") if budgets is not None else None,
        )
        return {"plan": tasks, "steps_used": 1}

    return plan_node


def dispatch_collect(state: AgentState) -> list[Send]:
    """Fan out one parallel Send('collect', ...) branch per planned source."""
    budgets = state.get("budgets") or AgentBudgets()
    return [
        Send(
            "collect",
            CollectTaskInput(
                task=task,
                package=state["package"],
                from_version=state["from_version"],
                to_version=state["to_version"],
                repo_override=state.get("repo_override"),
                collection_caps=budgets.collection_caps,
            ),
        )
        for task in state.get("plan", [])
    ]


def extract_evidence_from_tool(
    source: PlanSource,
    data: dict[str, Any],
) -> tuple[list[EvidenceRecord], list[StoredEvidence]]:
    records: list[EvidenceRecord] = []
    stored_items: list[StoredEvidence] = []
    if not isinstance(data, dict):
        logger.warning("Ignoring malformed non-dict tool output for source=%s.", source)
        return records, stored_items

    if source == "compare":
        raw_files = data.get("files") if isinstance(data.get("files"), list) else []
        raw_commits = data.get("commits") if isinstance(data.get("commits"), list) else []
        raw_diffs = data.get("diff_chunks") if isinstance(data.get("diff_chunks"), list) else []
        raw_entries: list[tuple[str, dict[str, Any]]] = [
            ("file", item) for item in raw_files if isinstance(item, dict)
        ]
        raw_entries.extend(("commit", item) for item in raw_commits if isinstance(item, dict))
        raw_entries.extend(("diff", item) for item in raw_diffs if isinstance(item, dict))
        for kind, item in raw_entries:
            ev_id = str(item.get("evidence_id", ""))
            url = str(item.get("url", ""))
            if not ev_id or not url:
                continue
            snippet = str(item.get("snippet", ""))
            if kind == "file":
                title = str(item.get("filename") or "")
                raw_text = snippet
                meta: dict[str, Any] = {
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
            scan = scan_text_for_injection(
                f"{title or ''}\n{raw_text}",
                source=source,
                evidence_id=ev_id,
            )
            meta["injection_flagged"] = scan.flagged
            meta["trust_weight"] = scan.weight
            if scan.flagged:
                meta["injection_rules"] = list(scan.rule_ids)
            src_type = str(item.get("source_type", "compare_file"))
            untrusted = bool(item.get("untrusted", True))
            stored_items.append(
                StoredEvidence(
                    evidence_id=ev_id,
                    source_group="compare",
                    source_type=src_type,
                    url=url,
                    title=title,
                    snippet=snippet,
                    full_text=raw_text,
                    untrusted=untrusted,
                    metadata=meta,
                )
            )
            records.append(
                EvidenceRecord.bounded(
                    evidence_id=ev_id,
                    source_group="compare",
                    source_type=src_type,
                    url=url,
                    title=title,
                    snippet=snippet,
                    raw_text=raw_text,
                    untrusted=untrusted,
                    metadata=meta,
                )
            )
        return records, stored_items

    release_cutoff = data.get("release_cutoff")
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        if raw_items is not None:
            logger.warning("Ignoring malformed 'items' field in tool output for source=%s.", source)
        return records, stored_items

    for item in raw_items:
        if not isinstance(item, dict):
            continue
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
            raw_labels = item.get("labels")
            meta = {
                "number": num,
                "labels": list(raw_labels) if isinstance(raw_labels, list) else [],
                "merged_at": item.get("merged_at"),
            }
        elif source == "issues":
            num = item.get("number")
            iss_title = str(item.get("title") or "")
            title = f"Issue #{num}: {iss_title}" if num is not None else iss_title or None
            body = str(item.get("body") or "")
            raw_text = f"{iss_title}\n{body}".strip() if body else (iss_title or snippet)
            raw_labels = item.get("labels")
            meta = {
                "number": num,
                "state": item.get("state"),
                "labels": list(raw_labels) if isinstance(raw_labels, list) else [],
                "comments": item.get("comments", 0),
                "created_at": item.get("created_at"),
                "release_cutoff": release_cutoff,
                "after_release": True,
            }
        else:
            title = str(item.get("title") or "") or None
            raw_text = str(item.get("content") or snippet)
            meta = {
                "chunk_id": item.get("chunk_id"),
                "origin_source_type": item.get("origin_source_type"),
                "score": item.get("score"),
            }

        scan = scan_text_for_injection(
            f"{title or ''}\n{raw_text}",
            source=source,
            evidence_id=ev_id,
        )
        meta["injection_flagged"] = scan.flagged
        meta["trust_weight"] = scan.weight
        if scan.flagged:
            meta["injection_rules"] = list(scan.rule_ids)
            if source == "context" and isinstance(meta.get("score"), (int, float)):
                meta["raw_score"] = float(meta["score"])
                meta["score"] = round(float(meta["score"]) * scan.weight, 6)

        src_type = str(item.get("source_type", source))
        untrusted = bool(item.get("untrusted", True))
        stored_items.append(
            StoredEvidence(
                evidence_id=ev_id,
                source_group=source,
                source_type=src_type,
                url=url,
                title=title,
                snippet=snippet,
                full_text=raw_text,
                untrusted=untrusted,
                metadata=meta,
            )
        )
        records.append(
            EvidenceRecord.bounded(
                evidence_id=ev_id,
                source_group=source,
                source_type=src_type,
                url=url,
                title=title,
                snippet=snippet,
                raw_text=raw_text,
                untrusted=untrusted,
                metadata=meta,
            )
        )
    return records, stored_items


def make_collect_node(
    gateway: ToolGateway,
    *,
    evidence_store: EvidenceStore | None = None,
) -> CollectNodeFn:
    """Collect evidence for a single planned source with cursor pagination and caps."""

    async def collect_node(payload: CollectTaskInput) -> dict[str, Any]:
        task = payload["task"]
        caps = payload.get("collection_caps") or CollectionCaps()

        all_records: list[EvidenceRecord] = []
        seen_ids: set[str] = set()
        pages_fetched = 0
        any_retried = False
        available_count: int | None = None
        upstream_truncated = False
        next_cursor: str | None = task.arguments.get("cursor")
        has_more_pages = False

        while (
            pages_fetched < caps.max_pages_per_source
            and len(all_records) < caps.max_items_per_source
        ):
            page_args = dict(task.arguments)
            remaining = caps.max_items_per_source - len(all_records)
            if "limit" in page_args and isinstance(page_args["limit"], int):
                page_args["limit"] = min(page_args["limit"], remaining)
            if next_cursor is not None:
                page_args["cursor"] = next_cursor
            else:
                page_args.pop("cursor", None)

            result, retried = await call_tool_with_retry(gateway, task.tool_name, page_args)
            any_retried = any_retried or retried

            if not result.ok:
                if pages_fetched == 0:
                    err = result.error
                    outcome = SourceOutcome(
                        source=task.source,
                        tool_name=task.tool_name,
                        ok=False,
                        item_count=0,
                        pages_fetched=0,
                        error_code=err.code if err is not None else "upstream_error",
                        error_message=err.message if err is not None else "Tool call failed.",
                        retried=any_retried,
                    )
                    return {
                        "evidence": [],
                        "source_outcomes": [outcome],
                        "steps_used": 1,
                    }
                has_more_pages = True
                break

            pages_fetched += 1
            data = result.data
            if isinstance(data.get("total_items"), int):
                available_count = data["total_items"]
            if data.get("upstream_commits_truncated") or data.get("upstream_files_truncated"):
                upstream_truncated = True

            page_records, page_stored = extract_evidence_from_tool(task.source, data)
            for rec, stored in zip(page_records, page_stored, strict=True):
                if len(all_records) >= caps.max_items_per_source:
                    has_more_pages = True
                    break
                if evidence_store is not None:
                    evidence_store.put(stored)
                if rec.evidence_id not in seen_ids:
                    seen_ids.add(rec.evidence_id)
                    all_records.append(rec)

            cursor_val = data.get("next_cursor")
            next_cursor = str(cursor_val) if isinstance(cursor_val, str) and cursor_val else None
            if next_cursor is None:
                if bool(data.get("truncated")):
                    has_more_pages = True
                break
            if (
                pages_fetched >= caps.max_pages_per_source
                or len(all_records) >= caps.max_items_per_source
            ):
                has_more_pages = True
                break

        seen_total = len(all_records)
        is_truncated = bool(
            has_more_pages
            or upstream_truncated
            or (available_count is not None and seen_total < available_count)
        )
        trunc_note: str | None = None
        if is_truncated:
            avail_str = str(available_count) if available_count is not None else "unknown"
            trunc_note = (
                f"Source '{task.source}' ({task.tool_name}) truncated: "
                f"seen {seen_total} of {avail_str} available item(s) across "
                f"{pages_fetched} page(s)."
            )

        outcome = SourceOutcome(
            source=task.source,
            tool_name=task.tool_name,
            ok=True,
            item_count=seen_total,
            available_count=available_count,
            pages_fetched=pages_fetched,
            truncated=is_truncated,
            truncation_note=trunc_note,
            retried=any_retried,
        )
        return {
            "evidence": all_records,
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

        report = redact_report(
            UpgradeReport(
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
        )
        return {
            "coverage": coverage,
            "stop_reason": stop_reason,
            "report": report,
            "steps_used": 1,
        }

    return finalize_node
