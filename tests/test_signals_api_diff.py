from app.ingestion.models import ChangedFile, CompareResult, SnapshotFileContent
from app.signals.api_diff import APIDiffLimits, diff_public_api


def _compare(files: list[str]) -> CompareResult:
    return CompareResult(
        package="demo",
        version_window="1.0..2.0",
        base_tag="1.0",
        head_tag="2.0",
        url="https://github.com/org/demo/compare/1.0...2.0",
        files=[ChangedFile(filename=f, status="modified") for f in files],
    )


def test_api_diff_detects_all_required_breaking_changes_and_ignores_safe_additions() -> None:
    before = """
def removed_fn(a):
    return a

def param_removed(a, old_arg=1):
    return a

def param_renamed(url, proxies=None):
    return url

def param_reordered(first, second):
    return first, second

def new_required(a):
    return a

def default_changed(a, timeout=5):
    return a

def kind_changed(a, b=1):
    return a, b

def sync_to_async(a):
    return a

def safe_optional_added(a):
    return a

class Client:
    def removed_method(self):
        pass

    def __init__(self, timeout=5):
        pass

class RemovedClass:
    pass
"""
    after = """
def param_removed(a):
    return a

def param_renamed(url, proxy=None):
    return url

def param_reordered(second, first):
    return first, second

def new_required(a, must_pass):
    return a, must_pass

def default_changed(a, timeout=10):
    return a

def kind_changed(a, *, b=1):
    return a, b

async def sync_to_async(a):
    return a

def safe_optional_added(a, extra=None):
    return a

def brand_new_symbol(x):
    return x

class Client:
    def __init__(self, timeout=5):
        pass
"""

    fc = SnapshotFileContent(
        path="demo/client.py",
        from_ref="1.0",
        to_ref="2.0",
        from_content=before,
        to_content=after,
        to_url="https://github.com/org/demo/blob/2.0/demo/client.py",
    )
    batch = diff_public_api(
        [fc],
        version_window="1.0..2.0",
        compare_result=_compare(["demo/client.py"]),
    )

    assert batch.complete is True
    assert batch.truncated is False
    by_sym_desc = [
        (f.affected_symbols[0], f.category, f.severity, f.confidence, f.description)
        for f in batch.findings
    ]

    # Safe additions must NOT be flagged.
    assert all("safe_optional_added" not in sym for sym, *_ in by_sym_desc)
    assert all("brand_new_symbol" not in sym for sym, *_ in by_sym_desc)

    assert any(
        sym == "demo.client.removed_fn" and cat == "api_removed" and sev == "high"
        for sym, cat, sev, _, _ in by_sym_desc
    )
    assert any(
        sym == "demo.client.RemovedClass" and cat == "api_removed" and sev == "high"
        for sym, cat, sev, _, _ in by_sym_desc
    )
    assert any(
        sym == "demo.client.Client.removed_method" and cat == "api_removed" and sev == "high"
        for sym, cat, sev, _, _ in by_sym_desc
    )
    assert any(
        sym == "demo.client.param_removed"
        and "Removed parameter `old_arg`" in desc
        and sev == "high"
        for sym, _, sev, _, desc in by_sym_desc
    )
    assert any(
        sym == "demo.client.param_renamed"
        and "renamed to `proxy`" in desc
        and sev == "high"
        and conf == "medium"
        for sym, _, sev, conf, desc in by_sym_desc
    )
    assert any(
        sym == "demo.client.param_reordered" and "Reordered positional" in desc and sev == "high"
        for sym, _, sev, _, desc in by_sym_desc
    )
    assert any(
        sym == "demo.client.new_required"
        and "new required parameter `must_pass`" in desc
        and sev == "high"
        for sym, _, sev, _, desc in by_sym_desc
    )
    assert any(
        sym == "demo.client.default_changed"
        and "changed from `5` to `10`" in desc
        and sev == "medium"
        for sym, _, sev, _, desc in by_sym_desc
    )
    assert any(
        sym == "demo.client.kind_changed" and "changed kind" in desc and sev == "high"
        for sym, _, sev, _, desc in by_sym_desc
    )
    assert any(
        sym == "demo.client.sync_to_async"
        and "changed from `def` to `async def`" in desc
        and sev == "high"
        for sym, _, sev, _, desc in by_sym_desc
    )

    # Determinism check
    batch2 = diff_public_api(
        [fc],
        version_window="1.0..2.0",
        compare_result=_compare(["demo/client.py"]),
    )
    assert batch.model_dump() == batch2.model_dump()


def test_api_diff_respects_dunder_all_private_paths_syntax_errors_and_truncation() -> None:
    # __all__ limits public exports to only 'exported' (not 'unlisted').
    with_all = SnapshotFileContent(
        path="demo/__init__.py",
        from_ref="1.0",
        to_ref="2.0",
        from_content='__all__ = ["exported"]\ndef exported(): pass\ndef unlisted(): pass\n',
        to_content='__all__ = ["exported"]\n',
    )
    # Private underscore module is ignored completely.
    private_mod = SnapshotFileContent(
        path="demo/_internal.py",
        from_ref="1.0",
        to_ref="2.0",
        from_content="def secret_helper(): pass\n",
        to_content="",
    )
    # Syntax error file is tolerated and recorded in coverage_notes.
    broken_syntax = SnapshotFileContent(
        path="demo/broken.py",
        from_ref="1.0",
        to_ref="2.0",
        from_content="def ok(): pass\n",
        to_content="def broken(:\n",
    )

    comp = _compare(["demo/__init__.py", "demo/_internal.py", "demo/broken.py", "demo/missing.py"])
    batch = diff_public_api(
        [with_all, private_mod, broken_syntax],
        version_window="1.0..2.0",
        compare_result=comp,
    )

    assert [f.affected_symbols[0] for f in batch.findings] == ["demo.exported"]
    assert batch.complete is False
    assert any("SyntaxError" in note for note in batch.coverage_notes)
    assert any("missing file contents" in note for note in batch.coverage_notes)

    # Truncation limit marks truncated=True and complete=False.
    trunc_batch = diff_public_api(
        [with_all, broken_syntax],
        version_window="1.0..2.0",
        limits=APIDiffLimits(max_files=1),
    )
    assert trunc_batch.truncated is True
    assert trunc_batch.complete is False
    assert any("max_files=1" in note for note in trunc_batch.coverage_notes)


def test_group_removed_parameter_across_functions_and_report_source_counts() -> None:
    import json

    from app.report.schema import Coverage, Finding, UpgradeReport

    init_fc = SnapshotFileContent(
        path="demo/__init__.py",
        from_ref="1.0",
        to_ref="2.0",
        from_content=(
            "from ._api import get, post\n"
            "from ._client import Client\n"
            '__all__ = ["get", "post", "Client"]\n'
        ),
        to_content=(
            "from ._api import get, post\n"
            "from ._client import Client\n"
            '__all__ = ["get", "post", "Client"]\n'
        ),
        from_url="https://github.com/org/demo/blob/1.0/demo/__init__.py",
        to_url="https://github.com/org/demo/blob/2.0/demo/__init__.py",
    )
    api_fc = SnapshotFileContent(
        path="demo/_api.py",
        from_ref="1.0",
        to_ref="2.0",
        from_content=(
            "def get(url, *, proxies=None, cert=None):\n    pass\n\n"
            "def post(url, *, proxies=None, cert=None):\n    pass\n"
        ),
        to_content="def get(url):\n    pass\n\ndef post(url):\n    pass\n",
        from_url="https://github.com/org/demo/blob/1.0/demo/_api.py",
        to_url="https://github.com/org/demo/blob/2.0/demo/_api.py",
    )
    client_fc = SnapshotFileContent(
        path="demo/_client.py",
        from_ref="1.0",
        to_ref="2.0",
        from_content=(
            "class Client:\n    def __init__(self, *, proxies=None, app=None):\n        pass\n"
        ),
        to_content="class Client:\n    def __init__(self):\n        pass\n",
        from_url="https://github.com/org/demo/blob/1.0/demo/_client.py",
        to_url="https://github.com/org/demo/blob/2.0/demo/_client.py",
    )

    batch = diff_public_api(
        [init_fc, api_fc, client_fc],
        version_window="1.0..2.0",
        compare_result=_compare(["demo/__init__.py", "demo/_api.py", "demo/_client.py"]),
    )

    # Expect 3 findings total: grouped `proxies` (3 symbols), grouped `cert` (2 symbols),
    # and single `app` (1 symbol).
    assert len(batch.findings) == 3

    proxies_f = next(f for f in batch.findings if "`proxies`" in f.description)
    assert proxies_f.affected_symbols == ["demo.Client.__init__", "demo.get", "demo.post"]
    # Exactly one evidence URL per symbol.
    assert len(proxies_f.evidence) == len(proxies_f.affected_symbols) == 3
    assert any("_client.py" in u for u in proxies_f.evidence)
    assert sum("_api.py" in u for u in proxies_f.evidence) == 2

    cert_f = next(f for f in batch.findings if "`cert`" in f.description)
    assert cert_f.affected_symbols == ["demo.get", "demo.post"]
    assert len(cert_f.evidence) == 2

    app_f = next(f for f in batch.findings if "`app`" in f.description)
    assert app_f.affected_symbols == ["demo.Client.__init__"]

    # Per-source counts (deterministic vs LLM) in report JSON.
    llm_finding = Finding(
        id="F-LLM-001",
        category="behavior_changed",
        severity="medium",
        description="Compact JSON encoding by default.",
        affected_symbols=["demo.Request"],
        evidence=["https://github.com/org/demo/blob/2.0/CHANGELOG.md"],
        deterministic=False,
    )
    report = UpgradeReport(
        package="demo",
        from_version="1.0",
        to_version="2.0",
        mode="agent",
        verdict="high",
        summary="Summary",
        findings=[*batch.findings, llm_finding],
        coverage=Coverage(sources_found=["mapped_tags", "compare"]),
    )
    payload = json.loads(report.model_dump_json())
    assert payload["finding_counts"] == {"deterministic": 3, "llm": 1, "total": 4}
