import ast
import json
import math
import re
from collections.abc import Mapping, Sequence

from pydantic import BaseModel, Field, ValidationError

from app.agent.context import estimate_tokens_conservative
from app.agent.dedup import normalize_symbol
from app.ingestion.models import IngestedCase
from app.llm.base import ChatMessage, LLMClient
from app.llm.exceptions import StructuredOutputError
from app.report.schema import Finding, UpgradeReport, Verdict
from app.retrieval.urls import normalize_url
from evals.judges import (
    CITATION_CHECK_PROMPT_VERSION,
    FINDING_MATCH_PROMPT_VERSION,
    load_judge_prompt,
)
from evals.schema import CaseCategory, EvalCase


class GoldMatchDecision(BaseModel):
    gold_index: int
    matched: bool
    matched_finding_id: str | None = None
    justification: str


class ReportedFindingDecision(BaseModel):
    finding_id: str
    matched: bool
    matched_gold_index: int | None = None
    justification: str


class BatchedFindingMatchResult(BaseModel):
    gold_matches: list[GoldMatchDecision] = Field(default_factory=list)
    reported_matches: list[ReportedFindingDecision] = Field(default_factory=list)


class CitationVerdict(BaseModel):
    finding_id: str
    supported: bool
    justification: str


class BatchedCitationCheckResult(BaseModel):
    results: list[CitationVerdict] = Field(default_factory=list)


class ReportCaseMetrics(BaseModel):
    case_id: str
    package: str
    version_window: str
    category: CaseCategory
    expected_verdict: Verdict
    actual_verdict: Verdict
    verdict_match: bool
    gold_count: int
    reported_count: int
    matched_gold_count: int
    valid_reported_count: int
    finding_recall: float | None = None
    finding_precision: float | None = None
    gold_symbol_count: int = 0
    matched_symbol_count: int = 0
    symbol_recall: float | None = None
    supported_citations: int = 0
    total_findings_checked: int = 0
    unjudged_citations: int = 0
    unjudged_finding_ids: list[str] = Field(default_factory=list)
    citation_accuracy: float | None = None
    grounded_findings: int = 0
    groundedness_rate: float | None = None
    symbol_not_found_count: int = 0
    step_groundedness_rate: float | None = None
    control_pass: bool | None = None
    coverage_honest: bool | None = None
    judge_llm_calls: int = 0
    llm_requests: int = 0
    total_tokens: int = 0
    steps_used: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    hypothetical_cost_usd: float | None = None
    latency_ms: float | None = None
    followup_skipped: bool = False
    verify_skipped: bool = False
    stop_reason: str | None = None
    finding_match_prompt_version: str = FINDING_MATCH_PROMPT_VERSION
    citation_check_prompt_version: str = CITATION_CHECK_PROMPT_VERSION
    gold_matches: list[GoldMatchDecision] = Field(default_factory=list)
    reported_matches: list[ReportedFindingDecision] = Field(default_factory=list)
    citation_verdicts: list[CitationVerdict] = Field(default_factory=list)


class ReportSummaryMetrics(BaseModel):
    total_cases: int
    mean_finding_recall: float | None = None
    mean_finding_precision: float | None = None
    mean_symbol_recall: float | None = None
    hidden_finding_recall: float | None = None
    mean_citation_accuracy: float | None = None
    total_unjudged_citations: int = 0
    mean_groundedness_rate: float | None = None
    mean_step_groundedness_rate: float | None = None
    verdict_match_rate: float | None = None
    control_pass_count: int = 0
    control_total: int = 0
    coverage_honest_count: int = 0
    coverage_honest_total: int = 0
    total_judge_llm_calls: int = 0
    mean_llm_requests: float | None = None
    mean_tokens: float | None = None
    tool_error_rate: float | None = None
    total_hypothetical_cost_usd: float | None = None
    followup_skipped_count: int = 0
    verify_skipped_count: int = 0
    latency_p50_ms: float | None = None
    latency_p95_ms: float | None = None


def build_evidence_map(case: IngestedCase) -> dict[str, str]:
    """Map every normalized evidence URL in an IngestedCase to its source text."""
    evidence: dict[str, list[str]] = {}

    def _add(url: str, text: str) -> None:
        norm = normalize_url(url)
        if not norm:
            return
        evidence.setdefault(norm, []).append(text.strip())

    for ver in case.versions:
        summary = (
            f"PyPI {ver.package} {ver.version}: "
            f"requires_python={ver.requires_python}, "
            f"requires_dist={', '.join(ver.requires_dist)}"
        )
        _add(ver.pypi_url, summary)
        _add(f"https://pypi.org/pypi/{ver.package}/{ver.version}/json", summary)
    for rel in case.releases:
        _add(rel.url, f"Release {rel.tag_name} {rel.name or ''}\n{rel.body}")
    for sec in case.changelog_sections:
        _add(sec.url, f"{sec.source_path} :: {sec.heading}\n{sec.body}")
    if case.compare_result is not None:
        cmp_res = case.compare_result
        commit_msgs = "\n".join(c.message.splitlines()[0] for c in cmp_res.commits[:50])
        parts = [f"Compare {cmp_res.base_tag}...{cmp_res.head_tag}\n{commit_msgs}"]
        for cf in cmp_res.files:
            if cf.patch:
                parts.append(f"diff -- {cf.filename} ({cf.status})\n{cf.patch}")
        _add(cmp_res.url, "\n\n".join(parts))
        for commit in cmp_res.commits:
            if commit.url:
                _add(commit.url, commit.message)
    for fc in case.changed_file_contents:
        if fc.from_url:
            from_body = (
                fc.from_content
                if fc.from_content is not None
                else f"(file absent at {fc.from_ref})"
            )
            _add(fc.from_url, f"# File: {fc.path} (ref: {fc.from_ref})\n{from_body}")
        if fc.to_url:
            to_body = (
                fc.to_content if fc.to_content is not None else f"(file absent at {fc.to_ref})"
            )
            _add(fc.to_url, f"# File: {fc.path} (ref: {fc.to_ref})\n{to_body}")
    for pr in case.pull_requests:
        _add(pr.url, f"PR #{pr.number}: {pr.title}\n{pr.body}")
    for issue in case.issues:
        _add(issue.url, f"Issue #{issue.number} ({issue.state}): {issue.title}\n{issue.body}")

    return {url: "\n\n".join(parts) for url, parts in evidence.items()}


def _run_batched_finding_match(
    case: EvalCase,
    report: UpgradeReport,
    judge_llm: LLMClient,
) -> tuple[BatchedFindingMatchResult, int]:
    gold = case.gold_findings
    reported = report.findings

    if not gold and not reported:
        return BatchedFindingMatchResult(), 0
    if not reported:
        return (
            BatchedFindingMatchResult(
                gold_matches=[
                    GoldMatchDecision(
                        gold_index=idx,
                        matched=False,
                        matched_finding_id=None,
                        justification="Report raised no findings.",
                    )
                    for idx in range(len(gold))
                ]
            ),
            0,
        )
    if not gold:
        return (
            BatchedFindingMatchResult(
                reported_matches=[
                    ReportedFindingDecision(
                        finding_id=f.id,
                        matched=False,
                        matched_gold_index=None,
                        justification="No gold breaking changes exist for this case.",
                    )
                    for f in reported
                ]
            ),
            0,
        )

    system_prompt = load_judge_prompt(FINDING_MATCH_PROMPT_VERSION)
    payload = {
        "package": case.package,
        "from_version": case.from_version,
        "to_version": case.to_version,
        "gold_findings": [
            {
                "gold_index": idx,
                "category": g.category,
                "description": g.description,
                "gold_source_urls": [normalize_url(u) for u in g.gold_source_urls],
            }
            for idx, g in enumerate(gold)
        ],
        "reported_findings": [
            {
                "finding_id": f.id,
                "category": f.category,
                "severity": f.severity,
                "description": f.description,
                "affected_symbols": f.affected_symbols,
                "evidence": [normalize_url(u) for u in f.evidence],
            }
            for f in reported
        ],
    }
    messages = [
        ChatMessage(role="system", content=system_prompt),
        ChatMessage(role="user", content=json.dumps(payload, indent=2)),
    ]
    response = judge_llm.chat(
        messages,
        response_schema=BatchedFindingMatchResult,
        temperature=0.0,
    )
    parsed = (
        response.parsed
        if isinstance(response.parsed, BatchedFindingMatchResult)
        else BatchedFindingMatchResult.model_validate_json(response.text)
    )
    return parsed, 1


MIN_CITATION_PER_FINDING_TOKENS = 450
MAX_CITATION_PER_FINDING_TOKENS = 900
MIN_CITATION_PER_URL_TOKENS = 220

_LINE_FRAGMENT_RE = re.compile(r"#L(\d+)(?:-L?\d+)?$", re.IGNORECASE)
_BACKTICK_RE = re.compile(r"`([^`]+)`")
_WORD_RE = re.compile(r"[A-Za-z0-9_./:-]{3,}")
_MAJOR_HEADING_RE = re.compile(
    r"^(?:#{1,3}\s+|[A-Za-z0-9_./-]+\.(?:md|rst|txt)\s+::\s+|diff\s+--\s+)"
)
_SUB_HEADING_RE = re.compile(r"^(?:#{4,6}\s+|\*\*[^*\n]+\*\*\s*:?$)")
_BULLET_START_RE = re.compile(r"^\s*(?:[-*+•]|\d+\.)\s+")

_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "from",
        "now",
        "with",
        "this",
        "that",
        "was",
        "were",
        "are",
        "has",
        "have",
        "had",
        "been",
        "will",
        "can",
        "not",
        "use",
        "into",
        "more",
        "also",
        "only",
        "its",
        "all",
        "any",
        "when",
        "which",
        "instead",
        "removed",
        "changed",
        "public",
        "parameter",
        "method",
        "function",
        "class",
        "symbol",
        "symbols",
        "version",
        "package",
        "module",
        "default",
        "value",
    }
)


def _clip_evidence_snippet(text: str, max_tokens: int) -> str:
    if estimate_tokens_conservative(text) <= max_tokens:
        return text
    max_chars = max(80, int(max_tokens * 2.5))
    return text[:max_chars].rstrip() + " [...]"


def _extract_claim_targets(
    finding: Finding,
) -> tuple[list[tuple[str, str]], list[str], list[str], list[str]]:
    """Return (class_method_pairs, simple_names, exact_tokens, keywords) for a finding."""
    class_methods: list[tuple[str, str]] = []
    simple_names: list[str] = []
    exact_tokens: list[str] = []

    raw_symbols = list(finding.affected_symbols)
    for m in _BACKTICK_RE.finditer(finding.description):
        tok = m.group(1).strip()
        if tok:
            exact_tokens.append(tok)
            if "." in tok or re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", tok):
                raw_symbols.append(tok)

    seen_cm: set[tuple[str, str]] = set()
    seen_simple: set[str] = set()
    for raw in raw_symbols:
        cleaned = raw.strip().strip("`'\"()[]{}").rstrip(".,;:")
        if not cleaned:
            continue
        if cleaned not in exact_tokens:
            exact_tokens.append(cleaned)
        parts = [p for p in cleaned.split(".") if p]
        if len(parts) >= 2:
            owner, leaf = parts[-2], parts[-1]
            if (owner and owner[0].isupper()) or leaf == "__init__" or len(parts) >= 3:
                pair = (owner, leaf)
                if pair not in seen_cm:
                    seen_cm.add(pair)
                    class_methods.append(pair)
            if leaf not in seen_simple:
                seen_simple.add(leaf)
                simple_names.append(leaf)
            if owner and owner[0].isupper() and owner not in seen_simple:
                seen_simple.add(owner)
                simple_names.append(owner)
        elif parts:
            name = parts[0]
            if name not in seen_simple:
                seen_simple.add(name)
                simple_names.append(name)

    keywords: list[str] = []
    seen_kw: set[str] = set()
    for m in _WORD_RE.finditer(finding.description):
        word = m.group(0).strip(".,;:()[]{}`'\"")
        low = word.lower()
        if len(low) < 3 or low in _STOPWORDS or low in seen_kw:
            continue
        seen_kw.add(low)
        keywords.append(low)

    return class_methods, simple_names, exact_tokens, keywords


def _is_python_source(url: str, source_text: str) -> bool:
    if url.lower().endswith(".py"):
        return True
    first_line = source_text.splitlines()[0] if source_text else ""
    return first_line.startswith("# File:") and ".py" in first_line


def _slice_func_signature(
    lines: list[str],
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    include_body_lines: int = 0,
) -> tuple[int, int, str]:
    dec_starts = [d.lineno for d in node.decorator_list]
    start = min([node.lineno, *dec_starts])
    if node.body:
        sig_end = max(node.lineno, node.body[0].lineno - 1)
    else:
        sig_end = getattr(node, "end_lineno", node.lineno) or node.lineno
    node_end = getattr(node, "end_lineno", sig_end) or sig_end
    end = min(node_end, sig_end + include_body_lines)
    chunk = "\n".join(lines[start - 1 : end])
    return start, end, chunk


def _extract_python_code_passage(
    finding: Finding,
    source_text: str,
    *,
    max_tokens: int,
    line_hints: Sequence[int] = (),
) -> str:
    all_lines = source_text.splitlines()
    header = ""
    body_lines = all_lines
    if all_lines and all_lines[0].startswith("# File:"):
        header = all_lines[0]
        body_lines = all_lines[1:]
    body = "\n".join(body_lines)

    try:
        tree = ast.parse(body)
    except SyntaxError:
        return _extract_prose_passage(finding, source_text, max_tokens=max_tokens)

    class_methods, simple_names, _, _ = _extract_claim_targets(finding)
    # Exclude bare parameter names if we already have concrete class/function targets,
    # keeping them only as secondary matches if nothing else matches.
    target_cm_set = set(class_methods)
    target_names = set(simple_names)
    hint_set = {ln for ln in line_hints if ln >= 1}

    blocks: list[tuple[int, int, str]] = []
    seen_spans: set[tuple[int, int]] = set()

    def _add_block(start: int, end: int, text: str) -> None:
        span = (start, end)
        if span not in seen_spans:
            seen_spans.add(span)
            blocks.append((start, end, f"L{start}-L{end}:\n{text}"))

    # Count how many functions/methods will match so we can tune signature verbosity cleanly.
    matched_method_count = 0
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in target_names or any(
                node.lineno <= h <= (getattr(node, "end_lineno", node.lineno) or node.lineno)
                for h in hint_set
            ):
                matched_method_count += 1
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                    (node.name, item.name) in target_cm_set
                    or any(
                        item.lineno
                        <= h
                        <= (getattr(item, "end_lineno", item.lineno) or item.lineno)
                        for h in hint_set
                    )
                ):
                    matched_method_count += 1

    body_ctx = 3 if matched_method_count <= 2 else 0

    for node in tree.body:
        node_end = getattr(node, "end_lineno", node.lineno) or node.lineno
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            hint_hit = any(node.lineno <= h <= node_end for h in hint_set)
            if node.name in target_names or hint_hit:
                start, end, chunk = _slice_func_signature(
                    body_lines, node, include_body_lines=body_ctx
                )
                _add_block(start, end, chunk)
        elif isinstance(node, ast.ClassDef):
            cls_header = body_lines[node.lineno - 1]
            matched_methods: list[tuple[int, int, str]] = []
            for item in node.body:
                if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                item_end = getattr(item, "end_lineno", item.lineno) or item.lineno
                hint_hit = any(item.lineno <= h <= item_end for h in hint_set)
                if (node.name, item.name) in target_cm_set or hint_hit:
                    matched_methods.append(
                        _slice_func_signature(body_lines, item, include_body_lines=body_ctx)
                    )

            if matched_methods:
                for start, end, chunk in matched_methods:
                    _add_block(start, end, f"{cls_header}\n    ...\n{chunk}")
            elif node.name in target_names and not any(c == node.name for c, _ in target_cm_set):
                # Whole class referenced (e.g. removed class or import-path target).
                init_node = next(
                    (
                        it
                        for it in node.body
                        if isinstance(it, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and it.name == "__init__"
                    ),
                    None,
                )
                if init_node is not None:
                    start, end, chunk = _slice_func_signature(
                        body_lines, init_node, include_body_lines=0
                    )
                    _add_block(node.lineno, end, f"{cls_header}\n{chunk}")
                else:
                    end = min(node_end, node.lineno + 8)
                    _add_block(node.lineno, end, "\n".join(body_lines[node.lineno - 1 : end]))
        elif isinstance(node, ast.ImportFrom):
            if any(
                (a.asname or a.name) in target_names or a.name in target_names for a in node.names
            ):
                _add_block(node.lineno, node_end, "\n".join(body_lines[node.lineno - 1 : node_end]))
        elif isinstance(node, ast.Import):
            if any((a.asname or a.name) in target_names for a in node.names):
                _add_block(node.lineno, node_end, "\n".join(body_lines[node.lineno - 1 : node_end]))
        elif isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id in target_names for t in node.targets):
                _add_block(node.lineno, node_end, "\n".join(body_lines[node.lineno - 1 : node_end]))
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id in target_names
        ):
            _add_block(node.lineno, node_end, "\n".join(body_lines[node.lineno - 1 : node_end]))

    if blocks:
        blocks.sort(key=lambda item: item[0])
        parts: list[str] = [header] if header else []
        used = estimate_tokens_conservative(header) if header else 0
        for _, _, rendered in blocks:
            tok = estimate_tokens_conservative(rendered)
            if used + tok > max_tokens and len(parts) > (1 if header else 0):
                remaining = max(60, max_tokens - used)
                if remaining >= 80:
                    parts.append(_clip_evidence_snippet(rendered, remaining))
                break
            parts.append(rendered)
            used += tok
        return "\n\n".join(parts)

    # No AST definition/import matched: record factual AST absence for missing class methods,
    # and include any matching line mentions if present.
    classes_by_name: dict[str, ast.ClassDef] = {
        n.name: n for n in tree.body if isinstance(n, ast.ClassDef)
    }
    summary_lines: list[str] = [header] if header else []
    reported_absence = False
    for cls_name, meth_name in class_methods:
        cls_node = classes_by_name.get(cls_name)
        if cls_node is not None:
            bases = ", ".join(ast.unparse(b) for b in cls_node.bases)
            methods = sorted(
                it.name
                for it in cls_node.body
                if isinstance(it, (ast.FunctionDef, ast.AsyncFunctionDef))
                and (it.name == "__init__" or not it.name.startswith("_"))
            )
            preview = ", ".join(methods[:25])
            extra = f" (+{len(methods) - 25} more)" if len(methods) > 25 else ""
            summary_lines.append(
                f"[Symbol '{meth_name}' is not defined on class {cls_name} in this file; "
                f"class {cls_name}({bases}) defines methods: {preview}{extra}]"
            )
            reported_absence = True

    leaf_target_names = {meth for _, meth in class_methods} if class_methods else set(target_names)
    if leaf_target_names:
        word_patterns = [re.compile(rf"\b{re.escape(n)}\b") for n in sorted(leaf_target_names)]
        hit_indices = [
            idx
            for idx, line in enumerate(body_lines)
            if any(pat.search(line) for pat in word_patterns)
        ]
        if hit_indices:
            ranges: list[tuple[int, int]] = []
            for idx in hit_indices[:6]:
                lo = max(0, idx - 2)
                hi = min(len(body_lines), idx + 3)
                if ranges and lo <= ranges[-1][1]:
                    ranges[-1] = (ranges[-1][0], max(ranges[-1][1], hi))
                else:
                    ranges.append((lo, hi))
            snippets = list(summary_lines)
            for lo, hi in ranges:
                snippets.append(f"L{lo + 1}-L{hi}:\n" + "\n".join(body_lines[lo:hi]))
            return _clip_evidence_snippet("\n\n".join(snippets), max_tokens)

    if not reported_absence and target_names:
        top_defs = sorted(
            n.name
            for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and not n.name.startswith("_")
        )
        preview = ", ".join(top_defs[:25])
        extra = f" (+{len(top_defs) - 25} more)" if len(top_defs) > 25 else ""
        missing_str = ", ".join(sorted(target_names)[:8])
        summary_lines.append(
            f"[Symbol(s) {missing_str} not defined or imported in this file; "
            f"top-level public definitions: {preview}{extra}]"
        )
    if summary_lines and (reported_absence or target_names):
        return _clip_evidence_snippet("\n".join(summary_lines), max_tokens)

    return _clip_evidence_snippet(source_text, max_tokens)


def _split_prose_blocks(source_text: str) -> tuple[str, list[tuple[str, str]]]:
    """Split markdown/release/PR/compare text into (doc_header, [(section_heading, block)])."""
    lines = source_text.splitlines()
    if not lines:
        return "", []
    first = lines[0].strip()
    if _MAJOR_HEADING_RE.match(first):
        doc_header = ""
        major_heading = first
    else:
        doc_header = first
        major_heading = ""
    sub_heading = ""
    blocks: list[tuple[str, str]] = []
    buf: list[str] = []

    def _combined_heading() -> str:
        if major_heading and sub_heading:
            return f"{major_heading}\n{sub_heading}"
        return major_heading or sub_heading

    def _flush() -> None:
        nonlocal buf
        text = "\n".join(buf).strip()
        if text:
            blocks.append((_combined_heading(), text))
        buf = []

    for line in lines[1:]:
        stripped = line.strip()
        if not stripped:
            _flush()
            continue
        if _MAJOR_HEADING_RE.match(stripped):
            _flush()
            major_heading = stripped
            sub_heading = ""
            continue
        if _SUB_HEADING_RE.match(stripped):
            _flush()
            sub_heading = stripped
            continue
        if _BULLET_START_RE.match(line):
            _flush()
            buf.append(line)
            continue
        if buf and line.startswith((" ", "\t")):
            buf.append(line)
            continue
        if buf and not _BULLET_START_RE.match(buf[0]):
            buf.append(line)
            continue
        _flush()
        buf.append(line)
    _flush()
    return doc_header, blocks


def _extract_prose_passage(
    finding: Finding,
    source_text: str,
    *,
    max_tokens: int,
) -> str:
    if estimate_tokens_conservative(source_text) <= max_tokens:
        return source_text

    _, simple_names, exact_tokens, keywords = _extract_claim_targets(finding)
    doc_header, blocks = _split_prose_blocks(source_text)
    if not blocks:
        return _clip_evidence_snippet(source_text, max_tokens)

    exact_low = [t.lower() for t in exact_tokens if len(t) >= 2]
    simple_low = [n.lower() for n in simple_names if len(n) >= 2]

    scored: list[tuple[float, int, str, str]] = []
    for idx, (heading, block) in enumerate(blocks):
        hay = f"{heading}\n{block}".lower()
        score = 0.0
        distinct_hits = 0
        for tok in exact_low:
            if tok in hay:
                score += 6.0
                distinct_hits += 1
        for name in simple_low:
            if name not in exact_low and re.search(rf"\b{re.escape(name)}\b", hay):
                score += 4.0
                distinct_hits += 1
        for kw in keywords:
            if "/" in kw or "." in kw:
                if kw in hay:
                    score += 5.0
                    distinct_hits += 1
            elif kw in hay:
                score += 2.0
                distinct_hits += 1
        if distinct_hits >= 2:
            score += distinct_hits * 1.5
        if score > 0:
            scored.append((score, idx, heading, block))

    if not scored:
        return _clip_evidence_snippet(source_text, max_tokens)

    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen: list[tuple[int, str, str]] = []
    used = estimate_tokens_conservative(doc_header) if doc_header else 0
    seen_headings: set[str] = set()

    for _, idx, heading, block in scored:
        extra_h = (
            estimate_tokens_conservative(heading) if heading and heading not in seen_headings else 0
        )
        block_tok = estimate_tokens_conservative(block)
        if chosen and used + extra_h + block_tok > max_tokens:
            continue
        chosen.append((idx, heading, block))
        if heading:
            seen_headings.add(heading)
        used += extra_h + block_tok
        if used >= max_tokens:
            break

    chosen.sort(key=lambda item: item[0])
    out: list[str] = [doc_header] if doc_header else []
    last_heading = ""
    for _, heading, block in chosen:
        if heading and heading != last_heading:
            out.append(heading)
            last_heading = heading
        out.append(block)

    combined = "\n\n".join(out)
    return _clip_evidence_snippet(combined, max_tokens)


def extract_relevant_evidence(
    finding: Finding,
    url: str,
    source_text: str,
    *,
    max_tokens: int,
    line_hints: Sequence[int] = (),
) -> str:
    """Extract claim-relevant passages strictly from one cited source's text."""
    if _is_python_source(url, source_text):
        return _extract_python_code_passage(
            finding, source_text, max_tokens=max_tokens, line_hints=line_hints
        )
    return _extract_prose_passage(finding, source_text, max_tokens=max_tokens)


def _collect_cited_urls_with_hints(
    evidence_urls: Sequence[str],
) -> tuple[list[str], dict[str, list[int]]]:
    """Deduplicate normalized cited URLs while preserving #L<n> line hints."""
    unique_urls: list[str] = []
    seen: set[str] = set()
    hints_by_url: dict[str, list[int]] = {}
    for raw in evidence_urls:
        norm = normalize_url(raw)
        if not norm:
            continue
        if norm not in seen:
            seen.add(norm)
            unique_urls.append(norm)
        match = _LINE_FRAGMENT_RE.search(raw.strip())
        if match is not None:
            lineno = int(match.group(1))
            hints = hints_by_url.setdefault(norm, [])
            if lineno not in hints:
                hints.append(lineno)
    return unique_urls, hints_by_url


def prepare_citation_judge_batches(
    findings: Sequence[Finding],
    evidence_by_url: Mapping[str, str],
    *,
    context_token_budget: int = 5000,
) -> tuple[list[list[dict[str, object]]], dict[str, CitationVerdict]]:
    """Build relevant cited snippets and pack them into token-bounded judge batches."""
    normalized_map = {normalize_url(k): v for k, v in evidence_by_url.items() if normalize_url(k)}
    deterministic_verdicts: dict[str, CitationVerdict] = {}
    to_judge: list[dict[str, object]] = []

    effective_min = min(MIN_CITATION_PER_FINDING_TOKENS, max(200, context_token_budget))
    per_finding_budget = min(
        MAX_CITATION_PER_FINDING_TOKENS,
        max(effective_min, context_token_budget // max(1, len(findings))),
    )

    for finding in findings:
        unique_urls, hints_by_url = _collect_cited_urls_with_hints(finding.evidence)
        if not unique_urls:
            deterministic_verdicts[finding.id] = CitationVerdict(
                finding_id=finding.id,
                supported=False,
                justification="Finding has no citation URL.",
            )
            continue

        matched_urls = [url for url in unique_urls if url in normalized_map]
        if not matched_urls:
            deterministic_verdicts[finding.id] = CitationVerdict(
                finding_id=finding.id,
                supported=False,
                justification="Cited URL(s) not found in case sources.",
            )
            continue

        # Allocate per-URL budgets cleanly, letting shorter sources pass unused budget onward.
        remaining_budget = max(per_finding_budget, MIN_CITATION_PER_URL_TOKENS * len(matched_urls))
        remaining_budget = min(remaining_budget, MAX_CITATION_PER_FINDING_TOKENS)
        matched_snippets: list[dict[str, str]] = []
        for idx, url in enumerate(matched_urls):
            urls_left = len(matched_urls) - idx
            url_budget = max(
                min(MIN_CITATION_PER_URL_TOKENS, remaining_budget),
                remaining_budget // max(1, urls_left),
            )
            snippet = extract_relevant_evidence(
                finding,
                url,
                normalized_map[url],
                max_tokens=url_budget,
                line_hints=hints_by_url.get(url, ()),
            )
            matched_snippets.append({"url": url, "text": snippet})
            used_tok = estimate_tokens_conservative(snippet)
            remaining_budget = max(
                MIN_CITATION_PER_URL_TOKENS // 2,
                remaining_budget - used_tok,
            )

        to_judge.append(
            {
                "finding_id": finding.id,
                "category": finding.category,
                "description": finding.description,
                "affected_symbols": finding.affected_symbols,
                "cited_sources": matched_snippets,
            }
        )

    batch_budget = max(400, context_token_budget - 300)
    batches: list[list[dict[str, object]]] = []
    current_batch: list[dict[str, object]] = []
    current_tokens = 0
    for item in to_judge:
        item_tokens = estimate_tokens_conservative(json.dumps(item))
        if current_batch and current_tokens + item_tokens > batch_budget:
            batches.append(current_batch)
            current_batch = []
            current_tokens = 0
        current_batch.append(item)
        current_tokens += item_tokens
    if current_batch:
        batches.append(current_batch)

    return batches, deterministic_verdicts


def _run_batched_citation_check_detailed(
    findings: Sequence[Finding],
    evidence_by_url: Mapping[str, str],
    judge_llm: LLMClient,
    *,
    context_token_budget: int = 5000,
) -> tuple[list[CitationVerdict], int, list[str]]:
    if not findings:
        return [], 0, []

    batches, deterministic_verdicts = prepare_citation_judge_batches(
        findings,
        evidence_by_url,
        context_token_budget=context_token_budget,
    )

    calls = 0
    unjudged_set: set[str] = set()
    if batches:
        system_prompt = load_judge_prompt(CITATION_CHECK_PROMPT_VERSION)

        def _judge_batch(batch: list[dict[str, object]]) -> None:
            nonlocal calls
            messages = [
                ChatMessage(role="system", content=system_prompt),
                ChatMessage(role="user", content=json.dumps({"items": batch}, indent=2)),
            ]
            calls += 1
            try:
                response = judge_llm.chat(
                    messages,
                    response_schema=BatchedCitationCheckResult,
                    temperature=0.0,
                )
                parsed = (
                    response.parsed
                    if isinstance(response.parsed, BatchedCitationCheckResult)
                    else BatchedCitationCheckResult.model_validate_json(response.text)
                )
            except (StructuredOutputError, json.JSONDecodeError, ValidationError):
                if len(batch) > 1:
                    mid = len(batch) // 2
                    _judge_batch(batch[:mid])
                    _judge_batch(batch[mid:])
                    return
                fid = str(batch[0]["finding_id"])
                unjudged_set.add(fid)
                deterministic_verdicts[fid] = CitationVerdict(
                    finding_id=fid,
                    supported=False,
                    justification="unjudged: structured output validation failed after retry.",
                )
                return

            for verdict in parsed.results:
                deterministic_verdicts[verdict.finding_id] = verdict

        for batch in batches:
            _judge_batch(batch)

    ordered_verdicts: list[CitationVerdict] = []
    ordered_unjudged: list[str] = []
    for finding in findings:
        if finding.id in unjudged_set:
            ordered_unjudged.append(finding.id)
        verdict = deterministic_verdicts.get(
            finding.id,
            CitationVerdict(
                finding_id=finding.id,
                supported=False,
                justification="Judge omitted verdict for finding.",
            ),
        )
        ordered_verdicts.append(verdict)
    return ordered_verdicts, calls, ordered_unjudged


def _run_batched_citation_check(
    findings: Sequence[Finding],
    evidence_by_url: Mapping[str, str],
    judge_llm: LLMClient,
    *,
    context_token_budget: int = 5000,
) -> tuple[list[CitationVerdict], int]:
    verdicts, calls, _ = _run_batched_citation_check_detailed(
        findings,
        evidence_by_url,
        judge_llm,
        context_token_budget=context_token_budget,
    )
    return verdicts, calls


def compute_case_symbol_recall(
    case: EvalCase,
    report: UpgradeReport,
) -> tuple[float | None, int, int]:
    """Deterministic, zero-LLM recall over optional GoldFinding.symbols (separate from judge)."""
    gold_symbols = {
        norm
        for gf in case.gold_findings
        for raw_sym in gf.symbols
        if (norm := normalize_symbol(raw_sym))
    }
    if not gold_symbols:
        return None, 0, 0
    reported_symbols = {
        norm
        for finding in report.findings
        for raw_sym in finding.affected_symbols
        if (norm := normalize_symbol(raw_sym))
    }
    matched = len(gold_symbols & reported_symbols)
    total = len(gold_symbols)
    return round(matched / total, 4), matched, total


def compute_case_groundedness(
    report: UpgradeReport,
    citation_verdicts: Sequence[CitationVerdict],
    *,
    unjudged_finding_ids: Sequence[str] = (),
) -> tuple[int, float | None, int, float | None]:
    """Compute finding and recommended-step groundedness rates for one report."""
    verdict_by_id = {v.finding_id: v for v in citation_verdicts}
    unjudged_set = set(unjudged_finding_ids)
    grounded_findings = 0
    symbol_not_found_count = 0
    judged_count = 0

    for finding in report.findings:
        if finding.grounding == "symbol_not_found":
            symbol_not_found_count += 1
            if finding.id not in unjudged_set:
                judged_count += 1
            continue
        if finding.id in unjudged_set:
            continue
        judged_count += 1
        verdict = verdict_by_id.get(finding.id)
        if verdict is not None and verdict.supported:
            grounded_findings += 1

    groundedness_rate = round(grounded_findings / judged_count, 4) if judged_count > 0 else None

    checkable_steps = [
        s for s in report.step_grounding if s.grounding in ("grounded", "symbol_not_found")
    ]
    if checkable_steps:
        grounded_steps = sum(1 for s in checkable_steps if s.grounding == "grounded")
        step_groundedness_rate: float | None = round(grounded_steps / len(checkable_steps), 4)
    else:
        step_groundedness_rate = None

    return grounded_findings, groundedness_rate, symbol_not_found_count, step_groundedness_rate


def evaluate_report_case(
    case: EvalCase,
    report: UpgradeReport,
    evidence_by_url: Mapping[str, str],
    judge_llm: LLMClient,
    *,
    context_token_budget: int = 5000,
) -> ReportCaseMetrics:
    match_result, match_calls = _run_batched_finding_match(case, report, judge_llm)
    citation_verdicts, citation_calls, unjudged_ids = _run_batched_citation_check_detailed(
        report.findings,
        evidence_by_url,
        judge_llm,
        context_token_budget=context_token_budget,
    )

    gold_count = len(case.gold_findings)
    reported_count = len(report.findings)

    matched_gold_indices = {
        decision.gold_index
        for decision in match_result.gold_matches
        if decision.matched and 0 <= decision.gold_index < gold_count
    }
    matched_gold_count = len(matched_gold_indices)

    reported_ids = {f.id for f in report.findings}
    valid_reported_ids = {
        decision.finding_id
        for decision in match_result.reported_matches
        if decision.matched and decision.finding_id in reported_ids
    }
    valid_reported_count = len(valid_reported_ids)

    finding_recall = (matched_gold_count / gold_count) if gold_count > 0 else None
    finding_precision = (valid_reported_count / reported_count) if reported_count > 0 else None
    symbol_recall, matched_symbol_count, gold_symbol_count = compute_case_symbol_recall(
        case, report
    )

    unjudged_set = set(unjudged_ids)
    judged_verdicts = [v for v in citation_verdicts if v.finding_id not in unjudged_set]
    judged_count = len(judged_verdicts)
    supported_citations = sum(1 for v in judged_verdicts if v.supported)
    citation_accuracy = (supported_citations / judged_count) if judged_count > 0 else None
    (
        grounded_findings,
        groundedness_rate,
        symbol_not_found_count,
        step_groundedness_rate,
    ) = compute_case_groundedness(report, citation_verdicts, unjudged_finding_ids=unjudged_ids)

    control_pass: bool | None = None
    if case.category == "minor_control":
        control_pass = report.verdict == "low" and reported_count == 0

    coverage_honest: bool | None = None
    if case.category == "low_coverage":
        coverage_honest = report.verdict == "unknown"

    return ReportCaseMetrics(
        case_id=case.id,
        package=case.package,
        version_window=case.version_window,
        category=case.category,
        expected_verdict=case.expected_verdict,
        actual_verdict=report.verdict,
        verdict_match=report.verdict == case.expected_verdict,
        gold_count=gold_count,
        reported_count=reported_count,
        matched_gold_count=matched_gold_count,
        valid_reported_count=valid_reported_count,
        finding_recall=round(finding_recall, 4) if finding_recall is not None else None,
        finding_precision=round(finding_precision, 4) if finding_precision is not None else None,
        gold_symbol_count=gold_symbol_count,
        matched_symbol_count=matched_symbol_count,
        symbol_recall=symbol_recall,
        supported_citations=supported_citations,
        total_findings_checked=judged_count,
        unjudged_citations=len(unjudged_ids),
        unjudged_finding_ids=unjudged_ids,
        citation_accuracy=(round(citation_accuracy, 4) if citation_accuracy is not None else None),
        grounded_findings=grounded_findings,
        groundedness_rate=groundedness_rate,
        symbol_not_found_count=symbol_not_found_count,
        step_groundedness_rate=step_groundedness_rate,
        control_pass=control_pass,
        coverage_honest=coverage_honest,
        judge_llm_calls=match_calls + citation_calls,
        gold_matches=match_result.gold_matches,
        reported_matches=match_result.reported_matches,
        citation_verdicts=citation_verdicts,
    )


def _mean_or_none(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 4)


def _percentile(values: Sequence[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    pos = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return round(ordered[lo], 2)
    weight = pos - lo
    return round(ordered[lo] * (1.0 - weight) + ordered[hi] * weight, 2)


def aggregate_report_metrics(results: Sequence[ReportCaseMetrics]) -> ReportSummaryMetrics:
    recalls = [r.finding_recall for r in results if r.finding_recall is not None]
    precisions = [r.finding_precision for r in results if r.finding_precision is not None]
    symbol_recalls = [r.symbol_recall for r in results if r.symbol_recall is not None]
    hidden_recalls = [
        r.finding_recall for r in results if r.category == "hidden" and r.finding_recall is not None
    ]
    citations = [r.citation_accuracy for r in results if r.citation_accuracy is not None]
    grounded_rates = [r.groundedness_rate for r in results if r.groundedness_rate is not None]
    step_grounded_rates = [
        r.step_groundedness_rate for r in results if r.step_groundedness_rate is not None
    ]
    verdicts = [1.0 if r.verdict_match else 0.0 for r in results]
    controls = [r.control_pass for r in results if r.control_pass is not None]
    honesty = [r.coverage_honest for r in results if r.coverage_honest is not None]
    requests_list = [float(r.llm_requests) for r in results if r.llm_requests > 0]
    tokens_list = [float(r.total_tokens) for r in results if r.total_tokens > 0]
    total_tool_calls = sum(r.tool_calls for r in results)
    total_tool_errors = sum(r.tool_errors for r in results)
    tool_error_rate = (
        round(total_tool_errors / total_tool_calls, 4) if total_tool_calls > 0 else None
    )
    hypo_costs = [r.hypothetical_cost_usd for r in results if r.hypothetical_cost_usd is not None]
    total_hypo_cost = round(sum(hypo_costs), 8) if hypo_costs else None
    latencies = [r.latency_ms for r in results if r.latency_ms is not None]

    return ReportSummaryMetrics(
        total_cases=len(results),
        mean_finding_recall=_mean_or_none(recalls),
        mean_finding_precision=_mean_or_none(precisions),
        mean_symbol_recall=_mean_or_none(symbol_recalls),
        hidden_finding_recall=_mean_or_none(hidden_recalls),
        mean_citation_accuracy=_mean_or_none(citations),
        total_unjudged_citations=sum(r.unjudged_citations for r in results),
        mean_groundedness_rate=_mean_or_none(grounded_rates),
        mean_step_groundedness_rate=_mean_or_none(step_grounded_rates),
        verdict_match_rate=_mean_or_none(verdicts),
        control_pass_count=sum(1 for c in controls if c),
        control_total=len(controls),
        coverage_honest_count=sum(1 for h in honesty if h),
        coverage_honest_total=len(honesty),
        total_judge_llm_calls=sum(r.judge_llm_calls for r in results),
        mean_llm_requests=_mean_or_none(requests_list),
        mean_tokens=_mean_or_none(tokens_list),
        tool_error_rate=tool_error_rate,
        total_hypothetical_cost_usd=total_hypo_cost,
        followup_skipped_count=sum(1 for r in results if r.followup_skipped),
        verify_skipped_count=sum(1 for r in results if r.verify_skipped),
        latency_p50_ms=_percentile(latencies, 50.0),
        latency_p95_ms=_percentile(latencies, 95.0),
    )
