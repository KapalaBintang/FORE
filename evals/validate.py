import hashlib
from pathlib import Path

from pydantic import BaseModel, Field

from app.ingestion.models import IngestedCase
from app.retrieval.indexer import load_case_from_snapshot
from app.retrieval.urls import normalize_url
from evals.schema import load_eval_cases


class DatasetViolation(BaseModel):
    case_id: str
    rule: str
    message: str


class DatasetValidationResult(BaseModel):
    dataset: str
    case_count: int = Field(default=0, ge=0)
    ok: bool = True
    violations: list[DatasetViolation] = Field(default_factory=list)


class DatasetValidationError(ValueError):
    """Raised when an eval dataset fails pre-run validation."""

    def __init__(self, result: DatasetValidationResult) -> None:
        self.result = result
        super().__init__(format_validation_report(result))


def compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65_536):
            h.update(chunk)
    return h.hexdigest()


def collect_snapshot_urls(case: IngestedCase) -> set[str]:
    """Return every normalized source URL present inside an IngestedCase snapshot."""
    urls: set[str] = set()

    def _add(raw: str | None) -> None:
        if not raw:
            return
        norm = normalize_url(raw)
        if norm:
            urls.add(norm)

    for ver in case.versions:
        _add(ver.pypi_url)
        _add(f"https://pypi.org/pypi/{ver.package}/{ver.version}/json")
    for rel in case.releases:
        _add(rel.url)
    for sec in case.changelog_sections:
        _add(sec.url)
    if case.compare_result is not None:
        _add(case.compare_result.url)
        for commit in case.compare_result.commits:
            _add(commit.url)
    for pr in case.pull_requests:
        _add(pr.url)
    for issue in case.issues:
        _add(issue.url)
    for fc in case.changed_file_contents:
        _add(fc.from_url)
        _add(fc.to_url)

    return urls


def validate_eval_dataset(dataset_path: Path) -> DatasetValidationResult:
    """Validate an eval JSONL dataset deterministically (zero LLM calls)."""
    cases = load_eval_cases(dataset_path)
    violations: list[DatasetViolation] = []

    def _fail(case_id: str, rule: str, message: str) -> None:
        violations.append(DatasetViolation(case_id=case_id, rule=rule, message=message))

    seen_ids: set[str] = set()
    url_cache: dict[Path, set[str]] = {}
    sha_cache: dict[Path, str] = {}

    for case in cases:
        cid = case.id

        # 1. Unique case ids.
        if cid in seen_ids:
            _fail(cid, "duplicate_id", f"Duplicate case id {cid!r}.")
        else:
            seen_ids.add(cid)

        # 2. Split required and in {dev, test}.
        if case.split not in ("dev", "test"):
            _fail(cid, "missing_split", "Field 'split' is required and must be 'dev' or 'test'.")

        # 3. Category / verdict consistency.
        if case.category == "low_coverage" and case.expected_verdict != "unknown":
            _fail(
                cid,
                "low_coverage_verdict",
                "Category 'low_coverage' must expect verdict 'unknown', "
                f"got {case.expected_verdict!r}.",
            )
        if case.category == "minor_control" and case.gold_findings:
            _fail(
                cid,
                "minor_control_has_gold_findings",
                "Category 'minor_control' must have empty gold_findings, "
                f"found {len(case.gold_findings)}.",
            )

        # 4. Snapshot path, single-snapshot directory, sha256, and gold_source_urls presence.
        if not case.snapshot_path or not case.snapshot_path.strip():
            _fail(cid, "missing_snapshot_path", "Field 'snapshot_path' is required.")
            continue

        snap_path = Path(case.snapshot_path)
        if not snap_path.is_file():
            _fail(
                cid,
                "missing_snapshot_file",
                f"Snapshot file does not exist or is not a file: {snap_path}",
            )
            continue

        # One snapshot file per directory.
        sibling_jsonls = sorted(p for p in snap_path.parent.glob("*.jsonl") if p.is_file())
        if len(sibling_jsonls) > 1:
            _fail(
                cid,
                "multiple_snapshots_in_dir",
                f"Snapshot directory {snap_path.parent} contains {len(sibling_jsonls)} "
                ".jsonl files (expected exactly 1).",
            )

        # Snapshot sha256 required when snapshot_path is set and must match file content.
        if not case.snapshot_sha256 or not case.snapshot_sha256.strip():
            _fail(
                cid,
                "missing_snapshot_sha256",
                "Field 'snapshot_sha256' is required when 'snapshot_path' is set.",
            )
        else:
            resolved_snap = snap_path.resolve()
            actual_sha = sha_cache.get(resolved_snap)
            if actual_sha is None:
                actual_sha = compute_file_sha256(snap_path)
                sha_cache[resolved_snap] = actual_sha
            expected_sha = case.snapshot_sha256.strip().lower()
            if actual_sha.lower() != expected_sha:
                _fail(
                    cid,
                    "snapshot_sha256_mismatch",
                    f"Snapshot sha256 mismatch: expected {expected_sha}, actual {actual_sha}.",
                )

        # Every gold_source_urls entry must exist among normalized URLs in this case's snapshot.
        resolved_snap = snap_path.resolve()
        snap_urls = url_cache.get(resolved_snap)
        if snap_urls is None:
            try:
                loaded_case = load_case_from_snapshot(snap_path)
                snap_urls = collect_snapshot_urls(loaded_case)
            except Exception as exc:
                _fail(cid, "unreadable_snapshot", f"Failed to load snapshot {snap_path}: {exc}")
                continue
            url_cache[resolved_snap] = snap_urls

        for idx, gf in enumerate(case.gold_findings):
            for raw_url in gf.gold_source_urls:
                norm_url = normalize_url(raw_url)
                if not norm_url or norm_url not in snap_urls:
                    _fail(
                        cid,
                        "missing_gold_source_url",
                        f"gold_findings[{idx}] URL {raw_url!r} (normalized: {norm_url!r}) "
                        f"not found in snapshot {snap_path.name}.",
                    )

    return DatasetValidationResult(
        dataset=str(dataset_path),
        case_count=len(cases),
        ok=not violations,
        violations=violations,
    )


def format_validation_report(result: DatasetValidationResult) -> str:
    if result.ok:
        return f"Dataset valid: {result.dataset} ({result.case_count} case(s), 0 violations)."
    lines = [
        f"Dataset validation failed: {result.dataset} "
        f"({result.case_count} case(s), {len(result.violations)} violation(s)):"
    ]
    for v in result.violations:
        lines.append(f"  - [{v.case_id}] ({v.rule}) {v.message}")
    return "\n".join(lines)
