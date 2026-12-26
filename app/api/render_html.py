from __future__ import annotations

import html
from urllib.parse import urlparse

from app.report.schema import UpgradeReport, Verdict
from app.report.signals_only import (
    SIGNALS_ONLY_NOT_ANALYZED_NOTE,
    SIGNALS_ONLY_REGRESSIONS_NOTE,
    split_signals_only_sources,
)

_VERDICT_COLORS: dict[Verdict, str] = {
    "low": "#2e7d32",
    "medium": "#b26a00",
    "high": "#c62828",
    "unknown": "#546e7a",
}


def _safe_href(url: str) -> str | None:
    cleaned = url.strip()
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return html.escape(cleaned, quote=True)


def render_verdict_badge_svg(
    *,
    verdict: Verdict,
    date_label: str,
    label: str = "upgrade risk",
    mode: str = "agent",
) -> str:
    """Render a shields-style static SVG badge with verdict, mode note, and YYYY-MM-DD date."""
    safe_label = html.escape(label, quote=True)
    is_signals_only = mode == "signals-only"
    if is_signals_only:
        right_text = f"{verdict} · signals-only ({date_label[:10]})"
        accessible_title = (
            f"{label}: {verdict} ({date_label[:10]}) - {SIGNALS_ONLY_NOT_ANALYZED_NOTE}"
        )
    else:
        right_text = f"{verdict} ({date_label[:10]})"
        accessible_title = f"{label}: {right_text}"
    safe_right = html.escape(right_text, quote=True)
    safe_title = html.escape(accessible_title, quote=True)
    color = _VERDICT_COLORS.get(verdict, "#546e7a")

    left_width = max(78, len(label) * 7 + 16)
    right_width = max(96, len(right_text) * 7 + 16)
    total_width = left_width + right_width
    left_x = left_width // 2
    right_x = left_width + right_width // 2

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{total_width}" height="20" '
        f'role="img" aria-label="{safe_title}">'
        f"<title>{safe_title}</title>"
        f'<linearGradient id="s" x2="0" y2="100%">'
        f'<stop offset="0" stop-color="#bbb" stop-opacity=".1"/>'
        f'<stop offset="1" stop-opacity=".1"/>'
        f"</linearGradient>"
        f'<clipPath id="r"><rect width="{total_width}" height="20" rx="3" fill="#fff"/></clipPath>'
        f'<g clip-path="url(#r)">'
        f'<rect width="{left_width}" height="20" fill="#555"/>'
        f'<rect x="{left_width}" width="{right_width}" height="20" fill="{color}"/>'
        f'<rect width="{total_width}" height="20" fill="url(#s)"/>'
        f"</g>"
        f'<g fill="#fff" text-anchor="middle" '
        f'font-family="Verdana,Geneva,DejaVu Sans,sans-serif" font-size="11">'
        f'<text x="{left_x}" y="14">{safe_label}</text>'
        f'<text x="{right_x}" y="14">{safe_right}</text>'
        f"</g></svg>"
    )


def render_report_html(
    report: UpgradeReport,
    *,
    report_id: str,
    generated_at: str,
) -> str:
    """Render a safe, self-contained HTML permalink page with zero inline scripts."""
    title = html.escape(f"{report.package} {report.from_version} -> {report.to_version}")
    verdict = html.escape(report.verdict.upper())
    verdict_color = _VERDICT_COLORS.get(report.verdict, "#546e7a")
    summary = html.escape(report.summary)
    safe_id = html.escape(report_id, quote=True)
    safe_date = html.escape(generated_at[:10])
    mode_str = html.escape(report.mode)

    finding_rows: list[str] = []
    for f in report.findings:
        desc = html.escape(f.description)
        cat = html.escape(f.category)
        sev = html.escape(f.severity)
        fid = html.escape(f.id)
        syms = ", ".join(html.escape(s) for s in f.affected_symbols[:6])
        links = []
        for u in f.evidence[:5]:
            href = _safe_href(u)
            if href:
                links.append(f'<a href="{href}" rel="noopener noreferrer">{href}</a>')
        links_html = "<br>".join(links) if links else "<em>none</em>"
        finding_rows.append(
            f"<li><strong>[{fid}] ({sev} / {cat})</strong> {desc}"
            + (f"<br><small>Symbols: <code>{syms}</code></small>" if syms else "")
            + f"<br><small>Evidence: {links_html}</small></li>"
        )
    findings_html = (
        f"<ul>{''.join(finding_rows)}</ul>"
        if finding_rows
        else "<p>No breaking findings reported.</p>"
    )

    if report.mode == "signals-only" and not report.regressions:
        regressions_html = f"<p>{html.escape(SIGNALS_ONLY_REGRESSIONS_NOTE)}</p>"
    elif report.regressions:
        reg_rows: list[str] = []
        for reg in report.regressions:
            href = _safe_href(reg.url)
            link_part = f' (<a href="{href}" rel="noopener noreferrer">{href}</a>)' if href else ""
            reg_rows.append(
                f"<li><strong>[{html.escape(reg.status)}]</strong> "
                f"{html.escape(reg.summary)}{link_part}</li>"
            )
        regressions_html = f"<ul>{''.join(reg_rows)}</ul>"
    else:
        regressions_html = "<p>No post-release regressions reported.</p>"

    steps_html = (
        "<ol>" + "".join(f"<li>{html.escape(s)}</li>" for s in report.recommended_steps) + "</ol>"
        if report.recommended_steps
        else "<p>None.</p>"
    )

    if report.mode == "signals-only":
        analyzed, collected_unread, not_collected = split_signals_only_sources(report.coverage)
        cov_parts = [
            f"<strong>Sources analyzed (deterministic):</strong> {html.escape(', '.join(analyzed))}"
        ]
        if collected_unread:
            cov_parts.append(
                f"<strong>Collected, not analyzed (unread):</strong> "
                f"{html.escape(', '.join(collected_unread))}"
            )
        if not_collected:
            cov_parts.append(
                f"<strong>Sources not collected:</strong> {html.escape(', '.join(not_collected))}"
            )
        coverage_html = f"<p>{'<br>'.join(cov_parts)}</p>"
    else:
        found_src = html.escape(", ".join(report.coverage.sources_found) or "none")
        missing_src = html.escape(", ".join(report.coverage.sources_missing) or "none")
        coverage_html = (
            f"<p><strong>Sources found:</strong> {found_src}<br>"
            f"<strong>Sources missing:</strong> {missing_src}</p>"
        )

    signals_banner = ""
    if report.mode == "signals-only":
        signals_banner = (
            '<div class="notice"><strong>Signals-only report:</strong> '
            f"{html.escape(SIGNALS_ONLY_NOT_ANALYZED_NOTE)}</div>"
        )

    not_found_items = list(report.not_found)
    if report.mode == "signals-only" and not any(
        "not analyzed" in item.lower() for item in not_found_items
    ):
        not_found_items.insert(0, SIGNALS_ONLY_NOT_ANALYZED_NOTE)
    not_found_html = (
        "<ul>" + "".join(f"<li>{html.escape(n)}</li>" for n in not_found_items) + "</ul>"
        if not_found_items
        else "<p>None.</p>"
    )

    return (
        "<!DOCTYPE html>"
        '<html lang="en"><head><meta charset="utf-8">'
        f"<title>Upgrade Risk: {title}</title>"
        "<style>"
        "body{font-family:system-ui,-apple-system,sans-serif;max-width:860px;margin:2rem auto;"
        "padding:0 1rem;line-height:1.5;color:#1f2937;}"
        f".badge{{display:inline-block;padding:.2rem .6rem;border-radius:4px;color:#fff;"
        f"background:{verdict_color};font-weight:600;}}"
        ".notice{background:#fff7ed;border-left:4px solid #b26a00;padding:.75rem 1rem;"
        "margin:1rem 0;border-radius:4px;}"
        "code{background:#f3f4f6;padding:.1rem .3rem;border-radius:3px;}"
        "li{margin-bottom:.75rem;}"
        "</style></head><body>"
        f"<h1>Upgrade Risk Report: {title}</h1>"
        f'<p><span class="badge">{verdict}</span> '
        f"<span>Mode: <code>{mode_str}</code> &middot; Date: {safe_date} &middot; "
        f'<a href="/badge/{safe_id}.svg">Badge SVG</a></span></p>'
        f"{signals_banner}"
        f"<h2>Summary</h2><p>{summary}</p>"
        f"<h2>Findings ({len(report.findings)})</h2>{findings_html}"
        f"<h2>Post-Release Regressions</h2>{regressions_html}"
        f"<h2>Recommended Steps</h2>{steps_html}"
        f"<h2>Coverage</h2>{coverage_html}"
        f"<h2>Not Found / Not Analyzed</h2>{not_found_html}"
        "</body></html>"
    )
