from typing import Any

from app.agent.evidence_store import EvidenceStore, StoredEvidence
from app.agent.gateway import ToolGateway
from app.agent.nodes import NodeFn, call_tool_with_retry
from app.agent.state import AgentState, EvidenceRecord
from app.report.schema import Finding


def make_signals_node(
    gateway: ToolGateway,
    evidence_store: EvidenceStore,
) -> NodeFn:
    """Run deterministic metadata + AST API diff signals via ToolGateway (zero LLM calls)."""

    async def signals_node(state: AgentState) -> dict[str, Any]:
        if not state.get("signals_enabled", True):
            return {"steps_used": 1}

        args: dict[str, Any] = {
            "package": state["package"],
            "from_version": state["from_version"],
            "to_version": state["to_version"],
            "limit": 50,
        }
        if state.get("repo_override"):
            args["repo_override"] = state["repo_override"]

        result, _ = await call_tool_with_retry(gateway, "get_upgrade_signals", args)
        coverage = state.get("coverage")

        if not result.ok:
            # Do not fail the run if signals tool is unavailable; record note in coverage.
            if coverage is not None and result.error is not None:
                note = f"Deterministic signals unavailable ({result.error.code})."
                if note not in coverage.truncation_notes:
                    coverage = coverage.model_copy(
                        update={
                            "truncation_notes": [*coverage.truncation_notes, note],
                        }
                    )
            update: dict[str, Any] = {"steps_used": 1}
            if coverage is not None:
                update["coverage"] = coverage
            return update

        data = result.data
        new_records: list[EvidenceRecord] = []
        new_findings: list[Finding] = list(state.get("findings", []))

        for raw_item in data.get("items", []):
            ev_id = str(raw_item.get("evidence_id", ""))
            url = str(raw_item.get("url", ""))
            desc = str(raw_item.get("description") or raw_item.get("snippet") or "")
            if not ev_id or not url or not desc:
                continue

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
            new_findings.append(
                Finding(
                    id=str(raw_item.get("finding_id") or f"SIG-{len(new_findings) + 1:03d}"),
                    category=raw_item["category"],
                    severity=raw_item["severity"],
                    description=desc,
                    affected_symbols=list(raw_item.get("affected_symbols", [])),
                    evidence=[url],
                    evidence_ids=[ev_id],
                    confidence=raw_item.get("confidence", "high"),
                    deterministic=True,
                )
            )

        cov_notes = [str(n) for n in data.get("coverage_notes", []) if str(n).strip()]
        if bool(data.get("truncated")) and data.get("next_page_hint"):
            cov_notes.append(str(data["next_page_hint"]))

        if coverage is not None and cov_notes:
            merged_notes = list(coverage.truncation_notes)
            for note in cov_notes:
                if note not in merged_notes:
                    merged_notes.append(note)
            coverage = coverage.model_copy(
                update={
                    "truncated": coverage.truncated or bool(data.get("truncated")),
                    "truncation_notes": merged_notes,
                }
            )

        out: dict[str, Any] = {
            "evidence": new_records,
            "findings": new_findings,
            "steps_used": 1,
        }
        if coverage is not None:
            out["coverage"] = coverage
        return out

    return signals_node
