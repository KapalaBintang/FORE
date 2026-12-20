import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from app.db.repository import IngestionStore
from app.ingestion.exceptions import IngestionError
from app.ingestion.models import IngestedCase


def _iter_snapshot_records(case: IngestedCase) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = [
        {"record_type": "sync_state", "data": case.sync_state.model_dump(mode="json")},
    ]
    for version in sorted(case.versions, key=lambda v: v.version):
        records.append({"record_type": "version", "data": version.model_dump(mode="json")})
    for release in sorted(case.releases, key=lambda r: r.tag_name):
        records.append({"record_type": "release", "data": release.model_dump(mode="json")})
    for section in sorted(case.changelog_sections, key=lambda s: (s.source_path, s.heading)):
        records.append(
            {"record_type": "changelog_section", "data": section.model_dump(mode="json")}
        )
    if case.compare_result is not None:
        records.append(
            {
                "record_type": "compare_result",
                "data": case.compare_result.model_dump(mode="json"),
            }
        )
    for pr in sorted(case.pull_requests, key=lambda item: item.number):
        records.append({"record_type": "pull_request", "data": pr.model_dump(mode="json")})
    for issue in sorted(case.issues, key=lambda item: item.number):
        records.append({"record_type": "issue", "data": issue.model_dump(mode="json")})
    return records


def export_snapshot(
    store: IngestionStore,
    package: str,
    from_version: str,
    to_version: str,
    out_dir: Path,
    *,
    snapshot_date: date | None = None,
) -> Path:
    version_window = f"{from_version}..{to_version}"
    case = store.load_case_data(package, version_window)
    if case is None:
        raise IngestionError(
            f"No ingested data found for {package!r} ({version_window}). "
            f"Run 'repo-analyst ingest {package} --from {from_version} --to {to_version}' first."
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    dated = snapshot_date or datetime.now(UTC).date()
    target = out_dir / f"{dated.isoformat()}.jsonl"

    lines = [
        json.dumps(record, sort_keys=True, ensure_ascii=False)
        for record in _iter_snapshot_records(case)
    ]
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def load_snapshot(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        records.append(json.loads(line))
    return records
