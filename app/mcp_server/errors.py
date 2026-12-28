import re
from typing import Literal

import httpx
from pydantic import BaseModel, ValidationError

from app.extras import is_psycopg_operational_error
from app.guardrails.policy import PolicyViolationError
from app.ingestion.exceptions import (
    GitHubAPIError,
    IngestionError,
    InvalidInputError,
    PackageNotFoundError,
    RepoResolutionError,
    VersionNotFoundError,
)
from app.retrieval.exceptions import (
    EmbeddingModelMismatchError,
    IndexNotBuiltError,
    RetrievalError,
)

ErrorCode = Literal[
    "not_found",
    "invalid_input",
    "rate_limited",
    "upstream_error",
    "truncated",
    "not_allowed",
]

_HTML_DOC_RE = re.compile(r"(?is)<!doctype\s+html|<html\b|<head\b|<body\b")
_TRACEBACK_RE = re.compile(r"(?is)traceback\s*\(most recent call last\)")
_SECRET_RE = re.compile(
    r"(?i)(?:ghp_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|sk-or-[A-Za-z0-9_-]+"
    r"|Bearer\s+[A-Za-z0-9._\-]+|postgresql://[^/\s]+@"
    r"|(?:api_key|token|password|secret)\s*[=:]\s*[^\s,;\"']+)"
)
_MAX_ERROR_MESSAGE_LEN = 400


class MCPErrorPayload(BaseModel):
    ok: Literal[False] = False
    code: ErrorCode
    message: str
    retryable: bool = False
    hint: str = ""


class MCPToolError(Exception):
    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        retryable: bool = False,
        hint: str = "",
    ) -> None:
        super().__init__(message)
        self.code: ErrorCode = code
        self.message = message
        self.retryable = retryable
        self.hint = hint


def sanitize_error_message(message: str) -> str:
    cleaned = message.replace("\x00", "").strip()
    if _HTML_DOC_RE.search(cleaned):
        return "Upstream service returned an HTML error response."
    if _TRACEBACK_RE.search(cleaned):
        return "Internal error while executing the tool."
    cleaned = _SECRET_RE.sub("[REDACTED]", cleaned)
    # Collapse newlines so multi-line tracebacks or raw payloads never leak.
    cleaned = " ".join(cleaned.splitlines()).strip()
    if len(cleaned) > _MAX_ERROR_MESSAGE_LEN:
        cleaned = cleaned[:_MAX_ERROR_MESSAGE_LEN].rstrip() + "..."
    return cleaned or "An error occurred while executing the tool."


def _format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors()[:4]:
        loc = ".".join(str(item) for item in err.get("loc", ())) or "arguments"
        msg = str(err.get("msg", "invalid value"))
        parts.append(f"{loc}: {msg}")
    return "Invalid tool arguments: " + "; ".join(parts)


def map_exception_to_error(exc: Exception) -> MCPErrorPayload:
    if isinstance(exc, MCPToolError):
        return MCPErrorPayload(
            code=exc.code,
            message=sanitize_error_message(exc.message),
            retryable=exc.retryable,
            hint=sanitize_error_message(exc.hint) if exc.hint else "",
        )

    if isinstance(exc, PolicyViolationError):
        return MCPErrorPayload(
            code=exc.code,
            message=sanitize_error_message(exc.detail),
            retryable=False,
            hint=sanitize_error_message(exc.hint) if exc.hint else "",
        )

    if isinstance(exc, ValidationError):
        return MCPErrorPayload(
            code="invalid_input",
            message=sanitize_error_message(_format_validation_error(exc)),
            retryable=False,
            hint="Check the tool input schema and provide valid parameter types and values.",
        )

    if isinstance(exc, (InvalidInputError, ValueError)):
        return MCPErrorPayload(
            code="invalid_input",
            message=sanitize_error_message(str(exc)),
            retryable=False,
            hint="Verify package names, versions, cursors, and path arguments.",
        )

    if isinstance(exc, (PackageNotFoundError, VersionNotFoundError, RepoResolutionError)):
        return MCPErrorPayload(
            code="not_found",
            message=sanitize_error_message(str(exc)),
            retryable=False,
            hint="Verify the package name, version window, or pass repo_override if needed.",
        )

    if isinstance(exc, IndexNotBuiltError):
        return MCPErrorPayload(
            code="not_found",
            message=sanitize_error_message(str(exc)),
            retryable=False,
            hint="Build the retrieval index first with 'repo-analyst index'.",
        )

    if isinstance(exc, EmbeddingModelMismatchError):
        return MCPErrorPayload(
            code="invalid_input",
            message=sanitize_error_message(str(exc)),
            retryable=False,
            hint="Configure MCP_EMBEDDING_MODEL to match the index or rebuild the index.",
        )

    if isinstance(exc, GitHubAPIError):
        if exc.status_code == 404:
            return MCPErrorPayload(
                code="not_found",
                message=sanitize_error_message(str(exc)),
                retryable=False,
                hint="Check that the repository, tag, or file path exists on GitHub.",
            )
        if exc.status_code in (403, 429) and "rate" in str(exc).lower():
            return MCPErrorPayload(
                code="rate_limited",
                message=sanitize_error_message(str(exc)),
                retryable=True,
                hint="Retry later or configure GITHUB_TOKEN / switch DATA_SOURCE=db.",
            )
        if exc.status_code == 429:
            return MCPErrorPayload(
                code="rate_limited",
                message=sanitize_error_message(str(exc)),
                retryable=True,
                hint="Upstream rate limit reached; wait and retry.",
            )
        return MCPErrorPayload(
            code="upstream_error",
            message=sanitize_error_message(str(exc)),
            retryable=bool(exc.status_code is None or exc.status_code >= 500),
            hint="Upstream GitHub API request failed; retry or switch DATA_SOURCE=db.",
        )

    if is_psycopg_operational_error(exc):
        return MCPErrorPayload(
            code="upstream_error",
            message="Database is currently unreachable.",
            retryable=True,
            hint="Verify Postgres is running or switch DATA_SOURCE=snapshot.",
        )

    if isinstance(exc, httpx.HTTPError):
        return MCPErrorPayload(
            code="upstream_error",
            message="Network error while contacting allowlisted upstream API.",
            retryable=True,
            hint="Retry shortly or switch DATA_SOURCE=db / snapshot.",
        )

    if isinstance(exc, (IngestionError, RetrievalError)):
        return MCPErrorPayload(
            code="upstream_error",
            message=sanitize_error_message(str(exc)),
            retryable=True,
            hint="Check data source availability and retry.",
        )

    return MCPErrorPayload(
        code="upstream_error",
        message="Unexpected internal error while executing MCP tool.",
        retryable=False,
        hint="Check server logs and configuration; no internal details are exposed here.",
    )
