import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from app.llm.base import ChatMessage

_TOKEN_RE = re.compile(r"\w+|[^\w\s]", re.UNICODE)

# Free-model tokenizers expand code identifiers/URLs more than regex word splits.
_CONSERVATIVE_TOKEN_MULTIPLIER = 1.5
_CHARS_PER_TOKEN_FLOOR = 3.2


def estimate_tokens_conservative(text: str) -> int:
    """Conservatively estimate LLM tokens (over-estimates vs regex word count)."""
    if not text:
        return 0
    regex_based = math.ceil(len(_TOKEN_RE.findall(text)) * _CONSERVATIVE_TOKEN_MULTIPLIER)
    char_based = math.ceil(len(text) / _CHARS_PER_TOKEN_FLOOR)
    return max(regex_based, char_based)


def estimate_messages_tokens(messages: Sequence[ChatMessage]) -> int:
    total = 0
    for msg in messages:
        # Add small per-message framing overhead.
        total += estimate_tokens_conservative(msg.content) + 8
    return total


@dataclass(slots=True)
class ContextBlock:
    source_type: str
    label: str
    url: str
    body: str
    priority: int  # Lower number = higher priority (0=changelog, 1=release, 2=other)


@dataclass(slots=True)
class ContextBundle:
    text: str
    estimated_tokens: int
    included_blocks: int
    total_blocks: int
    truncated: bool
    truncation_notes: list[str] = field(default_factory=list)


def _truncate_text_to_token_budget(text: str, max_tokens: int) -> str:
    if max_tokens <= 0 or not text:
        return ""
    if estimate_tokens_conservative(text) <= max_tokens:
        return text
    # Conservative char limit derived from _CHARS_PER_TOKEN_FLOOR.
    max_chars = max(1, int(max_tokens * 2.5))
    clipped = text[:max_chars].rstrip()
    return f"{clipped}\n[...truncated for context budget]"


def build_budgeted_context(
    blocks: Sequence[ContextBlock],
    *,
    max_tokens: int,
) -> ContextBundle:
    """Pack prioritized context blocks into max_tokens, recording any truncation."""
    if not blocks:
        return ContextBundle(
            text="",
            estimated_tokens=0,
            included_blocks=0,
            total_blocks=0,
            truncated=False,
            truncation_notes=[],
        )

    ordered = sorted(enumerate(blocks), key=lambda pair: (pair[1].priority, pair[0]))
    rendered_parts: list[str] = []
    used_tokens = 0
    included = 0
    dropped_by_type: dict[str, int] = {}
    partial_count = 0

    for _, block in ordered:
        header = f"[{block.source_type.upper()}] {block.label}\nURL: {block.url}\n"
        full_entry = f"{header}{block.body.strip()}\n"
        entry_tokens = estimate_tokens_conservative(full_entry)

        if used_tokens + entry_tokens <= max_tokens:
            rendered_parts.append(full_entry)
            used_tokens += entry_tokens
            included += 1
            continue

        remaining = max_tokens - used_tokens
        header_tokens = estimate_tokens_conservative(header) + 12
        if remaining > header_tokens + 40:
            clipped_body = _truncate_text_to_token_budget(
                block.body.strip(),
                remaining - header_tokens,
            )
            partial_entry = f"{header}{clipped_body}\n"
            rendered_parts.append(partial_entry)
            used_tokens += estimate_tokens_conservative(partial_entry)
            included += 1
            partial_count += 1
        else:
            dropped_by_type[block.source_type] = dropped_by_type.get(block.source_type, 0) + 1

    notes: list[str] = []
    if partial_count:
        notes.append(
            f"Truncated {partial_count} context block(s) to fit {max_tokens}-token context budget."
        )
    if dropped_by_type:
        dropped_total = sum(dropped_by_type.values())
        breakdown = ", ".join(f"{k}={v}" for k, v in sorted(dropped_by_type.items()))
        notes.append(
            f"Dropped {dropped_total} lower-priority context block(s) ({breakdown}) "
            f"to fit {max_tokens}-token context budget."
        )

    combined = "\n---\n".join(rendered_parts)
    return ContextBundle(
        text=combined,
        estimated_tokens=estimate_tokens_conservative(combined),
        included_blocks=included,
        total_blocks=len(blocks),
        truncated=bool(notes),
        truncation_notes=notes,
    )


@dataclass(slots=True)
class DryRunPlan:
    mode: str
    package: str
    from_version: str
    to_version: str
    prompt_tokens_estimate: int
    context_budget: int
    truncated: bool
    truncation_notes: list[str]
    estimated_llm_requests: int
    sources_found: list[str]
    sources_missing: list[str]
    messages: list[ChatMessage]
