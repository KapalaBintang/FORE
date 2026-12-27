from __future__ import annotations

import contextvars
import logging
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from app.config import Settings

REDACTED = "[REDACTED]"
CONTENT_OMITTED = "[CONTENT_OMITTED]"

_CONTENT_KEYS: frozenset[str] = frozenset(
    {
        "messages",
        "content",
        "text",
        "output_text",
        "prompt",
        "body",
        "snippet",
        "excerpt",
        "full_text",
        "description",
        "summary",
        "recommended_steps",
        "evidence",
        "findings",
        "report",
        "rationale",
        "query",
        "error_message",
        "unavailable_reason",
        "diff_chunk",
        "patch",
        "file_contents",
    }
)

_TOKEN_COUNT_KEYS: frozenset[str] = frozenset(
    {
        "tokens",
        "total_tokens",
        "prompt_tokens",
        "completion_tokens",
        "input_tokens",
        "output_tokens",
        "max_tokens",
        "tokens_used",
        "token_count",
        "estimated_tokens",
        "context_token_budget",
        "max_response_tokens",
        "llm_context_token_budget",
        "agent_max_tokens",
    }
)

_SENSITIVE_KEY_MARKERS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "secret",
    "password",
    "passwd",
    "authorization",
    "cookie",
    "credential",
    "private_key",
    "database_url",
    "dsn",
    "byok",
    "x-api-key",
    "x-llm-api-key",
    "x-github-token",
)

_SECRET_TEXT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-or-v1-[A-Za-z0-9_-]{8,}\b"), REDACTED),
    (re.compile(r"\bsk-or-[A-Za-z0-9_-]{8,}\b"), REDACTED),
    (re.compile(r"\bsk-lf-[A-Za-z0-9_-]{6,}\b"), REDACTED),
    (re.compile(r"\bpk-lf-[A-Za-z0-9_-]{6,}\b"), REDACTED),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), REDACTED),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"), REDACTED),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}\b"), REDACTED),
    (re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"), rf"\1 {REDACTED}"),
    (
        re.compile(r"(?i)\b(postgres(?:ql)?|redis|rediss|https?)://([^:\s/@]+):([^@\s/]+)@"),
        rf"\1://{REDACTED}:{REDACTED}@",
    ),
    (
        re.compile(r"(?i)([?&](?:api_key|apikey|token|access_token|secret|key)=)[^&\s]+"),
        rf"\1{REDACTED}",
    ),
)

_EPHEMERAL_SECRETS: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
    "repo_analyst_ephemeral_secrets",
    default=(),
)


@contextmanager
def ephemeral_secrets(secrets: Sequence[str]) -> Iterator[None]:
    """Scope request-only secrets (e.g. BYOK keys) in memory for redaction only."""
    cleaned = tuple(s for s in secrets if isinstance(s, str) and len(s.strip()) >= 4)
    if not cleaned:
        yield
        return
    prev = _EPHEMERAL_SECRETS.get()
    token = _EPHEMERAL_SECRETS.set(prev + cleaned)
    try:
        yield
    finally:
        _EPHEMERAL_SECRETS.reset(token)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.strip().lower()
    if lowered in _TOKEN_COUNT_KEYS:
        return False
    if lowered == "token" or lowered.endswith("_token") or lowered.endswith("-token"):
        return True
    return any(marker in lowered for marker in _SENSITIVE_KEY_MARKERS)


def collect_settings_secrets(settings: Settings) -> list[str]:
    """Collect configured secret values for trace redaction without logging them."""
    found: list[str] = []

    def _add(raw: str | None) -> None:
        if raw and len(raw.strip()) >= 4 and raw not in found:
            found.append(raw)

    for attr in (
        "github_token",
        "openrouter_api_key",
        "langfuse_secret_key",
        "langfuse_salt",
        "langfuse_encryption_key",
        "langfuse_nextauth_secret",
    ):
        val = getattr(settings, attr, None)
        if val is not None and hasattr(val, "get_secret_value"):
            _add(val.get_secret_value())

    _add(settings.langfuse_public_key)

    if settings.database_url:
        try:
            parsed = urlsplit(settings.database_url)
            if parsed.password:
                _add(parsed.password)
                _add(settings.database_url)
        except Exception:
            pass

    return found


def redact_text(text: str, *, secrets: Sequence[str] = ()) -> str:
    """Redact known secret literals and common token/credential patterns from text."""
    result = text
    all_literals = [*secrets, *_EPHEMERAL_SECRETS.get()]
    # Replace longest literals first so substrings never leave fragments behind.
    for literal in sorted({s for s in all_literals if s and len(s) >= 4}, key=len, reverse=True):
        if literal in result:
            result = result.replace(literal, REDACTED)

    for pattern, repl in _SECRET_TEXT_PATTERNS:
        result = pattern.sub(repl, result)

    return result


def redact_payload(value: Any, *, secrets: Sequence[str] = (), _depth: int = 0) -> Any:
    """Recursively redact secrets, raw tokens, and sensitive keys from trace payloads."""
    if _depth > 20:
        return REDACTED
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_text(value, secrets=secrets)
    if isinstance(value, bytes):
        return REDACTED
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _is_sensitive_key(key_str):
                cleaned[key_str] = REDACTED
            else:
                cleaned[key_str] = redact_payload(v, secrets=secrets, _depth=_depth + 1)
        return cleaned
    if isinstance(value, list):
        return [redact_payload(item, secrets=secrets, _depth=_depth + 1) for item in value]
    if isinstance(value, tuple):
        return [redact_payload(item, secrets=secrets, _depth=_depth + 1) for item in value]
    if isinstance(value, set):
        return [
            redact_payload(item, secrets=secrets, _depth=_depth + 1)
            for item in sorted(value, key=str)
        ]
    return redact_text(str(value), secrets=secrets)


def _strip_content_fields(value: Any, *, _depth: int = 0) -> Any:
    if _depth > 20:
        return CONTENT_OMITTED
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.strip().lower() in _CONTENT_KEYS:
                if isinstance(v, (list, tuple, set)):
                    out[key_str] = {"omitted": True, "count": len(v)}
                else:
                    out[key_str] = CONTENT_OMITTED
            else:
                out[key_str] = _strip_content_fields(v, _depth=_depth + 1)
        return out
    if isinstance(value, list):
        return [_strip_content_fields(item, _depth=_depth + 1) for item in value]
    if isinstance(value, tuple):
        return [_strip_content_fields(item, _depth=_depth + 1) for item in value]
    return CONTENT_OMITTED


def make_langfuse_mask_fn(
    secrets: Sequence[str] = (),
    *,
    capture_content: bool = False,
) -> Callable[..., Any]:
    """Build a Langfuse SDK v5 MaskFunction that redacts secrets and omits content by default."""
    frozen_secrets = tuple(s for s in secrets if s and len(s) >= 4)

    def _mask(*, data: Any, **kwargs: Any) -> Any:
        prepared = data if capture_content else _strip_content_fields(data)
        return redact_payload(prepared, secrets=frozen_secrets)

    return _mask


class SecretRedactionFilter(logging.Filter):
    """Logging filter that strips secret patterns and ephemeral BYOK keys from log records."""

    def __init__(self, extra_secrets: Sequence[str] = ()) -> None:
        super().__init__()
        self._extra_secrets = tuple(s for s in extra_secrets if s and len(s) >= 4)

    def _scrub_arg(self, value: Any) -> Any:
        if isinstance(value, str):
            return redact_text(value, secrets=self._extra_secrets)
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        if isinstance(value, Mapping):
            return redact_payload(value, secrets=self._extra_secrets)
        return redact_text(str(value), secrets=self._extra_secrets)

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_text(record.msg, secrets=self._extra_secrets)
        elif record.msg is not None:
            record.msg = redact_text(str(record.msg), secrets=self._extra_secrets)

        if isinstance(record.args, tuple):
            record.args = tuple(self._scrub_arg(a) for a in record.args)
        elif isinstance(record.args, Mapping):
            record.args = {k: self._scrub_arg(v) for k, v in record.args.items()}
        elif record.args:
            record.args = self._scrub_arg(record.args)

        if record.exc_text:
            record.exc_text = redact_text(record.exc_text, secrets=self._extra_secrets)
        if record.exc_info and isinstance(record.exc_info, tuple) and len(record.exc_info) == 3:
            exc_type, exc_val, exc_tb = record.exc_info
            if exc_val is not None:
                import traceback

                formatted = "".join(traceback.format_exception(exc_type, exc_val, exc_tb))
                record.exc_text = redact_text(formatted, secrets=self._extra_secrets)
                record.exc_info = None
        return True


_RECORD_FACTORY_INSTALLED = False


def install_secret_redaction_filter(
    logger_name: str | None = None,
    *,
    extra_secrets: Sequence[str] = (),
) -> SecretRedactionFilter:
    """Attach secret redaction to the target logger, handlers, and LogRecord factory."""
    global _RECORD_FACTORY_INSTALLED
    target = logging.getLogger(logger_name)
    flt: SecretRedactionFilter | None = next(
        (f for f in target.filters if isinstance(f, SecretRedactionFilter)), None
    )
    if flt is None:
        flt = SecretRedactionFilter(extra_secrets=extra_secrets)
        target.addFilter(flt)
    for handler in target.handlers:
        if not any(isinstance(f, SecretRedactionFilter) for f in handler.filters):
            handler.addFilter(flt)

    # Child loggers propagate directly to parent handlers without invoking parent logger filters.
    # Wrapping the LogRecord factory guarantees every logger (and handler) in the process redacts.
    if logger_name is None and not _RECORD_FACTORY_INSTALLED:
        orig_factory = logging.getLogRecordFactory()
        root_filter = flt

        def _redacting_factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
            record = orig_factory(*args, **kwargs)
            root_filter.filter(record)
            return record

        logging.setLogRecordFactory(_redacting_factory)
        _RECORD_FACTORY_INSTALLED = True

    return flt
