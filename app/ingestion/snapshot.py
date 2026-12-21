import json
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from app.db.repository import IngestionStore
from app.ingestion.exceptions import IngestionError
from app.ingestion.github_client import GitHubClient
from app.ingestion.models import IngestedCase, SnapshotFileContent

SNAPSHOT_SCHEMA_VERSION = 2

_NON_PUBLIC_ROOTS = frozenset({"tests", "test", "testing", "docs", "doc", "scripts", "examples"})


class SnapshotFileCaps(BaseModel):
    max_files: int = Field(default=25, ge=1)
    max_bytes_per_file: int = Field(default=65_536, ge=1024)
    max_total_bytes: int = Field(default=512_000, ge=1024)


class SnapshotExportStats(BaseModel):
    path: Path
    schema_version: int = SNAPSHOT_SCHEMA_VERSION
    total_bytes: int = Field(default=0, ge=0)
    file_contents_bytes: int = Field(default=0, ge=0)
    files_captured: int = Field(default=0, ge=0)
    files_skipped: int = Field(default=0, ge=0)
    truncated: bool = False
    note: str | None = None


def is_package_python_path(path: str) -> bool:
    """Return True if path is a .py file outside non-public roots (tests/docs/scripts/examples)."""
    normalized = path.strip().strip("/").replace("\\", "/")
    if not normalized.endswith(".py"):
        return False
    parts = [p for p in normalized.split("/") if p]
    if not parts:
        return False
    return parts[0].lower() not in _NON_PUBLIC_ROOTS


def is_public_python_module_path(path: str) -> bool:
    """Return True if path is a public .py module (no '_' components except __init__.py)."""
    if not is_package_python_path(path):
        return False
    normalized = path.strip().strip("/").replace("\\", "/")
    parts = [p for p in normalized.split("/") if p]
    for idx, part in enumerate(parts):
        is_last = idx == len(parts) - 1
        if is_last and part == "__init__.py":
            continue
        if part.startswith("_"):
            return False
    return True


def discover_public_init_paths(changed_py_paths: Sequence[str]) -> list[str]:
    """Return public package & subpackage __init__.py paths that may re-export changed files."""
    normalized_changed = {p.strip().strip("/").replace("\\", "/") for p in changed_py_paths}
    inits: set[str] = set()
    for raw in normalized_changed:
        if not is_package_python_path(raw):
            continue
        parts = [p for p in raw.split("/") if p]
        if len(parts) < 2:
            continue
        dir_parts = parts[:-1]
        for idx in range(len(dir_parts)):
            prefix = dir_parts[: idx + 1]
            # Skip private directories and bare 'src/' layout root unless explicitly changed.
            if any(seg.startswith("_") for seg in prefix):
                break
            candidate = "/".join([*prefix, "__init__.py"])
            if prefix == ["src"] and candidate not in normalized_changed:
                continue
            inits.add(candidate)
    return sorted(inits)


def bound_file_contents(
    contents: Sequence[SnapshotFileContent],
    *,
    caps: SnapshotFileCaps | None = None,
) -> tuple[list[SnapshotFileContent], int, int, bool, str | None]:
    """Enforce max_files, max_bytes_per_file, and max_total_bytes over SnapshotFileContent items."""
    resolved_caps = caps or SnapshotFileCaps()
    kept: list[SnapshotFileContent] = []
    used_bytes = 0
    skipped = 0
    truncated = False

    ordered = sorted(
        contents,
        key=lambda item: (not item.path.endswith("__init__.py"), item.path),
    )
    for item in ordered:
        if len(kept) >= resolved_caps.max_files:
            skipped += 1
            truncated = True
            continue

        from_bytes = len((item.from_content or "").encode("utf-8"))
        to_bytes = len((item.to_content or "").encode("utf-8"))
        if (
            from_bytes > resolved_caps.max_bytes_per_file
            or to_bytes > resolved_caps.max_bytes_per_file
        ):
            skipped += 1
            truncated = True
            continue

        pair_bytes = from_bytes + to_bytes
        if used_bytes + pair_bytes > resolved_caps.max_total_bytes:
            skipped += 1
            truncated = True
            continue

        used_bytes += pair_bytes
        kept.append(item)

    note: str | None = None
    if truncated:
        note = (
            f"Snapshot file contents truncated: captured {len(kept)} file(s) "
            f"({used_bytes} bytes), skipped {skipped} file(s) under configured caps."
        )
    return kept, used_bytes, skipped, truncated, note


async def fetch_changed_py_file_contents(
    case: IngestedCase,
    github: GitHubClient,
    *,
    caps: SnapshotFileCaps | None = None,
    max_reexport_depth: int = 5,
) -> tuple[list[SnapshotFileContent], bool, str | None]:
    """Fetch bounded before/after contents of public __init__.py, defining, and public .py files."""
    from app.signals.symbol_map import discover_reexport_target_paths

    resolved_caps = caps or SnapshotFileCaps()
    state = case.sync_state
    comp = case.compare_result
    if comp is None or not (state.repo_owner and state.repo_name):
        return [], False, "Compare result or repository slug unavailable; skipped file fetch."

    changed_pkg_py = {
        f.filename.strip().strip("/").replace("\\", "/")
        for f in comp.files
        if is_package_python_path(f.filename)
    }
    if not changed_pkg_py:
        return [], False, None

    changed_public_py = {p for p in changed_pkg_py if is_public_python_module_path(p)}
    public_init_paths = discover_public_init_paths(sorted(changed_pkg_py))

    # Cache raw fetches so no path is fetched twice across init traversal and final selection.
    raw_cache: dict[str, tuple[str | None, str | None, str | None, str | None]] = {}

    async def _fetch_pair(path: str) -> tuple[str | None, str | None, str | None, str | None]:
        if path in raw_cache:
            return raw_cache[path]
        from_pair = await github.get_file_at_tag(
            state.repo_owner or "",
            state.repo_name or "",
            path,
            ref=comp.base_tag,
            max_bytes=resolved_caps.max_bytes_per_file,
        )
        to_pair = await github.get_file_at_tag(
            state.repo_owner or "",
            state.repo_name or "",
            path,
            ref=comp.head_tag,
            max_bytes=resolved_caps.max_bytes_per_file,
        )
        from_text, from_url = from_pair if from_pair is not None else (None, None)
        to_text, to_url = to_pair if to_pair is not None else (None, None)
        result = (from_text, from_url, to_text, to_url)
        raw_cache[path] = result
        return result

    existing_init_paths: set[str] = set()
    defining_changed_paths: set[str] = set()
    visited_inits: set[str] = set()
    queue: list[tuple[str, int]] = [(p, 0) for p in public_init_paths]

    while queue:
        init_path, depth = queue.pop(0)
        if init_path in visited_inits or depth > max_reexport_depth:
            continue
        visited_inits.add(init_path)

        from_text, _, to_text, _ = await _fetch_pair(init_path)
        if from_text is None and to_text is None:
            continue

        existing_init_paths.add(init_path)
        from_targets = (
            set(discover_reexport_target_paths(init_path, from_text)[0]) if from_text else set()
        )
        to_targets = (
            set(discover_reexport_target_paths(init_path, to_text)[0]) if to_text else set()
        )
        reexport_changed_targets = from_targets ^ to_targets

        for target_path in sorted(from_targets | to_targets):
            if target_path in changed_pkg_py or target_path in reexport_changed_targets:
                defining_changed_paths.add(target_path)
            if (
                target_path.endswith("/__init__.py")
                and target_path not in visited_inits
                and depth < max_reexport_depth
            ):
                sub_prefix = target_path[: -len("__init__.py")]
                if (
                    target_path in changed_pkg_py
                    or target_path in reexport_changed_targets
                    or any(p.startswith(sub_prefix) for p in changed_pkg_py)
                ):
                    queue.append((target_path, depth + 1))

    # Prioritize: (1) __init__.py files needed for symbol maps, (2) changed defining modules,
    # (3) remaining changed public-path .py modules.
    ordered_paths: list[str] = []
    seen_ordered: set[str] = set()
    for group in (
        sorted(existing_init_paths),
        sorted(defining_changed_paths),
        sorted(changed_public_py),
    ):
        for p in group:
            if p not in seen_ordered:
                seen_ordered.add(p)
                ordered_paths.append(p)

    fetched: list[SnapshotFileContent] = []
    used_bytes = 0
    skipped = 0
    truncated = False

    for path in ordered_paths:
        if len(fetched) >= resolved_caps.max_files:
            skipped += 1
            truncated = True
            continue

        from_text, from_url, to_text, to_url = await _fetch_pair(path)
        if from_text is None and to_text is None:
            skipped += 1
            truncated = True
            continue

        pair_bytes = len((from_text or "").encode("utf-8")) + len((to_text or "").encode("utf-8"))
        if used_bytes + pair_bytes > resolved_caps.max_total_bytes:
            skipped += 1
            truncated = True
            continue

        used_bytes += pair_bytes
        fetched.append(
            SnapshotFileContent(
                path=path,
                from_ref=comp.base_tag,
                to_ref=comp.head_tag,
                from_content=from_text,
                to_content=to_text,
                from_url=from_url,
                to_url=to_url,
            )
        )

    note: str | None = None
    if truncated:
        note = (
            f"Fetched {len(fetched)} .py file(s) (init + changed defining/public modules, "
            f"{used_bytes} bytes); skipped {skipped} file(s) due to snapshot size caps."
        )
    return fetched, truncated, note


def _iter_snapshot_records(
    case: IngestedCase,
    *,
    file_contents: Sequence[SnapshotFileContent] = (),
    file_contents_truncated: bool = False,
    file_contents_note: str | None = None,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = [
        {
            "record_type": "snapshot_meta",
            "data": {
                "schema_version": SNAPSHOT_SCHEMA_VERSION,
                "files_captured": len(file_contents),
                "file_contents_truncated": file_contents_truncated,
                "file_contents_note": file_contents_note,
            },
        },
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
    for fc in sorted(file_contents, key=lambda item: item.path):
        records.append({"record_type": "changed_file_content", "data": fc.model_dump(mode="json")})
    return records


def export_snapshot_with_stats(
    store: IngestionStore,
    package: str,
    from_version: str,
    to_version: str,
    out_dir: Path,
    *,
    snapshot_date: date | None = None,
    file_contents: Sequence[SnapshotFileContent] | None = None,
    caps: SnapshotFileCaps | None = None,
) -> SnapshotExportStats:
    version_window = f"{from_version}..{to_version}"
    case = store.load_case_data(package, version_window)
    if case is None:
        raise IngestionError(
            f"No ingested data found for {package!r} ({version_window}). "
            f"Run 'repo-analyst ingest {package} --from {from_version} --to {to_version}' first."
        )

    raw_files = (
        list(file_contents) if file_contents is not None else list(case.changed_file_contents)
    )
    kept_files, files_bytes, skipped, truncated, note = bound_file_contents(raw_files, caps=caps)

    out_dir.mkdir(parents=True, exist_ok=True)
    dated = snapshot_date or datetime.now(UTC).date()
    target = out_dir / f"{dated.isoformat()}.jsonl"

    records = _iter_snapshot_records(
        case,
        file_contents=kept_files,
        file_contents_truncated=truncated or case.file_contents_truncated,
        file_contents_note=note or case.file_contents_note,
    )
    serialized = (
        "\n".join(json.dumps(record, sort_keys=True, ensure_ascii=False) for record in records)
        + "\n"
    )
    target.write_text(serialized, encoding="utf-8")

    return SnapshotExportStats(
        path=target,
        schema_version=SNAPSHOT_SCHEMA_VERSION,
        total_bytes=len(serialized.encode("utf-8")),
        file_contents_bytes=files_bytes,
        files_captured=len(kept_files),
        files_skipped=skipped,
        truncated=truncated,
        note=note,
    )


def export_snapshot(
    store: IngestionStore,
    package: str,
    from_version: str,
    to_version: str,
    out_dir: Path,
    *,
    snapshot_date: date | None = None,
    file_contents: Sequence[SnapshotFileContent] | None = None,
    caps: SnapshotFileCaps | None = None,
) -> Path:
    stats = export_snapshot_with_stats(
        store,
        package,
        from_version,
        to_version,
        out_dir,
        snapshot_date=snapshot_date,
        file_contents=file_contents,
        caps=caps,
    )
    return stats.path


def load_snapshot(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        records.append(json.loads(line))
    return records
