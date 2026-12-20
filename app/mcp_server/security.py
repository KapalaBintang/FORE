import re
from urllib.parse import urlparse

from app.mcp_server.errors import MCPToolError

ALLOWED_HOSTS: frozenset[str] = frozenset({"pypi.org", "api.github.com"})

_PACKAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+!-]{0,127}$")
_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-+]{0,199}$")
_HTML_DOC_RE = re.compile(r"(?is)^\s*(?:<!doctype\s+html|<html\b)|<head\b|<body\b")


def validate_allowed_url(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in ALLOWED_HOSTS:
        raise MCPToolError(
            "not_allowed",
            f"Host {host or '<empty>'!r} is not on the read-only allowlist.",
            retryable=False,
            hint=f"Only HTTPS requests to {', '.join(sorted(ALLOWED_HOSTS))} are permitted.",
        )
    return url


def _reject_url_or_traversal(value: str, label: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise MCPToolError("invalid_input", f"{label} must not be empty.")
    if "://" in cleaned or "\x00" in cleaned or ".." in cleaned or "\\" in cleaned:
        raise MCPToolError(
            "invalid_input",
            f"Invalid {label}: URLs, path traversal, and backslashes are not allowed.",
        )
    return cleaned


def validate_package_name(package: str) -> str:
    cleaned = _reject_url_or_traversal(package, "package name")
    if "/" in cleaned or not _PACKAGE_RE.match(cleaned):
        raise MCPToolError(
            "invalid_input",
            f"Invalid PyPI package name: {cleaned!r}.",
            hint="Pass a bare PyPI package name such as 'httpx' or 'pydantic'.",
        )
    return cleaned


def validate_version(version: str) -> str:
    cleaned = _reject_url_or_traversal(version, "version")
    if "/" in cleaned or not _VERSION_RE.match(cleaned):
        raise MCPToolError(
            "invalid_input",
            f"Invalid package version: {cleaned!r}.",
            hint="Pass a bare version string such as '0.28.0'.",
        )
    return cleaned


def validate_repo_slug(repo: str) -> tuple[str, str]:
    cleaned = _reject_url_or_traversal(repo, "repository slug")
    parts = cleaned.split("/")
    if len(parts) != 2:
        raise MCPToolError(
            "invalid_input",
            f"Invalid repository slug {cleaned!r}; expected 'owner/name'.",
            hint="Provide a bare 'owner/repo' slug, not a full URL.",
        )
    owner, name = parts
    if not _REPO_SEGMENT_RE.match(owner) or not _REPO_SEGMENT_RE.match(name):
        raise MCPToolError(
            "invalid_input",
            f"Invalid repository slug {cleaned!r}; expected 'owner/name'.",
        )
    return owner, name


def validate_git_ref(ref: str) -> str:
    cleaned = _reject_url_or_traversal(ref, "git ref")
    if cleaned.startswith("/") or cleaned.endswith("/") or "//" in cleaned:
        raise MCPToolError("invalid_input", f"Invalid git ref: {cleaned!r}.")
    if not _GIT_REF_RE.match(cleaned):
        raise MCPToolError(
            "invalid_input",
            f"Invalid git ref: {cleaned!r}.",
            hint="Pass a tag, branch, or commit SHA without spaces or special characters.",
        )
    return cleaned


def validate_repo_file_path(path: str) -> str:
    cleaned = path.strip()
    if not cleaned:
        raise MCPToolError("invalid_input", "File path must not be empty.")
    if "\x00" in cleaned or "://" in cleaned or "\\" in cleaned:
        raise MCPToolError(
            "invalid_input",
            "Invalid file path: URLs, null bytes, and backslashes are not allowed.",
        )
    if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":"):
        raise MCPToolError(
            "invalid_input",
            "Invalid file path: absolute paths are not allowed.",
            hint="Pass a repository-relative path such as 'httpx/_client.py'.",
        )
    segments = cleaned.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        raise MCPToolError(
            "invalid_input",
            "Invalid file path: path traversal and empty segments are not allowed.",
            hint="Pass a normalized repository-relative path without '..'.",
        )
    return "/".join(segments)


def sanitize_upstream_text(text: str | None) -> str:
    if not text:
        return ""
    cleaned = text.replace("\x00", "")
    if _HTML_DOC_RE.search(cleaned):
        return "[raw upstream HTML omitted]"
    return cleaned
