from collections.abc import Iterable, Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field

SourceGroup = Literal[
    "pypi_metadata",
    "signals",
    "releases",
    "changelog",
    "compare",
    "prs",
    "issues",
    "context",
]


class StoredEvidence(BaseModel):
    """Full-text evidence item stored outside LangGraph state, keyed by evidence_id."""

    evidence_id: str
    source_group: SourceGroup
    source_type: str
    url: str
    title: str | None = None
    snippet: str
    full_text: str = ""
    untrusted: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)


class EvidenceStore:
    """Per-run in-memory full-text evidence store kept outside graph state."""

    def __init__(self) -> None:
        self._items: dict[str, StoredEvidence] = {}
        self._order: list[str] = []

    def put(self, item: StoredEvidence) -> bool:
        """Store an item keyed by evidence_id; returns True if newly inserted."""
        existing = self._items.get(item.evidence_id)
        if existing is None:
            self._items[item.evidence_id] = item
            self._order.append(item.evidence_id)
            return True
        if len(item.full_text) > len(existing.full_text):
            self._items[item.evidence_id] = existing.model_copy(
                update={"full_text": item.full_text}
            )
        return False

    def put_many(self, items: Iterable[StoredEvidence]) -> list[StoredEvidence]:
        """Store many items and return only those newly inserted."""
        inserted: list[StoredEvidence] = []
        for item in items:
            if self.put(item):
                inserted.append(item)
        return inserted

    def exists(self, evidence_id: str) -> bool:
        return evidence_id in self._items

    def get(self, evidence_id: str) -> StoredEvidence | None:
        return self._items.get(evidence_id)

    def ids(self) -> set[str]:
        return set(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def all_items(self) -> list[StoredEvidence]:
        return [self._items[ev_id] for ev_id in self._order]

    def by_groups(self, groups: Sequence[SourceGroup]) -> list[StoredEvidence]:
        allowed = set(groups)
        return [
            self._items[ev_id]
            for ev_id in self._order
            if self._items[ev_id].source_group in allowed
        ]
