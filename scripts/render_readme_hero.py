"""Render verbatim `repo-analyst scan` terminal output to a crisp PNG hero image.

Usage:
    uv run python scripts/render_readme_hero.py --input path/to/scan_output.txt
    uv run python scripts/render_readme_hero.py --run
"""

from __future__ import annotations

import argparse
import html
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_COMMAND = "repo-analyst scan examples/sample-httpx-app --to httpx==0.28.0"
DEFAULT_OUT = Path("docs/assets/hero-scan.png")
_URL_RE = re.compile(r"(https?://\S+)")


def _format_line(line: str) -> str:
    escaped = html.escape(line)
    if line.startswith("WARNING:"):
        return f'<span class="warn">{escaped}</span>'
    if line.strip().startswith("WARNING:"):
        return f'<span class="warn">{escaped}</span>'
    if line.strip().startswith("Verdict:"):
        return f'<span class="verdict">{escaped}</span>'
    if line.strip().startswith("Affected code lines"):
        return f'<span class="section-hit">{escaped}</span>'
    if line.strip().startswith("- client.py:") or re.match(r"^\s+-\s+\S+:\d+\s+\[", line):
        return f'<span class="hit-line">{escaped}</span>'
    if line.strip().startswith("Source:"):
        linked = _URL_RE.sub(r'<span class="url">\1</span>', escaped)
        return f'<span class="muted">{linked}</span>'
    if line.strip().startswith("Finding [HIGH]"):
        return f'<span class="finding">{escaped}</span>'
    if line.strip().startswith("No usage found"):
        return f'<span class="section-muted">{escaped}</span>'
    if line.startswith("Package:"):
        return f'<span class="pkg">{escaped}</span>'
    if line.startswith("Upgrade Risk Scan:"):
        return f'<span class="title">{escaped}</span>'
    return escaped


def build_terminal_html(command: str, output_text: str) -> str:
    """Wrap verbatim command and stdout in a dark terminal card HTML document."""
    rendered_lines = "\n".join(
        _format_line(line) for line in output_text.replace("\r\n", "\n").rstrip("\n").splitlines()
    )
    cmd_escaped = html.escape(command)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<style>
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0;
    padding: 0;
    background: #0a0a0a;
    font-family: "JetBrains Mono", "Cascadia Code", "Fira Code", Consolas, monospace;
    color: #e7e5e4;
    -webkit-font-smoothing: antialiased;
  }}
  .canvas {{
    width: 1120px;
    padding: 28px;
    background: radial-gradient(circle at 12% 0%, rgba(232, 101, 26, 0.16), transparent 46%),
                #0a0a0a;
  }}
  .window {{
    background: #111111;
    border: 1px solid #2a2a2a;
    border-radius: 12px;
    overflow: hidden;
    box-shadow: 0 18px 48px rgba(0, 0, 0, 0.65);
  }}
  .titlebar {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 12px 18px;
    background: #171717;
    border-bottom: 1px solid #262626;
    font-size: 12px;
    color: #a3a3a3;
  }}
  .dots {{
    display: flex;
    gap: 8px;
    align-items: center;
  }}
  .dot {{
    width: 11px;
    height: 11px;
    border-radius: 50%;
    background: #333333;
  }}
  .dot.accent {{
    background: #e8651a;
  }}
  .badge {{
    color: #e8651a;
    font-weight: 600;
    letter-spacing: 0.04em;
    text-transform: uppercase;
    font-size: 11px;
  }}
  .body {{
    padding: 20px 24px 24px 24px;
    font-size: 13px;
    line-height: 1.55;
  }}
  .prompt-line {{
    margin: 0 0 14px 0;
    padding-bottom: 12px;
    border-bottom: 1px solid #222222;
    color: #ffffff;
    font-weight: 600;
    white-space: pre-wrap;
    word-break: break-word;
  }}
  .prompt-char {{
    color: #e8651a;
    margin-right: 8px;
  }}
  pre {{
    margin: 0;
    white-space: pre-wrap;
    word-break: break-word;
    font-family: inherit;
    font-size: 12.5px;
    line-height: 1.52;
    color: #d4d4d4;
  }}
  .title {{ color: #ffffff; font-weight: 600; }}
  .pkg {{ color: #ffffff; font-weight: 700; }}
  .warn {{ color: #f59e0b; font-weight: 600; }}
  .verdict {{ color: #e8651a; font-weight: 700; }}
  .section-hit {{ color: #ffffff; font-weight: 700; }}
  .hit-line {{
    display: inline-block;
    background: rgba(232, 101, 26, 0.16);
    border-left: 3px solid #e8651a;
    padding: 2px 8px 2px 6px;
    color: #fff7ed;
    font-weight: 600;
    border-radius: 0 4px 4px 0;
  }}
  .finding {{ color: #fed7aa; }}
  .url {{ color: #fb923c; }}
  .section-muted {{ color: #e5e5e5; font-weight: 600; }}
  .muted {{ color: #a3a3a3; }}
</style>
</head>
<body>
  <div class="canvas" id="hero-card">
    <div class="window">
      <div class="titlebar">
        <div class="dots">
          <span class="dot accent"></span>
          <span class="dot"></span>
          <span class="dot"></span>
        </div>
        <div>Upgrade Risk Analyst — real scan output (no LLM, no API key)</div>
        <div class="badge">signals-only</div>
      </div>
      <div class="body">
        <div class="prompt-line"><span class="prompt-char">$</span>{cmd_escaped}</div>
        <pre>{rendered_lines}</pre>
      </div>
    </div>
  </div>
</body>
</html>
"""


def render_html_to_png(html_text: str, out_path: Path, repo_root: Path) -> None:
    """Screenshot #hero-card using Playwright Chromium installed in web/node_modules."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    web_dir = repo_root / "web"
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".html", encoding="utf-8", delete=False
    ) as tmp_html:
        tmp_html.write(html_text)
        html_file = Path(tmp_html.name)

    node_script = (
        "const { chromium } = require('playwright');\n"
        "(async () => {\n"
        "  const browser = await chromium.launch();\n"
        "  const page = await browser.newPage({ viewport: { width: 1120, height: 800 }, "
        "deviceScaleFactor: 2 });\n"
        "  await page.goto(process.env.HERO_HTML_URL, { waitUntil: 'load' });\n"
        "  const card = page.locator('#hero-card');\n"
        "  await card.screenshot({ path: process.env.HERO_OUT_PNG });\n"
        "  await browser.close();\n"
        "})().catch((err) => { console.error(err); process.exit(1); });\n"
    )
    try:
        env = dict(os.environ)
        env["HERO_HTML_URL"] = html_file.resolve().as_uri()
        env["HERO_OUT_PNG"] = str(out_path.resolve())
        proc = subprocess.run(
            ["node", "-e", node_script],
            cwd=str(web_dir),
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Playwright screenshot failed (exit {proc.returncode}):\n"
                f"{proc.stdout}\n{proc.stderr}"
            )
    finally:
        html_file.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render real `repo-analyst scan` output into docs/assets/hero-scan.png."
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=None,
        help="Path to a text file containing verbatim `repo-analyst scan` stdout.",
    )
    parser.add_argument(
        "--run",
        action="store_true",
        help="Execute `repo-analyst scan examples/sample-httpx-app --to httpx==0.28.0` directly.",
    )
    parser.add_argument(
        "--command",
        default=DEFAULT_COMMAND,
        help="Command string shown in the terminal prompt header.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT,
        help="Output PNG path (default: docs/assets/hero-scan.png).",
    )
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parent.parent
    if args.input is not None:
        output_text = args.input.read_text(encoding="utf-8")
    elif args.run:
        proc = subprocess.run(
            ["repo-analyst", "scan", "examples/sample-httpx-app", "--to", "httpx==0.28.0"],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        if proc.returncode != 0:
            print(proc.stderr or proc.stdout, file=sys.stderr)
            return proc.returncode
        output_text = proc.stdout
    else:
        parser.error("Pass either --input <file> or --run.")

    html_doc = build_terminal_html(args.command, output_text)
    out_path = args.out if args.out.is_absolute() else repo_root / args.out
    render_html_to_png(html_doc, out_path, repo_root)
    print(f"Rendered hero image: {out_path} ({out_path.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
