from typing import Any

from app.agent.evidence_store import EvidenceStore, StoredEvidence
from app.agent.gateway import ToolGateway
from app.agent.nodes import NodeFn, call_tool_with_retry
from app.agent.state import AgentState, EvidenceRecord
from app.obs.tracing import get_current_tracer
from app.report.schema import Finding

DEFAULT_SIGNALS_MAX_PAGES = 20
DEFAULT_SIGNALS_MAX_ITEMS = 500


def make_signals_node(
    gateway: ToolGateway,
    evidence_store: EvidenceStore,
    *,
    max_pages: int = DEFAULT_SIGNALS_MAX_PAGES,
    max_items: int = DEFAULT_SIGNALS_MAX_ITEMS,
) -> NodeFn:
    """Run deterministic metadata + AST API diff signals via ToolGateway (zero LLM calls)."""

    async def signals_node(state: AgentState) -> dict[str, Any]:
        if not state.get("signals_enabled", True):
            return {"steps_used": 1}

        base_args: dict[str, Any] = {
            "package": state["package"],
            "from_version": state["from_version"],
            "to_version": state["to_version"],
            "limit": 50,
        }
        if state.get("repo_override"):
            base_args["repo_override"] = state["repo_override"]

        coverage = state.get("coverage")
        new_records: list[EvidenceRecord] = []
        existing_findings: list[Finding] = list(state.get("findings", []))
        collected_findings: list[Finding] = []
        seen_item_keys: set[tuple[str, str]] = set()
        public_api_symbols: set[str] = set(state.get("public_api_symbols", []))
        public_api_params: dict[str, set[str]] = {
            k: set(v) for k, v in (state.get("public_api_params") or {}).items()
        }
        uncaptured_api_symbols: set[str] = set(state.get("uncaptured_api_symbols", []))
        cov_notes: list[str] = []

        cursor: str | None = None
        seen_cursors: set[str] = set()
        pages_fetched = 0
        total_items: int | None = None
        public_symbols_count = 0
        cap_hit = False
        cap_reason: str | None = None
        upstream_truncated = False

        while pages_fetched < max_pages and len(collected_findings) < max_items:
            page_args = dict(base_args)
            if cursor is not None:
                page_args["cursor"] = cursor

            result, _ = await call_tool_with_retry(gateway, "get_upgrade_signals", page_args)
            if not result.ok:
                err_code = result.error.code if result.error is not None else "unknown_error"
                err_msg = result.error.message if result.error is not None else ""
                reason_text = f"{err_code}: {err_msg}" if err_msg else err_code
                if pages_fetched == 0:
                    if coverage is not None:
                        note = f"Deterministic signals unavailable ({err_code})."
                        if note not in coverage.truncation_notes:
                            coverage = coverage.model_copy(
                                update={"truncation_notes": [*coverage.truncation_notes, note]}
                            )
                    update: dict[str, Any] = {
                        "steps_used": 1,
                        "signals_seen": 0,
                        "signals_total": 0,
                        "signals_capped": False,
                        "signals_unavailable_reason": reason_text,
                    }
                    if coverage is not None:
                        update["coverage"] = coverage
                    get_current_tracer().record_signals(
                        package=state["package"],
                        version_window=f"{state['from_version']}..{state['to_version']}",
                        findings=[],
                        signals_seen=0,
                        signals_total=0,
                        capped=False,
                        unavailable_reason=reason_text,
                    )
                    return update
                cap_hit = True
                cap_reason = f"page {pages_fetched + 1} failed ({err_code})"
                break

            pages_fetched += 1
            data = result.data
            if total_items is None and data.get("total_items") is not None:
                total_items = int(data["total_items"])
            if data.get("public_symbols_count"):
                public_symbols_count = max(public_symbols_count, int(data["public_symbols_count"]))

            for note in data.get("coverage_notes", []):
                text = str(note).strip()
                if text and text not in cov_notes:
                    cov_notes.append(text)
            for sym in data.get("public_symbols", []):
                cleaned_sym = str(sym).strip()
                if cleaned_sym:
                    public_api_symbols.add(cleaned_sym)

            for raw_item in data.get("items", []):
                if len(collected_findings) >= max_items:
                    cap_hit = True
                    cap_reason = f"max_items={max_items}"
                    break
                ev_id = str(raw_item.get("evidence_id", ""))
                url = str(raw_item.get("url", ""))
                desc = str(raw_item.get("description") or raw_item.get("snippet") or "")
                if not ev_id or not url or not desc:
                    continue
                finding_id = str(
                    raw_item.get("finding_id") or f"SIG-{len(collected_findings) + 1:03d}"
                )
                item_key = (finding_id, ev_id)
                if item_key in seen_item_keys:
                    continue
                seen_item_keys.add(item_key)

                stored = StoredEvidence(
                    evidence_id=ev_id,
                    source_group="signals",
                    source_type="signal",
                    url=url,
                    title=str(raw_item.get("title") or raw_item.get("category") or "signal"),
                    snippet=str(raw_item.get("snippet") or desc),
                    full_text=desc,
                    untrusted=False,
                    metadata={"deterministic": True},
                )
                evidence_store.put(stored)
                new_records.append(
                    EvidenceRecord.bounded(
                        evidence_id=ev_id,
                        source_group="signals",
                        source_type="signal",
                        url=url,
                        title=stored.title,
                        snippet=stored.snippet,
                        raw_text=desc,
                        untrusted=False,
                    )
                )
                raw_ev_urls = [str(u) for u in raw_item.get("evidence_urls", []) if str(u).strip()]
                raw_affected = list(raw_item.get("affected_symbols", []))
                raw_change_kind = raw_item.get("change_kind")
                raw_recorded = list(raw_item.get("recorded_symbols", []))
                if (
                    not raw_recorded
                    and raw_change_kind == "param_removed"
                    and len(raw_affected) > 1
                ):
                    raw_recorded = list(raw_affected)
                collected_findings.append(
                    Finding(
                        id=finding_id,
                        category=raw_item["category"],
                        severity=raw_item["severity"],
                        description=desc,
                        affected_symbols=raw_affected,
                        evidence=raw_ev_urls or [url],
                        evidence_ids=[ev_id],
                        confidence=raw_item.get("confidence", "high"),
                        deterministic=True,
                        change_kind=raw_change_kind,
                        parameter_name=raw_item.get("parameter_name"),
                        recorded_symbols=raw_recorded,
                    )
                )

            next_cursor = data.get("next_cursor")
            if not next_cursor:
                # Only treat truncated=True on the final page as genuine upstream truncation
                # (e.g. AST file/byte/symbol cap), never intermediate token-budget pagination.
                if bool(data.get("truncated")) and not data.get("next_page_hint"):
                    upstream_truncated = True
                break

            next_cursor_str = str(next_cursor)
            if next_cursor_str in seen_cursors:
                cap_hit = True
                cap_reason = "repeated pagination cursor"
                break
            seen_cursors.add(next_cursor_str)
            cursor = next_cursor_str

            if pages_fetched >= max_pages:
                cap_hit = True
                cap_reason = f"max_pages={max_pages}"
                break
            if len(collected_findings) >= max_items:
                cap_hit = True
                cap_reason = f"max_items={max_items}"
                break

        # Paginate public API symbols separately so large symbol tables never bloat signal pages.
        if public_symbols_count > 0:
            sym_cursor: str | None = None
            sym_seen_cursors: set[str] = set()
            sym_pages = 0
            sym_max_pages = max(max_pages, 100)
            while sym_pages < sym_max_pages:
                sym_args: dict[str, Any] = {
                    **base_args,
                    "view": "symbols",
                    "limit": 200,
                }
                if sym_cursor is not None:
                    sym_args["cursor"] = sym_cursor
                sym_res, _ = await call_tool_with_retry(gateway, "get_upgrade_signals", sym_args)
                if not sym_res.ok:
                    break
                sym_pages += 1
                sym_data = sym_res.data
                entries = sym_data.get("symbol_entries") or []
                if entries:
                    for raw_entry in entries:
                        sym_name = str(raw_entry.get("symbol") or "").strip()
                        if not sym_name:
                            continue
                        if raw_entry.get("uncaptured"):
                            uncaptured_api_symbols.add(sym_name)
                        else:
                            public_api_symbols.add(sym_name)
                        params = [
                            str(p).strip() for p in raw_entry.get("params", []) if str(p).strip()
                        ]
                        if params:
                            public_api_params.setdefault(sym_name, set()).update(params)
                else:
                    for sym in sym_data.get("public_symbols", []):
                        cleaned_sym = str(sym).strip()
                        if cleaned_sym:
                            public_api_symbols.add(cleaned_sym)
                next_sym_cursor = sym_data.get("next_cursor")
                if not next_sym_cursor:
                    break
                next_sym_str = str(next_sym_cursor)
                if next_sym_str in sym_seen_cursors:
                    break
                sym_seen_cursors.add(next_sym_str)
                sym_cursor = next_sym_str

        seen_count = len(collected_findings)
        reported_total = total_items if total_items is not None else seen_count
        if seen_count < reported_total and not cap_hit:
            cap_hit = True
            cap_reason = cap_reason or "incomplete pagination"

        if cap_hit:
            cov_notes.append(
                f"Deterministic signals capped: collected {seen_count}/{reported_total} "
                f"signal finding(s) ({cap_reason or f'max_pages={max_pages}'}); "
                "remaining deterministic findings were not included."
            )

        if coverage is not None and (cov_notes or cap_hit or upstream_truncated):
            merged_notes = list(coverage.truncation_notes)
            for note in cov_notes:
                if note not in merged_notes:
                    merged_notes.append(note)
            coverage = coverage.model_copy(
                update={
                    "truncated": coverage.truncated or cap_hit or upstream_truncated,
                    "truncation_notes": merged_notes,
                }
            )

        out: dict[str, Any] = {
            "evidence": new_records,
            "findings": [*existing_findings, *collected_findings],
            "public_api_symbols": sorted(public_api_symbols),
            "public_api_params": {k: sorted(v) for k, v in sorted(public_api_params.items())},
            "uncaptured_api_symbols": sorted(uncaptured_api_symbols - public_api_symbols),
            "signals_seen": seen_count,
            "signals_total": reported_total,
            "signals_capped": cap_hit,
            "signals_unavailable_reason": None,
            "steps_used": 1,
        }
        if coverage is not None:
            out["coverage"] = coverage
        get_current_tracer().record_signals(
            package=state["package"],
            version_window=f"{state['from_version']}..{state['to_version']}",
            findings=[
                {
                    "id": f.id,
                    "category": f.category,
                    "severity": f.severity,
                    "affected_symbols": list(f.affected_symbols),
                    "change_kind": f.change_kind,
                    "parameter_name": f.parameter_name,
                }
                for f in collected_findings
            ],
            signals_seen=seen_count,
            signals_total=reported_total,
            capped=cap_hit,
            unavailable_reason=None,
        )
        return out

    return signals_node
