import hashlib
import json
from datetime import date
from pathlib import Path

from typer.testing import CliRunner

from app.cli import app as cli_app
from app.ingestion.models import ChangedFile, SnapshotFileContent
from app.ingestion.snapshot import export_snapshot_with_stats
from tests.test_mcp_tools import make_fixture_case, populate_memory_store


def _write_case_snapshot(
    snap_dir: Path, *, snapshot_date: date = date(2026, 3, 20)
) -> tuple[Path, str]:
    case = make_fixture_case()
    assert case.compare_result is not None
    case.compare_result.files.append(ChangedFile(filename="httpx/__init__.py", status="modified"))
    stats = export_snapshot_with_stats(
        populate_memory_store(case),
        "httpx",
        "0.27.0",
        "0.28.0",
        snap_dir,
        snapshot_date=snapshot_date,
        file_contents=[
            SnapshotFileContent(
                path="httpx/__init__.py",
                from_ref="0.27.0",
                to_ref="0.28.0",
                from_content="def old(): pass\n",
                to_content="",
                from_url="https://github.com/encode/httpx/blob/0.27.0/httpx/__init__.py",
                to_url="https://github.com/encode/httpx/blob/0.28.0/httpx/__init__.py",
            )
        ],
    )
    digest = hashlib.sha256(stats.path.read_bytes()).hexdigest()
    return stats.path, digest


def test_eval_validate_checks_all_dataset_rules_and_cli(tmp_path: Path) -> None:
    from evals.validate import validate_eval_dataset

    # 1. Valid dataset with 2 cases (dev + test), valid sha256, URLs present in snapshot.
    snap_ok_dir = tmp_path / "snaps" / "case-ok"
    snap_ok, sha_ok = _write_case_snapshot(snap_ok_dir)

    snap_ctrl_dir = tmp_path / "snaps" / "case-ctrl"
    snap_ctrl, sha_ctrl = _write_case_snapshot(snap_ctrl_dir)

    valid_dataset = tmp_path / "valid.jsonl"
    valid_rows = [
        {
            "id": "case-ok",
            "package": "httpx",
            "from_version": "0.27.0",
            "to_version": "0.28.0",
            "category": "major",
            "split": "dev",
            "expected_verdict": "high",
            "snapshot_path": str(snap_ok),
            "snapshot_sha256": sha_ok,
            "gold_findings": [
                {
                    "description": "Removed proxies parameter.",
                    "category": "signature_changed",
                    "gold_source_urls": [
                        "https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md#0280",
                        "https://github.com/encode/httpx/blob/0.27.0/httpx/__init__.py",
                    ],
                }
            ],
        },
        {
            "id": "case-ctrl",
            "package": "httpx",
            "from_version": "0.27.0",
            "to_version": "0.28.0",
            "category": "minor_control",
            "split": "test",
            "expected_verdict": "low",
            "snapshot_path": str(snap_ctrl),
            "snapshot_sha256": sha_ctrl,
            "gold_findings": [],
        },
    ]
    valid_dataset.write_text("\n".join(json.dumps(r) for r in valid_rows) + "\n", encoding="utf-8")

    ok_result = validate_eval_dataset(valid_dataset)
    assert ok_result.ok is True
    assert ok_result.violations == []

    runner = CliRunner()
    cli_ok = runner.invoke(cli_app, ["eval-validate", str(valid_dataset)])
    assert cli_ok.exit_code == 0, cli_ok.stdout

    # 2. Invalid dataset triggering EVERY rule (all reported with case_id).
    multi_dir = tmp_path / "snaps" / "case-multi"
    snap_m1, sha_m1 = _write_case_snapshot(multi_dir, snapshot_date=date(2026, 3, 20))
    _write_case_snapshot(multi_dir, snapshot_date=date(2026, 3, 21))

    bad_dataset = tmp_path / "bad.jsonl"
    bad_rows = [
        # Duplicate id #1 + missing split + missing snapshot_sha256 + wrong URL in snapshot
        {
            "id": "dup-case",
            "package": "httpx",
            "from_version": "0.27.0",
            "to_version": "0.28.0",
            "category": "major",
            "expected_verdict": "high",
            "snapshot_path": str(snap_ok),
            "gold_findings": [
                {
                    "description": "Missing URL finding.",
                    "category": "api_removed",
                    "gold_source_urls": ["https://github.com/encode/httpx/issues/999999"],
                }
            ],
        },
        # Duplicate id #2 + missing snapshot file
        {
            "id": "dup-case",
            "package": "httpx",
            "from_version": "0.27.0",
            "to_version": "0.28.0",
            "category": "major",
            "split": "dev",
            "expected_verdict": "high",
            "snapshot_path": str(tmp_path / "snaps" / "does-not-exist.jsonl"),
            "snapshot_sha256": "0" * 64,
            "gold_findings": [],
        },
        # Bad sha256 + multiple .jsonl files in directory
        {
            "id": "bad-sha-multi",
            "package": "httpx",
            "from_version": "0.27.0",
            "to_version": "0.28.0",
            "category": "major",
            "split": "dev",
            "expected_verdict": "high",
            "snapshot_path": str(snap_m1),
            "snapshot_sha256": "deadbeef" * 8,
            "gold_findings": [],
        },
        # low_coverage must expect unknown
        {
            "id": "bad-low-cov",
            "package": "httpx",
            "from_version": "0.27.0",
            "to_version": "0.28.0",
            "category": "low_coverage",
            "split": "test",
            "expected_verdict": "low",
            "snapshot_path": str(snap_ok),
            "snapshot_sha256": sha_ok,
            "gold_findings": [],
        },
        # minor_control must have no gold_findings
        {
            "id": "bad-ctrl",
            "package": "httpx",
            "from_version": "0.27.0",
            "to_version": "0.28.0",
            "category": "minor_control",
            "split": "test",
            "expected_verdict": "low",
            "snapshot_path": str(snap_ok),
            "snapshot_sha256": sha_ok,
            "gold_findings": [
                {
                    "description": "Should not exist in minor_control.",
                    "category": "other",
                    "gold_source_urls": [
                        "https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"
                    ],
                }
            ],
        },
    ]
    bad_dataset.write_text("\n".join(json.dumps(r) for r in bad_rows) + "\n", encoding="utf-8")

    bad_result = validate_eval_dataset(bad_dataset)
    assert bad_result.ok is False
    by_case: dict[str, list[str]] = {}
    for v in bad_result.violations:
        by_case.setdefault(v.case_id, []).append(v.rule)

    assert "duplicate_id" in by_case["dup-case"]
    assert "missing_split" in by_case["dup-case"]
    assert "missing_snapshot_sha256" in by_case["dup-case"]
    assert "missing_gold_source_url" in by_case["dup-case"]
    assert "missing_snapshot_file" in by_case["dup-case"]
    assert "snapshot_sha256_mismatch" in by_case["bad-sha-multi"]
    assert "multiple_snapshots_in_dir" in by_case["bad-sha-multi"]
    assert "low_coverage_verdict" in by_case["bad-low-cov"]
    assert "minor_control_has_gold_findings" in by_case["bad-ctrl"]

    cli_bad = runner.invoke(cli_app, ["eval-validate", str(bad_dataset)])
    assert cli_bad.exit_code == 1
    assert "dup-case" in (cli_bad.stdout + cli_bad.stderr)
    assert "bad-sha-multi" in (cli_bad.stdout + cli_bad.stderr)
    assert "bad-low-cov" in (cli_bad.stdout + cli_bad.stderr)
    assert "bad-ctrl" in (cli_bad.stdout + cli_bad.stderr)


def test_retrieval_eval_honors_split_filter(tmp_path: Path) -> None:
    from evals.runner import run_retrieval_eval
    from evals.schema import EvalCase, GoldFinding

    class _FakeRetriever:
        def retrieve(
            self,
            query: str,
            *,
            top_k: int = 5,
            package=None,
            version_window=None,
            source_types=None,
        ):
            return []

    cases = [
        EvalCase(
            id="dev-1",
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            category="major",
            split="dev",
            expected_verdict="high",
            gold_findings=[
                GoldFinding(
                    description="Break",
                    category="api_removed",
                    gold_source_urls=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
                )
            ],
        ),
        EvalCase(
            id="test-1",
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            category="major",
            split="test",
            expected_verdict="high",
            gold_findings=[
                GoldFinding(
                    description="Break 2",
                    category="api_removed",
                    gold_source_urls=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
                )
            ],
        ),
    ]

    dev_out, _ = run_retrieval_eval(
        cases,
        _FakeRetriever(),  # type: ignore[arg-type]
        dataset_label="inline.jsonl",
        split="dev",
        out_path=tmp_path / "ret_dev.json",
    )
    assert dev_out.split == "dev"
    assert [c.case_id for c in dev_out.cases] == ["dev-1"]


def test_eval_aborts_automatically_on_invalid_dataset_before_db_or_llm(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import app.cli as cli_mod
    from app.config import Settings

    bad_dataset = tmp_path / "invalid_eval.jsonl"
    bad_dataset.write_text(
        json.dumps(
            {
                "id": "invalid-case-1",
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "category": "low_coverage",
                "expected_verdict": "high",
                "gold_findings": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    def _forbid_db(_url: str):
        raise AssertionError("eval must abort on invalid dataset before touching DB or LLM")

    monkeypatch.setattr(cli_mod, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(cli_mod, "run_migrations", _forbid_db)

    runner = CliRunner()
    for suite in ("retrieval", "report"):
        res = runner.invoke(
            cli_app,
            ["eval", "--suite", suite, "--dataset", str(bad_dataset)],
        )
        assert res.exit_code == 1
        combined = res.stdout + (res.stderr or "")
        assert "invalid-case-1" in combined
        assert "missing_split" in combined
        assert "low_coverage_verdict" in combined


def test_test_split_guard_records_runs_and_blocks_duplicate_unless_allowed(
    tmp_path: Path,
) -> None:
    import pytest

    from evals.runner import run_retrieval_eval
    from evals.schema import EvalCase
    from evals.test_guard import TestSplitRerunError, load_test_split_runs

    class _FakeRetriever:
        def retrieve(
            self,
            query: str,
            *,
            top_k: int = 5,
            package=None,
            version_window=None,
            source_types=None,
        ):
            return []

    ledger = tmp_path / "results" / "test_split_runs.jsonl"
    cases = [
        EvalCase(
            id="t-1",
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            category="minor_control",
            split="test",
            expected_verdict="low",
            gold_findings=[],
        )
    ]

    # 1. First split=test run succeeds and records timestamp, commit, model, and hashes.
    run_retrieval_eval(
        cases,
        _FakeRetriever(),  # type: ignore[arg-type]
        dataset_label="inline_test.jsonl",
        split="test",
        out_path=tmp_path / "r1.json",
        test_ledger_path=ledger,
    )
    records = load_test_split_runs(ledger)
    assert len(records) == 1
    assert records[0].git_commit
    assert records[0].dataset_sha256
    assert records[0].config_hash
    assert records[0].run_at is not None

    # 2. Second split=test run with identical prompt/config hash is REFUSED.
    with pytest.raises(TestSplitRerunError, match="allow-test-rerun"):
        run_retrieval_eval(
            cases,
            _FakeRetriever(),  # type: ignore[arg-type]
            dataset_label="inline_test.jsonl",
            split="test",
            out_path=tmp_path / "r2.json",
            test_ledger_path=ledger,
        )

    # 3. Passing allow_test_rerun=True permits the rerun and records it in the ledger.
    run_retrieval_eval(
        cases,
        _FakeRetriever(),  # type: ignore[arg-type]
        dataset_label="inline_test.jsonl",
        split="test",
        out_path=tmp_path / "r3.json",
        allow_test_rerun=True,
        test_ledger_path=ledger,
    )
    records_after = load_test_split_runs(ledger)
    assert len(records_after) == 2
    assert records_after[1].allow_test_rerun is True

    # 4. Different config (e.g. k=10) gets a different config_hash and is allowed without override.
    run_retrieval_eval(
        cases,
        _FakeRetriever(),  # type: ignore[arg-type]
        dataset_label="inline_test.jsonl",
        split="test",
        k=10,
        out_path=tmp_path / "r4.json",
        test_ledger_path=ledger,
    )
    assert len(load_test_split_runs(ledger)) == 3


def test_eval_snapshot_helper_creates_case_snapshot_prints_sha256_and_leaves_dataset_untouched(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import app.cli as cli_mod
    from app.config import Settings
    from app.ingestion.models import TagMatch
    from app.ingestion.sync import SyncSummary

    dataset = tmp_path / "cases.jsonl"
    original_text = (
        json.dumps(
            {
                "id": "httpx-027-028",
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "category": "major",
                "split": "dev",
                "expected_verdict": "high",
                "gold_findings": [],
            }
        )
        + "\n"
    )
    dataset.write_text(original_text, encoding="utf-8")

    case_data = make_fixture_case()
    assert case_data.compare_result is not None
    case_data.compare_result.files.append(
        ChangedFile(filename="httpx/__init__.py", status="modified")
    )
    mem_store = populate_memory_store(case_data)
    synced_calls: list[tuple[str, str, str]] = []

    class _FakeSyncService:
        def __init__(self, *, pypi, github, store, limits=None, memory_store=None) -> None:
            self._store = store

        async def sync(
            self,
            package: str,
            from_version: str,
            to_version: str,
            *,
            repo_override: str | None = None,
        ) -> SyncSummary:
            synced_calls.append((package, from_version, to_version))
            return SyncSummary(
                package=package,
                from_version=from_version,
                to_version=to_version,
                version_window=f"{from_version}..{to_version}",
                from_tag=TagMatch(
                    version=from_version,
                    tag="0.27.0",
                    matched=True,
                    confidence="high",
                    strategy="exact",
                ),
                to_tag=TagMatch(
                    version=to_version,
                    tag="0.28.0",
                    matched=True,
                    confidence="high",
                    strategy="exact",
                ),
                status="complete",
            )

    class _NoopAsyncClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

    async def _fake_fetch_files(case, github, *, caps=None):
        return (
            [
                SnapshotFileContent(
                    path="httpx/__init__.py",
                    from_ref="0.27.0",
                    to_ref="0.28.0",
                    from_content="def old(): pass\n",
                    to_content="",
                    from_url="https://github.com/encode/httpx/blob/0.27.0/httpx/__init__.py",
                    to_url="https://github.com/encode/httpx/blob/0.28.0/httpx/__init__.py",
                )
            ],
            False,
            None,
        )

    monkeypatch.setattr(cli_mod, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(cli_mod, "run_migrations", lambda _url: [])
    monkeypatch.setattr(cli_mod, "PostgresIngestionStore", lambda _url: mem_store)
    monkeypatch.setattr(cli_mod, "PyPIClient", _NoopAsyncClient)
    monkeypatch.setattr(cli_mod, "GitHubClient", _NoopAsyncClient)
    monkeypatch.setattr(cli_mod, "SyncService", _FakeSyncService)
    monkeypatch.setattr(cli_mod, "fetch_changed_py_file_contents", _fake_fetch_files)

    out_root = tmp_path / "snapshots"
    runner = CliRunner()
    res = runner.invoke(
        cli_app,
        [
            "eval-snapshot",
            str(dataset),
            "--case",
            "httpx-027-028",
            "--out-root",
            str(out_root),
        ],
    )
    assert res.exit_code == 0, f"stdout={res.stdout!r}\nstderr={res.stderr!r}"
    assert synced_calls == [("httpx", "0.27.0", "0.28.0")]

    case_dir = out_root / "httpx-027-028"
    snap_files = list(case_dir.glob("*.jsonl"))
    assert len(snap_files) == 1
    expected_sha = hashlib.sha256(snap_files[0].read_bytes()).hexdigest()
    assert expected_sha in res.stdout
    # Must NEVER edit the dataset file.
    assert dataset.read_text(encoding="utf-8") == original_text

    # Unknown case id fails cleanly.
    res_missing = runner.invoke(
        cli_app,
        ["eval-snapshot", str(dataset), "--case", "nonexistent-id", "--out-root", str(out_root)],
    )
    assert res_missing.exit_code == 1


def test_test_split_guard_triggers_on_split_all_when_test_cases_selected(
    tmp_path: Path,
) -> None:
    import pytest

    from app.llm.base import LLMResponse, LLMUsage
    from app.report.schema import LLMReportDraft
    from evals.runner import run_report_eval, run_retrieval_eval
    from evals.schema import EvalCase
    from evals.test_guard import TestSplitRerunError, load_test_split_runs

    class _FakeRetriever:
        def retrieve(
            self,
            query: str,
            *,
            top_k: int = 5,
            package=None,
            version_window=None,
            source_types=None,
        ):
            return []

    class _FakeLLM:
        def chat(self, messages, *, tools=None, response_schema=None, temperature=0.0):
            parsed = LLMReportDraft(verdict="low", summary="Clean", findings=[])
            return LLMResponse(
                text=parsed.model_dump_json(),
                model="fake:free",
                usage=LLMUsage(prompt_tokens=5, completion_tokens=5),
                latency=0.01,
                parsed=parsed,
            )

    case_data = make_fixture_case()
    ledger = tmp_path / "results" / "test_split_runs.jsonl"
    mixed_cases = [
        EvalCase(
            id="dev-1",
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            category="minor_control",
            split="dev",
            expected_verdict="low",
            gold_findings=[],
        ),
        EvalCase(
            id="test-1",
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            category="minor_control",
            split="test",
            expected_verdict="low",
            gold_findings=[],
        ),
    ]

    # 1. Retrieval eval with split="all" including a test case triggers ledger + duplicate guard.
    run_retrieval_eval(
        mixed_cases,
        _FakeRetriever(),  # type: ignore[arg-type]
        dataset_label="mixed.jsonl",
        split="all",
        out_path=tmp_path / "ret_all_1.json",
        test_ledger_path=ledger,
    )
    assert len(load_test_split_runs(ledger)) == 1

    with pytest.raises(TestSplitRerunError, match="allow-test-rerun"):
        run_retrieval_eval(
            mixed_cases,
            _FakeRetriever(),  # type: ignore[arg-type]
            dataset_label="mixed.jsonl",
            split="all",
            out_path=tmp_path / "ret_all_2.json",
            test_ledger_path=ledger,
        )

    # 2. Report eval refuses --split all when dataset contains test cases unless allow_test_rerun.
    with pytest.raises(TestSplitRerunError, match="allow-test-rerun"):
        run_report_eval(
            mixed_cases,
            dataset_label="mixed.jsonl",
            case_loader=lambda _c: case_data,
            llm=_FakeLLM(),  # type: ignore[arg-type]
            mode="baseline-a",
            split="all",
            out_path=tmp_path / "rep_all_blocked.json",
            test_ledger_path=ledger,
        )

    # Passing allow_test_rerun=True allows it and records the run in the ledger.
    run_report_eval(
        mixed_cases,
        dataset_label="mixed.jsonl",
        case_loader=lambda _c: case_data,
        llm=_FakeLLM(),  # type: ignore[arg-type]
        mode="baseline-a",
        split="all",
        out_path=tmp_path / "rep_all_ok.json",
        allow_test_rerun=True,
        test_ledger_path=ledger,
    )
    records = load_test_split_runs(ledger)
    assert len(records) == 2
    assert records[1].suite == "report"
    assert records[1].split == "all"
    assert records[1].allow_test_rerun is True

    # 3. Dev-only dataset with split="all" does NOT trigger the test-split guard.
    run_report_eval(
        [mixed_cases[0]],
        dataset_label="dev_only.jsonl",
        case_loader=lambda _c: case_data,
        llm=_FakeLLM(),  # type: ignore[arg-type]
        mode="baseline-a",
        split="all",
        out_path=tmp_path / "rep_dev_only.json",
        test_ledger_path=ledger,
    )
    assert len(load_test_split_runs(ledger)) == 2


def test_experiments_split_defaults_to_dev_and_refuses_test(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import pytest

    import app.cli as cli_mod
    from app.config import Settings
    from app.db.chunk_store import InMemoryChunkStore
    from app.retrieval.embedder import HashEmbedder
    from evals.experiments.config import load_experiment_configs
    from evals.experiments.runner import DEFAULT_EXPERIMENTS_DIR, run_retrieval_experiments

    snap_dev, sha_dev = _write_case_snapshot(tmp_path / "snaps" / "dev-exp")
    snap_test, sha_test = _write_case_snapshot(tmp_path / "snaps" / "test-exp")
    dataset = tmp_path / "exp_cases.jsonl"
    dataset.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "id": "dev-exp",
                        "package": "httpx",
                        "from_version": "0.27.0",
                        "to_version": "0.28.0",
                        "category": "major",
                        "split": "dev",
                        "expected_verdict": "high",
                        "snapshot_path": str(snap_dev),
                        "snapshot_sha256": sha_dev,
                        "gold_findings": [
                            {
                                "description": "Removed proxies.",
                                "category": "signature_changed",
                                "gold_source_urls": [
                                    "https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"
                                ],
                            }
                        ],
                    }
                ),
                json.dumps(
                    {
                        "id": "test-exp",
                        "package": "httpx",
                        "from_version": "0.27.0",
                        "to_version": "0.28.0",
                        "category": "minor_control",
                        "split": "test",
                        "expected_verdict": "low",
                        "snapshot_path": str(snap_test),
                        "snapshot_sha256": sha_test,
                        "gold_findings": [],
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # 1. CLI refuses --split test cleanly before touching DB or configs.
    monkeypatch.setattr(cli_mod, "get_settings", lambda: Settings(_env_file=None))
    runner = CliRunner()
    res_test = runner.invoke(
        cli_app,
        ["experiments", "--dataset", str(dataset), "--split", "test"],
    )
    assert res_test.exit_code == 1
    assert "test" in (res_test.stdout + (res_test.stderr or "")).lower()

    # 2. run_retrieval_experiments refuses split="test" and filters to dev when split="dev".
    cfg = load_experiment_configs(DEFAULT_EXPERIMENTS_DIR)[0]
    case_data = make_fixture_case()
    with pytest.raises(ValueError, match="test"):
        run_retrieval_experiments(
            [cfg],
            dataset_path=dataset,
            case_loader=lambda _c: case_data,
            chunk_store=InMemoryChunkStore(),
            split="test",
            out_dir=tmp_path / "out_err",
            embedder_factory=lambda c: HashEmbedder(model_name=c.model_name, dimension=8),
        )

    report, _, _ = run_retrieval_experiments(
        [cfg],
        dataset_path=dataset,
        case_loader=lambda _c: case_data,
        chunk_store=InMemoryChunkStore(),
        split="dev",
        out_dir=tmp_path / "out_dev",
        embedder_factory=lambda c: HashEmbedder(model_name=c.model_name, dimension=8),
    )
    assert report.dataset_size == 1
    assert [c.case_id for c in report.results[0].cases] == ["dev-exp"]


def test_eval_snapshot_refuses_directory_with_existing_jsonl(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import app.cli as cli_mod
    from app.config import Settings

    dataset = tmp_path / "cases.jsonl"
    dataset.write_text(
        json.dumps(
            {
                "id": "httpx-027-028",
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "category": "major",
                "split": "dev",
                "expected_verdict": "high",
                "gold_findings": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    out_root = tmp_path / "snapshots"
    existing_dir = out_root / "httpx-027-028"
    existing_dir.mkdir(parents=True)
    existing_snap = existing_dir / "2026-03-01.jsonl"
    existing_snap.write_text('{"record_type": "sync_state"}\n', encoding="utf-8")

    def _forbid_db(_url: str):
        raise AssertionError("eval-snapshot must refuse before touching DB or GitHub")

    monkeypatch.setattr(cli_mod, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(cli_mod, "run_migrations", _forbid_db)

    runner = CliRunner()
    res = runner.invoke(
        cli_app,
        [
            "eval-snapshot",
            str(dataset),
            "--case",
            "httpx-027-028",
            "--out-root",
            str(out_root),
        ],
    )
    assert res.exit_code == 1
    combined = (res.stdout + (res.stderr or "")).lower()
    assert "already" in combined
    assert "2026-03-01.jsonl" in combined
    assert list(existing_dir.glob("*.jsonl")) == [existing_snap]


def test_deterministic_symbol_recall_reported_separately_with_zero_llm_calls() -> None:
    from app.llm.base import LLMResponse, LLMUsage
    from app.report.schema import Coverage, Finding, UpgradeReport
    from evals.report_metrics import (
        BatchedCitationCheckResult,
        BatchedFindingMatchResult,
        CitationVerdict,
        GoldMatchDecision,
        ReportedFindingDecision,
        aggregate_report_metrics,
        compute_case_symbol_recall,
        evaluate_report_case,
    )
    from evals.runner import (
        ReportEvalOutput,
        format_report_comparison_markdown,
        format_report_table,
    )
    from evals.schema import EvalCase, GoldFinding

    case = EvalCase(
        id="sym-01",
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        category="major",
        split="dev",
        expected_verdict="high",
        gold_findings=[
            GoldFinding(
                description="Removed proxies on Client and AsyncClient.",
                category="signature_changed",
                gold_source_urls=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
                symbols=["httpx.Client.__init__", "httpx.AsyncClient.__init__"],
            )
        ],
    )
    report = UpgradeReport(
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        mode="agent+signals",
        verdict="high",
        summary="Removed proxies on Client.",
        findings=[
            Finding(
                id="F-001",
                category="signature_changed",
                severity="high",
                description="Removed parameter `proxies` from `httpx.Client.__init__`.",
                affected_symbols=["httpx.Client.__init__"],
                evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
                confidence="high",
                deterministic=True,
            )
        ],
        coverage=Coverage(sources_found=["changelog"]),
    )

    # 1. Pure deterministic compute_case_symbol_recall makes ZERO LLM calls.
    sym_recall, matched_cnt, total_cnt = compute_case_symbol_recall(case, report)
    assert total_cnt == 2
    assert matched_cnt == 1
    assert sym_recall == 0.5

    # 2. evaluate_report_case keeps judge-based finding_recall separate from symbol_recall.
    class _JudgeLLM:
        def chat(self, messages, *, tools=None, response_schema=None, temperature=0.0):
            if response_schema is BatchedFindingMatchResult:
                # Deliberately return judge recall=1.0 while symbol_recall=0.5 to prove separation.
                parsed = BatchedFindingMatchResult(
                    gold_matches=[
                        GoldMatchDecision(
                            gold_index=0,
                            matched=True,
                            matched_finding_id="F-001",
                            justification="Judge matched prose.",
                        )
                    ],
                    reported_matches=[
                        ReportedFindingDecision(
                            finding_id="F-001",
                            matched=True,
                            matched_gold_index=0,
                            justification="Matches gold.",
                        )
                    ],
                )
            else:
                parsed = BatchedCitationCheckResult(
                    results=[
                        CitationVerdict(
                            finding_id="F-001", supported=True, justification="Supported."
                        )
                    ]
                )
            return LLMResponse(
                text=parsed.model_dump_json(),
                model="fake:free",
                usage=LLMUsage(prompt_tokens=10, completion_tokens=10),
                latency=0.01,
                parsed=parsed,
            )

    metrics = evaluate_report_case(
        case,
        report,
        {"https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md": "Removed proxies."},
        _JudgeLLM(),  # type: ignore[arg-type]
    )
    assert metrics.finding_recall == 1.0
    assert metrics.symbol_recall == 0.5
    assert metrics.matched_symbol_count == 1
    assert metrics.gold_symbol_count == 2

    summary = aggregate_report_metrics([metrics])
    assert summary.mean_finding_recall == 1.0
    assert summary.mean_symbol_recall == 0.5

    from datetime import UTC, datetime

    out = ReportEvalOutput(
        mode="agent+signals",
        dataset="inline.jsonl",
        split="dev",
        run_at=datetime(2026, 3, 20, tzinfo=UTC),
        summary=summary,
        cases=[metrics],
    )
    md = format_report_comparison_markdown([out], dataset_label="inline.jsonl", split="dev")
    assert "Sym Recall" in md
    assert "0.500" in md
    table = format_report_table(out)
    assert "Symbol recall: 0.500" in table


def test_report_eval_records_token_and_time_budgets_in_result_and_ledger_hash(
    tmp_path: Path,
) -> None:
    from app.llm.base import LLMResponse, LLMUsage
    from app.report.schema import LLMReportDraft
    from evals.runner import run_report_eval
    from evals.schema import EvalCase
    from evals.test_guard import load_test_split_runs

    class _FakeLLM:
        def chat(self, messages, *, tools=None, response_schema=None, temperature=0.0):
            parsed = LLMReportDraft(verdict="low", summary="Clean", findings=[])
            return LLMResponse(
                text=parsed.model_dump_json(),
                model="fake:free",
                usage=LLMUsage(prompt_tokens=5, completion_tokens=5),
                latency=0.01,
                parsed=parsed,
            )

    case_data = make_fixture_case()
    ledger = tmp_path / "results" / "test_split_runs.jsonl"
    test_cases = [
        EvalCase(
            id="test-ctrl-1",
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            category="minor_control",
            split="test",
            expected_verdict="low",
            gold_findings=[],
        )
    ]

    out1, path1 = run_report_eval(
        test_cases,
        dataset_label="test.jsonl",
        case_loader=lambda _c: case_data,
        llm=_FakeLLM(),  # type: ignore[arg-type]
        mode="baseline-a",
        split="test",
        max_tokens=60_000,
        max_wall_seconds=300.0,
        out_path=tmp_path / "res1.json",
        test_ledger_path=ledger,
    )
    raw1 = json.loads(path1.read_text(encoding="utf-8"))
    assert out1.max_tokens == 60_000
    assert out1.max_wall_seconds == 300.0
    assert raw1["max_tokens"] == 60_000
    assert raw1["max_wall_seconds"] == 300.0

    # Changing max_tokens / max_wall_seconds changes the ledger config_hash!
    out2, path2 = run_report_eval(
        test_cases,
        dataset_label="test.jsonl",
        case_loader=lambda _c: case_data,
        llm=_FakeLLM(),  # type: ignore[arg-type]
        mode="baseline-a",
        split="test",
        max_tokens=80_000,
        max_wall_seconds=450.0,
        out_path=tmp_path / "res2.json",
        test_ledger_path=ledger,
    )
    assert out2.max_tokens == 80_000
    assert out2.max_wall_seconds == 450.0
    records = load_test_split_runs(ledger)
    assert len(records) == 2
    assert records[0].config_hash != records[1].config_hash
