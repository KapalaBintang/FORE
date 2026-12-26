from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.agent.context import estimate_tokens_conservative
from app.agent.gateway import ToolGateway
from app.guardrails.redaction import redact_report
from app.guardrails.untrusted import UNTRUSTED_DATA_INSTRUCTION, wrap_untrusted_data
from app.llm.base import LLMClient
from app.mcp_server.models import clip_text_to_tokens
from app.report.schema import (
    Coverage,
    Finding,
    LLMReportDraft,
    UpgradeReport,
    enforce_coverage_rule,
)

SKILL_PROMPT_VERSION = "skill_v1"
DEFAULT_SKILL_DIR = Path(__file__).resolve().parents[2] / "skills" / "upgrade-risk"


@dataclass(slots=True)
class SkillRunResult:
    report: UpgradeReport
    llm_requests: int
    total_tokens: int
    tool_calls: int
    tool_errors: int
    called_tools: list[str]


def load_skill_instructions(skill_dir: Path = DEFAULT_SKILL_DIR) -> str:
    """Load the upgrade-risk SKILL.md and report-schema.md instructions."""
    skill_md = skill_dir / "SKILL.md"
    schema_md = skill_dir / "references" / "report-schema.md"
    parts: list[str] = []
    if skill_md.is_file():
        parts.append(skill_md.read_text(encoding="utf-8").strip())
    if schema_md.is_file():
        parts.append(schema_md.read_text(encoding="utf-8").strip())
    if not parts:
        raise FileNotFoundError(f"Skill instructions not found under {skill_dir}")
    return "\n\n---\n\n".join(parts)


def _deterministic_findings_from_signals(signals_payload: dict[str, Any]) -> list[Finding]:
    findings: list[Finding] = []
    for item in signals_payload.get("items") or []:
        if not isinstance(item, dict):
            continue
        urls = [str(u) for u in (item.get("evidence_urls") or []) if u]
        if not urls and item.get("url"):
            urls = [str(item["url"])]
        ev_id = str(item.get("evidence_id") or "")
        findings.append(
            Finding(
                id=str(item.get("finding_id") or f"SIG-{len(findings) + 1:03d}"),
                category=item.get("category") or "other",
                severity=item.get("severity") or "medium",
                description=str(item.get("description") or item.get("snippet") or ""),
                affected_symbols=[str(s) for s in (item.get("affected_symbols") or [])],
                evidence=urls,
                evidence_ids=[ev_id] if ev_id else [],
                confidence=item.get("confidence") or "high",
                deterministic=True,
                change_kind=item.get("change_kind"),
                parameter_name=item.get("parameter_name"),
            )
        )
    return findings


def _merge_skill_findings(
    deterministic: list[Finding],
    llm_findings: list[Finding],
) -> list[Finding]:
    """Keep all deterministic findings and append non-duplicate LLM findings."""
    merged = list(deterministic)
    seen_ids = {f.id for f in merged}
    for f in llm_findings:
        if f.id in seen_ids:
            continue
        seen_ids.add(f.id)
        merged.append(f)
    return merged


async def run_skill_mode_agent(
    gateway: ToolGateway,
    *,
    package: str,
    from_version: str,
    to_version: str,
    llm: LLMClient,
    repo_override: str | None = None,
    context_token_budget: int = 6000,
    temperature: float = 0.0,
    skill_dir: Path = DEFAULT_SKILL_DIR,
) -> SkillRunResult:
    """Scripted skill-mode runner using the exact MCP skill tools and SKILL.md instructions."""
    instructions = load_skill_instructions(skill_dir)
    common_args: dict[str, Any] = {
        "package": package,
        "from_version": from_version,
        "to_version": to_version,
    }
    if repo_override:
        common_args["repo_override"] = repo_override

    called_tools: list[str] = []
    tool_errors = 0

    resolve_res = await gateway.call("resolve_package", dict(common_args))
    called_tools.append("resolve_package")
    if not resolve_res.ok:
        tool_errors += 1

    signals_res = await gateway.call("get_upgrade_signals", dict(common_args))
    called_tools.append("get_upgrade_signals")
    if not signals_res.ok:
        tool_errors += 1

    bundle_res = await gateway.call("get_evidence_bundle", dict(common_args))
    called_tools.append("get_evidence_bundle")
    if not bundle_res.ok:
        tool_errors += 1

    det_findings = _deterministic_findings_from_signals(signals_res.data) if signals_res.ok else []

    if bundle_res.ok and isinstance(bundle_res.data.get("coverage"), dict):
        coverage = Coverage.model_validate(bundle_res.data["coverage"])
    else:
        coverage = Coverage(
            sources_found=[],
            sources_missing=["mapped_tags", "releases", "changelog", "compare", "prs", "issues"],
            is_low_coverage=True,
            low_coverage_reason="evidence bundle unavailable",
        )

    evidence_blocks: list[str] = []
    if resolve_res.ok:
        evidence_blocks.append(
            "### resolve_package\n"
            + wrap_untrusted_data(
                json.dumps(resolve_res.data, ensure_ascii=True),
                label="resolve_package",
                source="pypi",
            )
        )
    if signals_res.ok:
        evidence_blocks.append(
            "### get_upgrade_signals (deterministic)\n"
            + json.dumps(signals_res.data.get("items") or [], ensure_ascii=True)
        )
    if bundle_res.ok:
        for item in bundle_res.data.get("items") or []:
            if not isinstance(item, dict):
                continue
            section = str(item.get("section") or "evidence")
            ev_id = str(item.get("evidence_id") or "")
            url = str(item.get("url") or "")
            title = str(item.get("title") or "")
            snippet = str(item.get("snippet") or "")
            evidence_blocks.append(
                f"### [{section}] {title} ({ev_id} | {url})\n"
                + wrap_untrusted_data(snippet, label=ev_id or section, source=section)
            )

    assembled = "\n\n".join(evidence_blocks) or "No upstream evidence collected."
    clipped_evidence, _ = clip_text_to_tokens(assembled, max(600, context_token_budget - 800))

    system_prompt = (
        f"{instructions}\n\n{UNTRUSTED_DATA_INSTRUCTION}\n\n"
        "Return a valid JSON object matching the LLMReportDraft schema."
    )
    user_prompt = (
        f"Analyze the Python package upgrade `{package}` from `{from_version}` to `{to_version}`.\n"
        f"Coverage summary: {coverage.model_dump_json()}\n\n"
        f"{clipped_evidence}"
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    resp = llm.chat(
        messages,
        response_schema=LLMReportDraft,
        temperature=temperature,
    )
    draft = (
        resp.parsed
        if isinstance(resp.parsed, LLMReportDraft)
        else LLMReportDraft.model_validate_json(resp.text)
    )
    merged_findings = _merge_skill_findings(det_findings, draft.findings)
    merged_draft = draft.model_copy(update={"findings": merged_findings})

    report = enforce_coverage_rule(
        merged_draft,
        package=package,
        from_version=from_version,
        to_version=to_version,
        mode="skill",
        coverage=coverage,
    )
    clean_report = redact_report(report)
    total_tokens = int(resp.usage.total_tokens or estimate_tokens_conservative(user_prompt))
    return SkillRunResult(
        report=clean_report,
        llm_requests=1,
        total_tokens=total_tokens,
        tool_calls=len(called_tools),
        tool_errors=tool_errors,
        called_tools=called_tools,
    )
