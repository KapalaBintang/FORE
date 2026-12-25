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


def test_method_moved_to_base_class_in_new_or_aliased_module_is_not_removed() -> None:
    files = [
        SnapshotFileContent(
            path="src/demo/__init__.py",
            from_ref="1.0",
            to_ref="2.0",
            from_content=(
                'from .app import App\nfrom .bp import Blueprint\n__all__ = ["App", "Blueprint"]\n'
            ),
            to_content=(
                'from .app import App\nfrom .bp import Blueprint\n__all__ = ["App", "Blueprint"]\n'
            ),
            from_url="https://github.com/org/demo/blob/1.0/src/demo/__init__.py",
            to_url="https://github.com/org/demo/blob/2.0/src/demo/__init__.py",
        ),
        SnapshotFileContent(
            path="src/demo/app.py",
            from_ref="1.0",
            to_ref="2.0",
            from_content=(
                "class App:\n"
                "    def route(self, rule: str) -> None:\n        pass\n"
                "    def run(self, host: str = 'localhost') -> None:\n        pass\n"
                "    def removed_only(self) -> None:\n        pass\n"
            ),
            to_content=(
                "from .sansio.app import SansioApp\n\n"
                "class App(SansioApp):\n"
                "    def run(self, host: str = 'localhost') -> None:\n        pass\n"
            ),
            from_url="https://github.com/org/demo/blob/1.0/src/demo/app.py",
            to_url="https://github.com/org/demo/blob/2.0/src/demo/app.py",
        ),
        SnapshotFileContent(
            path="src/demo/bp.py",
            from_ref="1.0",
            to_ref="2.0",
            from_content=(
                "class Blueprint:\n"
                "    def register(self, name: str) -> None:\n        pass\n"
                "    def route(self, rule: str) -> None:\n        pass\n"
            ),
            to_content=(
                "from .sansio.bp import Blueprint as BaseBlueprint\n\n"
                "class Blueprint(BaseBlueprint):\n"
                "    pass\n"
            ),
            from_url="https://github.com/org/demo/blob/1.0/src/demo/bp.py",
            to_url="https://github.com/org/demo/blob/2.0/src/demo/bp.py",
        ),
        SnapshotFileContent(
            path="src/demo/sansio/app.py",
            from_ref="1.0",
            to_ref="2.0",
            from_content=None,
            to_content="from .scaffold import Scaffold\n\nclass SansioApp(Scaffold):\n    pass\n",
            from_url=None,
            to_url="https://github.com/org/demo/blob/2.0/src/demo/sansio/app.py",
        ),
        SnapshotFileContent(
            path="src/demo/sansio/bp.py",
            from_ref="1.0",
            to_ref="2.0",
            from_content=None,
            to_content=(
                "from .scaffold import Scaffold\n\n"
                "class Blueprint(Scaffold):\n"
                "    def register(self, name: str) -> None:\n        pass\n"
            ),
            from_url=None,
            to_url="https://github.com/org/demo/blob/2.0/src/demo/sansio/bp.py",
        ),
        SnapshotFileContent(
            path="src/demo/sansio/scaffold.py",
            from_ref="1.0",
            to_ref="2.0",
            from_content=None,
            to_content="class Scaffold:\n    def route(self, rule: str) -> None:\n        pass\n",
            from_url=None,
            to_url="https://github.com/org/demo/blob/2.0/src/demo/sansio/scaffold.py",
        ),
    ]
    comp = _compare(
        [
            "src/demo/app.py",
            "src/demo/bp.py",
            "src/demo/sansio/app.py",
            "src/demo/sansio/bp.py",
            "src/demo/sansio/scaffold.py",
        ]
    )
    batch = diff_public_api(files, version_window="1.0..2.0", compare_result=comp)

    # route moved to Scaffold and register moved to sansio.bp.Blueprint -> NOT removed.
    # Only removed_only is truly removed, and reported ONCE with both aliases.
    assert len(batch.findings) == 1
    f = batch.findings[0]
    assert f.category == "api_removed"
    assert f.change_kind == "method_removed"
    assert f.affected_symbols == ["demo.App.removed_only", "demo.app.App.removed_only"]
    assert "demo.App.removed_only" in f.description
    assert batch.complete is True


def test_unresolved_base_class_does_not_claim_method_removal_and_records_unverified() -> None:
    files = [
        SnapshotFileContent(
            path="demo/client.py",
            from_ref="1.0",
            to_ref="2.0",
            from_content="class Client:\n    def send(self) -> None:\n        pass\n",
            to_content=(
                "from external_lib import BaseClient\n\nclass Client(BaseClient):\n    pass\n"
            ),
            from_url="https://github.com/org/demo/blob/1.0/demo/client.py",
            to_url="https://github.com/org/demo/blob/2.0/demo/client.py",
        )
    ]
    batch = diff_public_api(
        files,
        version_window="1.0..2.0",
        compare_result=_compare(["demo/client.py"]),
    )

    assert batch.findings == []
    assert batch.complete is False
    assert any(
        "unverified" in note.lower() and "BaseClient" in note for note in batch.coverage_notes
    )


def test_symbol_and_reexports_reported_once_with_all_aliases() -> None:
    files = [
        SnapshotFileContent(
            path="demo/__init__.py",
            from_ref="1.0",
            to_ref="2.0",
            from_content='from .client import Client, helper\n__all__ = ["Client", "helper"]\n',
            to_content='from .client import Client\n__all__ = ["Client"]\n',
            from_url="https://github.com/org/demo/blob/1.0/demo/__init__.py",
            to_url="https://github.com/org/demo/blob/2.0/demo/__init__.py",
        ),
        SnapshotFileContent(
            path="demo/client.py",
            from_ref="1.0",
            to_ref="2.0",
            from_content=(
                "class Client:\n"
                "    def old_method(self) -> None:\n        pass\n"
                "    def fetch(self, timeout: int = 5) -> None:\n        pass\n\n"
                "def helper() -> None:\n    pass\n"
            ),
            to_content=(
                "class Client:\n    def fetch(self, timeout: int = 10) -> None:\n        pass\n"
            ),
            from_url="https://github.com/org/demo/blob/1.0/demo/client.py",
            to_url="https://github.com/org/demo/blob/2.0/demo/client.py",
        ),
    ]
    batch = diff_public_api(
        files,
        version_window="1.0..2.0",
        compare_result=_compare(["demo/__init__.py", "demo/client.py"]),
    )

    # Expect exactly 3 findings (each reported ONCE with both aliases, not 6 duplicates):
    # 1) helper removed, 2) Client.old_method removed, 3) Client.fetch default changed.
    assert len(batch.findings) == 3

    helper_f = next(f for f in batch.findings if f.change_kind == "func_removed")
    assert helper_f.affected_symbols == ["demo.helper", "demo.client.helper"]

    meth_f = next(f for f in batch.findings if f.change_kind == "method_removed")
    assert meth_f.affected_symbols == ["demo.Client.old_method", "demo.client.Client.old_method"]

    default_f = next(f for f in batch.findings if f.change_kind == "param_default")
    assert default_f.affected_symbols == ["demo.Client.fetch", "demo.client.Client.fetch"]


def test_dropped_reimport_still_public_at_defining_module_is_import_path_change() -> None:
    files = [
        SnapshotFileContent(
            path="demo/app.py",
            from_ref="1.0",
            to_ref="2.0",
            from_content="from .provider import DefaultProvider\n\nclass App:\n    pass\n",
            to_content="class App:\n    pass\n",
            from_url="https://github.com/org/demo/blob/1.0/demo/app.py",
            to_url="https://github.com/org/demo/blob/2.0/demo/app.py",
        ),
        SnapshotFileContent(
            path="demo/provider.py",
            from_ref="1.0",
            to_ref="2.0",
            from_content="class DefaultProvider:\n    pass\n",
            to_content="class DefaultProvider:\n    pass\n",
            from_url="https://github.com/org/demo/blob/1.0/demo/provider.py",
            to_url="https://github.com/org/demo/blob/2.0/demo/provider.py",
        ),
    ]
    batch = diff_public_api(
        files,
        version_window="1.0..2.0",
        compare_result=_compare(["demo/app.py"]),
    )

    assert len(batch.findings) == 1
    f = batch.findings[0]
    assert f.change_kind == "import_path_changed"
    assert f.category != "api_removed"
    assert "import path" in f.description.lower()
    assert "removed public class" not in f.description.lower()
    assert "demo.app.DefaultProvider" in f.description
    assert "demo.provider.DefaultProvider" in f.description
    assert f.affected_symbols == ["demo.app.DefaultProvider"]
    # Evidence includes where it used to be re-exported (from/to) and where it remains public.
    assert "https://github.com/org/demo/blob/1.0/demo/app.py" in f.evidence
    assert "https://github.com/org/demo/blob/2.0/demo/app.py" in f.evidence
    assert "https://github.com/org/demo/blob/2.0/demo/provider.py" in f.evidence
