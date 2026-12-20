import base64
import hashlib
import json
from collections.abc import Callable, Sequence

from pydantic import BaseModel

from app.agent.context import estimate_tokens_conservative
from app.mcp_server.errors import MCPToolError
from app.mcp_server.security import sanitize_upstream_text
from app.retrieval.urls import normalize_url

# Reserve headroom for JSON response envelope fields (status, pagination, metadata).
_ENVELOPE_TOKEN_RESERVE = 140


def make_evidence_id(source_type: str, url: str, version_window: str) -> str:
    norm = normalize_url(url)
    raw = f"{source_type}|{norm}|{version_window}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return f"ev_{digest}"


def make_snippet(text: str | None, *, max_chars: int = 240) -> str:
    cleaned = sanitize_upstream_text(text)
    collapsed = " ".join(cleaned.split())
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max(1, max_chars - 3)].rstrip() + "..."


def clip_text_to_tokens(text: str, max_tokens: int) -> tuple[str, bool]:
    cleaned = sanitize_upstream_text(text)
    if max_tokens <= 0:
        return "", bool(cleaned)
    if estimate_tokens_conservative(cleaned) <= max_tokens:
        return cleaned, False
    # Binary-search longest prefix fitting conservative token budget.
    low = 0
    high = len(cleaned)
    best = 0
    suffix = "\n[...truncated]"
    suffix_tokens = estimate_tokens_conservative(suffix)
    budget = max(1, max_tokens - suffix_tokens)
    while low <= high:
        mid = (low + high) // 2
        if estimate_tokens_conservative(cleaned[:mid]) <= budget:
            best = mid
            low = mid + 1
        else:
            high = mid - 1
    clipped = cleaned[:best].rstrip()
    return f"{clipped}{suffix}" if clipped else suffix.strip(), True


def encode_cursor(offset: int) -> str:
    if offset < 0:
        raise ValueError("offset must be >= 0")
    raw = json.dumps({"o": offset}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_cursor(cursor: str | None) -> int:
    if cursor is None or not cursor.strip():
        return 0
    try:
        decoded = base64.urlsafe_b64decode(cursor.strip().encode("ascii"))
        payload = json.loads(decoded.decode("utf-8"))
        offset = payload.get("o")
        if not isinstance(offset, int) or offset < 0:
            raise ValueError("invalid offset")
        return offset
    except Exception as exc:
        raise MCPToolError(
            "invalid_input",
            f"Invalid pagination cursor: {cursor!r}.",
            hint="Pass the exact next_cursor returned by the previous tool call, or omit cursor.",
        ) from exc


class EvidenceItem(BaseModel):
    evidence_id: str
    source_type: str
    url: str
    snippet: str
    untrusted: bool = True


def pack_bounded_items[T: BaseModel](
    items: Sequence[T],
    *,
    limit: int,
    offset: int,
    max_tokens: int,
    clip_oversized_first: Callable[[T, int], T] | None = None,
) -> tuple[list[T], bool, str | None, str | None, int]:
    """Paginate items with a hard conservative token cap and explicit next_cursor."""
    total = len(items)
    if offset >= total:
        return [], False, None, None, 0

    item_budget = max(80, max_tokens - _ENVELOPE_TOKEN_RESERVE)
    window = items[offset : offset + limit]
    selected: list[T] = []
    used_tokens = 0
    stopped_by_tokens = False

    for item in window:
        serialized = item.model_dump_json()
        item_tokens = estimate_tokens_conservative(serialized)
        if used_tokens + item_tokens <= item_budget:
            selected.append(item)
            used_tokens += item_tokens
            continue

        if not selected and clip_oversized_first is not None:
            clipped = clip_oversized_first(item, item_budget)
            selected.append(clipped)
            used_tokens += estimate_tokens_conservative(clipped.model_dump_json())
            stopped_by_tokens = True
            break

        stopped_by_tokens = True
        break

    next_offset = offset + len(selected)
    has_more = next_offset < total or stopped_by_tokens
    next_cursor = encode_cursor(next_offset) if next_offset < total else None
    if next_cursor is not None:
        reason = "token budget" if stopped_by_tokens else "page limit"
        hint = (
            f"Truncated by {reason}. Call again with cursor={next_cursor!r} "
            f"(offset {next_offset}/{total}) to fetch the next page."
        )
    elif stopped_by_tokens:
        hint = (
            "Item content was clipped to stay within the response token cap. "
            "Request a narrower scope or smaller limit."
        )
    else:
        hint = None

    return selected, has_more, next_cursor, hint, used_tokens
