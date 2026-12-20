import re
from pathlib import PurePosixPath

from packaging.version import InvalidVersion, Version

from app.ingestion.github_client import GitHubClient
from app.ingestion.models import ChangelogSection

_ROOT_STEMS = {
    "changelog",
    "changes",
    "history",
    "news",
    "releases",
    "upgrading",
    "migration",
}
_DOC_EXTS = {"", ".md", ".markdown", ".rst", ".txt"}
_DOCS_KEYWORDS = (
    "migrat",
    "upgrad",
    "changelog",
    "changes",
    "history",
    "release",
    "breaking",
)
_MD_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*#*\s*$")
_RST_UNDERLINE_RE = re.compile(r"^([=\-~^`+#*\"'])\1{2,}\s*$")
_VERSION_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.])v?(\d+\.\d+(?:\.\d+)*(?:(?:a|b|rc|alpha|beta|post|dev|[-_.]?rc)[-.]?\d+)?)(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def is_root_changelog_candidate(filename: str) -> bool:
    path = PurePosixPath(filename)
    return path.stem.lower() in _ROOT_STEMS and path.suffix.lower() in _DOC_EXTS


def is_docs_migration_candidate(filename: str) -> bool:
    path = PurePosixPath(filename)
    if path.suffix.lower() not in {".md", ".markdown", ".rst", ".txt"}:
        return False
    lowered = path.name.lower()
    return any(keyword in lowered for keyword in _DOCS_KEYWORDS)


def extract_version_from_heading(heading: str) -> str | None:
    cleaned = heading.strip()
    for match in _VERSION_TOKEN_RE.finditer(cleaned):
        candidate = match.group(1)
        # Skip YYYY.MM or date-like tokens when preceded by a 4-digit year.
        if re.match(r"^(19|20)\d{2}\.\d{1,2}\.\d{1,2}$", candidate):
            continue
        try:
            Version(candidate)
            return candidate
        except InvalidVersion:
            continue
    return None


def _split_heading_blocks(text: str) -> list[tuple[str, str]]:
    lines = text.splitlines()
    blocks: list[tuple[str, list[str]]] = []
    current_heading: str | None = None
    current_lines: list[str] = []

    i = 0
    while i < len(lines):
        line = lines[i]
        md_match = _MD_HEADING_RE.match(line)
        if md_match:
            if current_heading is not None:
                blocks.append((current_heading, current_lines))
            current_heading = md_match.group(2).strip()
            current_lines = []
            i += 1
            continue

        if (
            i + 1 < len(lines)
            and line.strip()
            and not line.startswith((" ", "\t"))
            and _RST_UNDERLINE_RE.match(lines[i + 1])
            and len(lines[i + 1].strip()) >= min(3, len(line.strip()))
        ):
            if current_heading is not None:
                blocks.append((current_heading, current_lines))
            current_heading = line.strip()
            current_lines = []
            i += 2
            continue

        if current_heading is not None:
            current_lines.append(line)
        i += 1

    if current_heading is not None:
        blocks.append((current_heading, current_lines))

    return [(heading, "\n".join(body).strip()) for heading, body in blocks]


def slice_changelog_sections(
    text: str,
    from_version: str,
    to_version: str,
    *,
    package: str,
    version_window: str,
    source_path: str,
    url: str,
    max_chars: int = 50_000,
) -> list[ChangelogSection]:
    try:
        from_v = Version(from_version)
        to_v = Version(to_version)
    except InvalidVersion:
        from_v = None
        to_v = None

    blocks = _split_heading_blocks(text)
    sections: list[ChangelogSection] = []
    seen_headings: set[str] = set()

    if from_v is not None and to_v is not None:
        lower_v, upper_v = (from_v, to_v) if from_v <= to_v else (to_v, from_v)
        for heading, body in blocks:
            ver_str = extract_version_from_heading(heading)
            if ver_str is None:
                continue
            try:
                ver_obj = Version(ver_str)
            except InvalidVersion:
                continue
            if lower_v < ver_obj <= upper_v:
                unique_heading = heading
                suffix = 2
                while unique_heading in seen_headings:
                    unique_heading = f"{heading} ({suffix})"
                    suffix += 1
                seen_headings.add(unique_heading)
                sections.append(
                    ChangelogSection(
                        package=package,
                        version_window=version_window,
                        source_path=source_path,
                        heading=unique_heading,
                        version=ver_str,
                        body=body[:max_chars],
                        url=url,
                    )
                )

    lowered_path = source_path.lower()
    is_migration_doc = "upgrad" in lowered_path or "migrat" in lowered_path
    if not sections and is_migration_doc and text.strip():
        sections.append(
            ChangelogSection(
                package=package,
                version_window=version_window,
                source_path=source_path,
                heading=PurePosixPath(source_path).name,
                version=None,
                body=text.strip()[:max_chars],
                url=url,
            )
        )

    return sections


async def discover_and_slice_changelogs(
    github: GitHubClient,
    owner: str,
    repo: str,
    ref: str,
    *,
    package: str,
    from_version: str,
    to_version: str,
    max_files: int = 10,
) -> list[ChangelogSection]:
    version_window = f"{from_version}..{to_version}"
    candidate_paths: list[str] = []

    root_entries = await github.list_directory(owner, repo, "", ref=ref)
    for entry in root_entries:
        if entry.get("type") != "file":
            continue
        name = str(entry.get("name") or "")
        path = str(entry.get("path") or name)
        if is_root_changelog_candidate(name):
            candidate_paths.append(path)

    for docs_dir in ("docs", "doc"):
        docs_entries = await github.list_directory(owner, repo, docs_dir, ref=ref)
        if not docs_entries:
            continue
        for entry in docs_entries:
            if entry.get("type") != "file":
                continue
            name = str(entry.get("name") or "")
            path = str(entry.get("path") or f"{docs_dir}/{name}")
            if is_docs_migration_candidate(name):
                candidate_paths.append(path)
        break

    deduped_paths = list(dict.fromkeys(candidate_paths))[:max_files]
    sections: list[ChangelogSection] = []
    for path in deduped_paths:
        fetched = await github.get_file_at_tag(owner, repo, path, ref=ref)
        if fetched is None:
            continue
        content, html_url = fetched
        sections.extend(
            slice_changelog_sections(
                content,
                from_version,
                to_version,
                package=package,
                version_window=version_window,
                source_path=path,
                url=html_url,
            )
        )
    return sections
