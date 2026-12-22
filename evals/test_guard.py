import hashlib
import json
import subprocess
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from evals.schema import EvalCase, SplitFilter
from evals.validate import compute_file_sha256

DEFAULT_TEST_RUNS_LEDGER = Path("evals/results/test_split_runs.jsonl")


class TestSplitRerunError(ValueError):
    """Raised when a split=test evaluation is rerun for an already-recorded prompt/config hash."""


class TestSplitRunRecord(BaseModel):
    run_at: datetime
    git_commit: str
    model: str
    dataset: str
    dataset_sha256: str
    suite: str
    split: SplitFilter = "test"
    mode: str | None = None
    config_hash: str
    test_case_ids: list[str] = Field(default_factory=list)
    prompt_versions: dict[str, str] = Field(default_factory=dict)
    allow_test_rerun: bool = False


def get_current_git_commit() -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        sha = proc.stdout.strip()
        return sha if proc.returncode == 0 and sha else "unknown"
    except Exception:
        return "unknown"


def compute_dataset_hash(dataset_label: str, cases: Sequence[EvalCase]) -> str:
    path = Path(dataset_label)
    if path.is_file():
        return compute_file_sha256(path)
    canonical = json.dumps(
        [c.model_dump(mode="json") for c in cases],
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_eval_config_hash(
    *,
    suite: str,
    mode: str | None,
    dataset_sha256: str,
    model_name: str | None,
    prompt_versions: Mapping[str, str] | None = None,
    extra_config: Mapping[str, Any] | None = None,
) -> str:
    payload = {
        "suite": suite,
        "mode": mode,
        "dataset_sha256": dataset_sha256,
        "model": model_name or "none",
        "prompt_versions": dict(sorted((prompt_versions or {}).items())),
        "extra_config": dict(sorted((extra_config or {}).items())),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_test_split_runs(ledger_path: Path = DEFAULT_TEST_RUNS_LEDGER) -> list[TestSplitRunRecord]:
    if not ledger_path.is_file():
        return []
    records: list[TestSplitRunRecord] = []
    for raw in ledger_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        records.append(TestSplitRunRecord.model_validate_json(line))
    return records


def guard_and_record_test_split_run(
    *,
    split: SplitFilter,
    suite: str,
    mode: str | None,
    dataset_label: str,
    cases: Sequence[EvalCase],
    selected_cases: Sequence[EvalCase] | None = None,
    model_name: str | None = None,
    prompt_versions: Mapping[str, str] | None = None,
    extra_config: Mapping[str, Any] | None = None,
    allow_test_rerun: bool = False,
    ledger_path: Path | None = None,
    now: datetime | None = None,
    git_commit: str | None = None,
) -> TestSplitRunRecord | None:
    """Enforce test-split discipline whenever selected cases include any split=test case."""
    effective_selected = list(selected_cases) if selected_cases is not None else list(cases)
    test_case_ids = [c.id for c in effective_selected if c.split == "test"]
    includes_test = split == "test" or bool(test_case_ids)
    if not includes_test:
        return None

    if suite == "report" and split == "all" and test_case_ids and not allow_test_rerun:
        preview = ", ".join(test_case_ids[:5])
        extra = f" (+{len(test_case_ids) - 5} more)" if len(test_case_ids) > 5 else ""
        raise TestSplitRerunError(
            f"Refusing report eval with --split all because selected cases include "
            f"{len(test_case_ids)} split=test case(s) ({preview}{extra}). "
            "Use --split dev, run --split test intentionally, or pass --allow-test-rerun."
        )

    target_ledger = ledger_path or DEFAULT_TEST_RUNS_LEDGER
    ds_hash = compute_dataset_hash(dataset_label, cases)
    merged_extra = dict(extra_config or {})
    merged_extra["split"] = split
    cfg_hash = compute_eval_config_hash(
        suite=suite,
        mode=mode,
        dataset_sha256=ds_hash,
        model_name=model_name,
        prompt_versions=prompt_versions,
        extra_config=merged_extra,
    )

    existing = load_test_split_runs(target_ledger)
    prior = next((r for r in existing if r.config_hash == cfg_hash), None)
    if prior is not None and not allow_test_rerun:
        raise TestSplitRerunError(
            f"Refusing second test-split evaluation (split={split}) for identical prompt/config "
            f"hash {cfg_hash[:12]} (previously run at {prior.run_at.isoformat()} on commit "
            f"{prior.git_commit[:12]}). Pass --allow-test-rerun to override."
        )

    record = TestSplitRunRecord(
        run_at=now or datetime.now(UTC),
        git_commit=git_commit or get_current_git_commit(),
        model=model_name or "none",
        dataset=dataset_label,
        dataset_sha256=ds_hash,
        suite=suite,
        split=split,
        mode=mode,
        config_hash=cfg_hash,
        test_case_ids=test_case_ids,
        prompt_versions=dict(sorted((prompt_versions or {}).items())),
        allow_test_rerun=allow_test_rerun,
    )
    target_ledger.parent.mkdir(parents=True, exist_ok=True)
    with target_ledger.open("a", encoding="utf-8") as fh:
        fh.write(record.model_dump_json() + "\n")
    return record
