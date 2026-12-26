from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from app.api.schemas import GalleryDetailResponse, GallerySummaryItem
from app.guardrails.redaction import redact_report
from app.report.schema import UpgradeReport

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,127}$")


@dataclass(frozen=True, slots=True)
class GalleryEntry:
    slug: str
    generated_at: str
    report: UpgradeReport


def _gallery_sort_key(entry: GalleryEntry) -> tuple[int, int, str]:
    """Sort snapshot reports with findings first, then other reports with findings, then empty."""
    rep = entry.report
    finding_count = len(rep.findings)
    is_snapshot_based = bool(rep.coverage.sources_found)
    if finding_count > 0 and is_snapshot_based:
        tier = 0
    elif finding_count > 0:
        tier = 1
    else:
        tier = 2
    return (tier, -finding_count, entry.slug)


class StaticGallery:
    """Read-only static store of precomputed popular upgrade reports (zero LLM calls)."""

    def __init__(self, entries: dict[str, GalleryEntry]) -> None:
        self._entries = dict(sorted(entries.items()))

    @classmethod
    def from_directory(cls, directory: Path) -> StaticGallery:
        entries: dict[str, GalleryEntry] = {}
        if not directory.exists() or not directory.is_dir():
            return cls(entries)

        for path in sorted(directory.glob("*.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                slug = str(raw.get("slug") or path.stem).strip().lower()
                if not _SLUG_RE.match(slug):
                    continue
                generated_at = str(raw.get("generated_at") or "2026-12-26")
                report_data = raw.get("report") if isinstance(raw.get("report"), dict) else raw
                report = redact_report(UpgradeReport.model_validate(report_data))
                entries[slug] = GalleryEntry(slug=slug, generated_at=generated_at, report=report)
            except Exception:
                continue
        return cls(entries)

    def __len__(self) -> int:
        return len(self._entries)

    def list_items(self) -> list[GallerySummaryItem]:
        items: list[GallerySummaryItem] = []
        for entry in sorted(self._entries.values(), key=_gallery_sort_key):
            rep = entry.report
            items.append(
                GallerySummaryItem(
                    slug=entry.slug,
                    package=rep.package,
                    from_version=rep.from_version,
                    to_version=rep.to_version,
                    verdict=rep.verdict,
                    mode=rep.mode,
                    finding_count=len(rep.findings),
                    generated_at=entry.generated_at,
                    summary=rep.summary,
                    permalink_url=f"/r/{entry.slug}",
                    badge_url=f"/badge/{entry.slug}.svg",
                    api_url=f"/v1/gallery/{entry.slug}",
                )
            )
        return items

    def get(self, slug: str) -> GalleryEntry | None:
        cleaned = slug.strip().lower()
        if not _SLUG_RE.match(cleaned):
            return None
        return self._entries.get(cleaned)

    def detail(self, slug: str) -> GalleryDetailResponse | None:
        entry = self.get(slug)
        if entry is None:
            return None
        return GalleryDetailResponse(
            slug=entry.slug,
            generated_at=entry.generated_at,
            permalink_url=f"/r/{entry.slug}",
            badge_url=f"/badge/{entry.slug}.svg",
            report=entry.report,
        )
