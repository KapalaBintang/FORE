from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from app.db.repository import InMemoryIngestionStore
from app.ingestion.models import (
    ChangedFile,
    CompareResult,
    IngestedCase,
    RepoRef,
    SnapshotFileContent,
    SyncState,
)
from app.ingestion.snapshot import (
    SnapshotFileCaps,
    export_snapshot_with_stats,
    fetch_changed_py_file_contents,
)
from app.retrieval.indexer import load_case_from_snapshot
from app.signals.api_diff import OUT_OF_SCOPE_NOTE, diff_public_api
from app.signals.symbol_map import build_public_symbol_map


def _compare(files: list[str]) -> CompareResult:
    return CompareResult(
        package="demo",
        version_window="1.0.0..2.0.0",
        base_tag="v1.0.0",
        head_tag="v2.0.0",
        url="https://github.com/org/demo/compare/v1.0.0...v2.0.0",
        files=[ChangedFile(filename=p, status="modified") for p in files],
    )


def test_symbol_map_relative_reexport_all_forms_alias_and_chained() -> None:
    files = {
        "demo/__init__.py": (
            "from ._client import Client\n"
            "from ._impl import _internal_fn as public_fn\n"
            "from ._sub import Transport\n"
            '__all__ = ["Client"]\n'
            '__all__ += ["public_fn"]\n'
            '__all__.extend(["Transport"])\n'
        ),
        "demo/_client.py": "class Client:\n    def __init__(self, url: str) -> None: ...\n",
        "demo/_impl.py": "def _internal_fn(x: int) -> int:\n    return x\n",
        "demo/_sub/__init__.py": "from ._core import Transport\n",
        "demo/_sub/_core.py": "class Transport:\n    def send(self) -> None: ...\n",
    }

    smap = build_public_symbol_map(files)

    assert sorted(smap.symbols) == ["demo.Client", "demo.Transport", "demo.public_fn"]
    assert smap.symbols["demo.Client"].defining_path == "demo/_client.py"
    assert smap.symbols["demo.Client"].defining_symbol == "Client"

    assert smap.symbols["demo.public_fn"].defining_path == "demo/_impl.py"
    assert smap.symbols["demo.public_fn"].defining_symbol == "_internal_fn"

    assert smap.symbols["demo.Transport"].defining_path == "demo/_sub/_core.py"
    assert smap.symbols["demo.Transport"].defining_symbol == "Transport"
    assert len(smap.symbols["demo.Transport"].chain) == 3

    # Depth cap prevents resolving 3-hop chain when max_depth=1.
    shallow = build_public_symbol_map(files, max_depth=1)
    assert "demo.Transport" not in shallow.symbols
    assert any("demo.Transport" in item for item in shallow.unresolved)


def test_symbol_map_dynamic_dunder_all_recorded_in_coverage_notes() -> None:
    files = {
        "demo/__init__.py": (
            "from ._client import Client\n"
            '__all__ = ["Client"]\n'
            "__all__ += [name for name in globals() if not name.startswith('_')]\n"
        ),
        "demo/_client.py": "class Client:\n    pass\n",
    }
    smap = build_public_symbol_map(files)
    assert "demo.Client" in smap.symbols
    assert any("Dynamic __all__" in note for note in smap.coverage_notes)


def test_diff_public_api_moved_definition_between_private_modules_is_not_a_finding() -> None:
    files = [
        SnapshotFileContent(
            path="demo/__init__.py",
            from_ref="v1.0.0",
            to_ref="v2.0.0",
            from_content='from ._v1 import Client\n__all__ = ["Client"]\n',
            to_content='from ._v2 import Client\n__all__ = ["Client"]\n',
            from_url="https://github.com/org/demo/blob/v1.0.0/demo/__init__.py",
            to_url="https://github.com/org/demo/blob/v2.0.0/demo/__init__.py",
        ),
        SnapshotFileContent(
            path="demo/_v1.py",
            from_ref="v1.0.0",
            to_ref="v2.0.0",
            from_content=(
                "class Client:\n    def __init__(self, url: str, timeout: int = 5) -> None: ...\n"
            ),
            to_content=None,
            from_url="https://github.com/org/demo/blob/v1.0.0/demo/_v1.py",
            to_url=None,
        ),
        SnapshotFileContent(
            path="demo/_v2.py",
            from_ref="v1.0.0",
            to_ref="v2.0.0",
            from_content=None,
            to_content=(
                "class Client:\n    def __init__(self, url: str, timeout: int = 5) -> None: ...\n"
            ),
            from_url=None,
            to_url="https://github.com/org/demo/blob/v2.0.0/demo/_v2.py",
        ),
    ]
    comp = CompareResult(
        package="demo",
        version_window="1.0.0..2.0.0",
        base_tag="v1.0.0",
        head_tag="v2.0.0",
        url="https://github.com/org/demo/compare/v1.0.0...v2.0.0",
        files=[
            ChangedFile(filename="demo/__init__.py", status="modified"),
            ChangedFile(filename="demo/_v1.py", status="removed"),
            ChangedFile(filename="demo/_v2.py", status="added"),
        ],
    )

    batch = diff_public_api(files, version_window="1.0.0..2.0.0", compare_result=comp)
    assert batch.findings == []
    assert OUT_OF_SCOPE_NOTE in batch.coverage_notes


def test_diff_public_api_reports_private_module_param_and_variadic_breaks_under_public_name() -> (
    None
):
    files = [
        SnapshotFileContent(
            path="demo/__init__.py",
            from_ref="v1.0.0",
            to_ref="v2.0.0",
            from_content=(
                "from ._client import Client\n"
                "from ._helpers import OldHelper\n"
                "from ._impl import impl_v1 as run\n"
                '__all__ = ["Client", "OldHelper", "run"]\n'
            ),
            to_content=(
                "from ._client import Client\n"
                "from ._impl import impl_v2 as run\n"
                '__all__ = ["Client", "run"]\n'
            ),
            from_url="https://github.com/org/demo/blob/v1.0.0/demo/__init__.py",
            to_url="https://github.com/org/demo/blob/v2.0.0/demo/__init__.py",
        ),
        SnapshotFileContent(
            path="demo/_client.py",
            from_ref="v1.0.0",
            to_ref="v2.0.0",
            from_content=(
                "class Client:\n"
                "    def __init__(self, url: str, proxies=None, *args, **kwargs) -> None:\n"
                "        pass\n"
            ),
            to_content="class Client:\n    def __init__(self, url: str) -> None:\n        pass\n",
            from_url="https://github.com/org/demo/blob/v1.0.0/demo/_client.py",
            to_url="https://github.com/org/demo/blob/v2.0.0/demo/_client.py",
        ),
        SnapshotFileContent(
            path="demo/_helpers.py",
            from_ref="v1.0.0",
            to_ref="v2.0.0",
            from_content="def OldHelper() -> None:\n    pass\n",
            to_content="def OldHelper() -> None:\n    pass\n",
            from_url="https://github.com/org/demo/blob/v1.0.0/demo/_helpers.py",
            to_url="https://github.com/org/demo/blob/v2.0.0/demo/_helpers.py",
        ),
        SnapshotFileContent(
            path="demo/_impl.py",
            from_ref="v1.0.0",
            to_ref="v2.0.0",
            from_content="def impl_v1(x: int) -> int:\n    return x\n",
            to_content="def impl_v2(x: int) -> int:\n    return x\n",
            from_url="https://github.com/org/demo/blob/v1.0.0/demo/_impl.py",
            to_url="https://github.com/org/demo/blob/v2.0.0/demo/_impl.py",
        ),
    ]
    comp = _compare(["demo/__init__.py", "demo/_client.py", "demo/_impl.py"])

    batch = diff_public_api(files, version_window="1.0.0..2.0.0", compare_result=comp)

    by_desc = {f.description: f for f in batch.findings}
    # 1. Parameter removed in private module reported under public name demo.Client.__init__.
    proxies_finding = next(f for d, f in by_desc.items() if "proxies" in d)
    assert proxies_finding.affected_symbols == ["demo.Client.__init__"]
    assert "https://github.com/org/demo/blob/v1.0.0/demo/_client.py" in proxies_finding.evidence
    assert "https://github.com/org/demo/blob/v2.0.0/demo/_client.py" in proxies_finding.evidence
    assert "https://github.com/org/demo/compare/v1.0.0...v2.0.0" in proxies_finding.evidence

    # 2. *args and **kwargs removals reported under demo.Client.__init__.
    assert any(
        "(*args)" in d and f.affected_symbols == ["demo.Client.__init__"]
        for d, f in by_desc.items()
    )
    assert any(
        "(**kwargs)" in d and f.affected_symbols == ["demo.Client.__init__"]
        for d, f in by_desc.items()
    )

    # 3. Symbol removed from __all__ / exports reported under public name demo.OldHelper.
    removed_finding = next(f for d, f in by_desc.items() if "demo.OldHelper" in d)
    assert removed_finding.category == "api_removed"
    assert removed_finding.affected_symbols == ["demo.OldHelper"]

    # 4. Alias target change reported under public name demo.run.
    alias_finding = next(f for d, f in by_desc.items() if "alias" in d.lower())
    assert alias_finding.affected_symbols == ["demo.run"]
    assert "impl_v1" in alias_finding.description and "impl_v2" in alias_finding.description


class _FakeGitHubFiles:
    def __init__(self, tree: dict[tuple[str, str], str]) -> None:
        self._tree = tree
        self.requested: list[tuple[str, str]] = []

    async def get_file_at_tag(
        self,
        owner: str,
        repo: str,
        path: str,
        *,
        ref: str,
        max_bytes: int = 65_536,
    ) -> tuple[str, str] | None:
        self.requested.append((ref, path))
        content = self._tree.get((ref, path))
        if content is None:
            return None
        if len(content.encode("utf-8")) > max_bytes:
            return None
        return content, f"https://github.com/{owner}/{repo}/blob/{ref}/{path}"


@pytest.mark.asyncio
async def test_snapshot_captures_init_and_changed_defining_modules_only(tmp_path: Path) -> None:
    tree = {
        ("v1.0.0", "demo/__init__.py"): (
            "from ._client import Client\n"
            "from ._unused import Unused\n"
            "from ._sub import Transport\n"
            '__all__ = ["Client", "Unused", "Transport"]\n'
        ),
        ("v2.0.0", "demo/__init__.py"): (
            "from ._client import Client\n"
            "from ._unused import Unused\n"
            "from ._sub import Transport\n"
            '__all__ = ["Client", "Unused", "Transport"]\n'
        ),
        ("v1.0.0", "demo/_client.py"): "class Client:\n    def __init__(self, proxies=None): ...\n",
        ("v2.0.0", "demo/_client.py"): "class Client:\n    def __init__(self): ...\n",
        ("v1.0.0", "demo/_unused.py"): "class Unused:\n    pass\n",
        ("v2.0.0", "demo/_unused.py"): "class Unused:\n    pass\n",
        ("v1.0.0", "demo/_sub/__init__.py"): "from ._core import Transport\n",
        ("v2.0.0", "demo/_sub/__init__.py"): "from ._core import Transport\n",
        ("v1.0.0", "demo/_sub/_core.py"): "class Transport:\n    def close(self): ...\n",
        ("v2.0.0", "demo/_sub/_core.py"): "class Transport:\n    pass\n",
    }
    fake_gh = _FakeGitHubFiles(tree)
    comp = _compare(["demo/_client.py", "demo/_sub/_core.py"])
    now = datetime(2026, 3, 1, tzinfo=UTC)
    sync = SyncState(
        package="demo",
        from_version="1.0.0",
        to_version="2.0.0",
        version_window="1.0.0..2.0.0",
        repo_owner="org",
        repo_name="demo",
        from_tag="v1.0.0",
        to_tag="v2.0.0",
        from_tag_confidence="high",
        to_tag_confidence="high",
        status="complete",
        synced_at=now,
    )
    case = IngestedCase(sync_state=sync, compare_result=comp)

    fetched, truncated, _note = await fetch_changed_py_file_contents(
        case,
        fake_gh,  # type: ignore[arg-type]
        caps=SnapshotFileCaps(max_files=10, max_bytes_per_file=65_536, max_total_bytes=200_000),
    )

    assert truncated is False
    fetched_paths = sorted(fc.path for fc in fetched)
    assert fetched_paths == [
        "demo/__init__.py",
        "demo/_client.py",
        "demo/_sub/__init__.py",
        "demo/_sub/_core.py",
    ]
    # Untouched private defining module must NOT be fetched.
    assert all(path != "demo/_unused.py" for _, path in fake_gh.requested)

    # Round-trip through snapshot export -> load_case_from_snapshot -> diff_public_api.
    store = InMemoryIngestionStore()
    store.upsert_package(
        "demo",
        RepoRef(owner="org", name="demo", source="project_urls", url="https://github.com/org/demo"),
    )
    store.upsert_compare_result(comp)
    store.upsert_sync_state(sync)
    stats = export_snapshot_with_stats(
        store,
        "demo",
        "1.0.0",
        "2.0.0",
        tmp_path / "snap",
        snapshot_date=date(2026, 3, 12),
        file_contents=fetched,
    )
    loaded = load_case_from_snapshot(stats.path)
    assert sorted(fc.path for fc in loaded.changed_file_contents) == fetched_paths

    batch = diff_public_api(
        loaded.changed_file_contents,
        version_window="1.0.0..2.0.0",
        compare_result=loaded.compare_result,
    )
    symbols = {f.affected_symbols[0] for f in batch.findings}
    assert symbols == {"demo.Client.__init__", "demo.Transport.close"}


def test_star_import_reexport_and_unresolved_symbol_not_flagged_as_removed() -> None:
    files = [
        SnapshotFileContent(
            path="demo/__init__.py",
            from_ref="v1.0.0",
            to_ref="v2.0.0",
            from_content=(
                'from ._api import get\nfrom ._missing import Big\n__all__ = ["get", "Big"]\n'
            ),
            to_content='from ._api import *\nfrom ._missing import *\n__all__ = ["get", "Big"]\n',
        ),
        SnapshotFileContent(
            path="demo/_api.py",
            from_ref="v1.0.0",
            to_ref="v2.0.0",
            from_content="def get(url, proxies=None): ...\n",
            to_content="def get(url): ...\n",
        ),
        SnapshotFileContent(
            path="demo/_missing.py",
            from_ref="v1.0.0",
            to_ref="v2.0.0",
            from_content="class Big: pass\n",
            to_content=None,
        ),
    ]
    comp = _compare(["demo/__init__.py", "demo/_api.py"])
    batch = diff_public_api(files, version_window="1.0.0..2.0.0", compare_result=comp)

    # `demo.get` resolves through `from ._api import *` and reports the removed `proxies` param.
    assert [f.affected_symbols[0] for f in batch.findings] == ["demo.get"]
    assert "proxies" in batch.findings[0].description
    # `demo.Big` is still in __all__ at to_tag (just unresolved), so it is NOT falsely api_removed.
    assert all(f.category != "api_removed" for f in batch.findings)
    assert batch.complete is False


@pytest.mark.asyncio
async def test_large_defining_module_captured_and_diffed_under_default_256kb_cap(
    tmp_path: Path,
) -> None:
    padding = "# " + ("x" * 78) + "\n"
    # ~90 KB per side: exceeds old 64 KB cap, fits within new 256 KB default cap.
    big_from = (
        padding * 1150 + "class Client:\n    def __init__(self, url: str, proxies=None): ...\n"
    )
    big_to = padding * 1150 + "class Client:\n    def __init__(self, url: str): ...\n"
    assert len(big_from.encode("utf-8")) > 65_536
    assert len(big_from.encode("utf-8")) < 262_144

    tree = {
        ("v1.0.0", "demo/__init__.py"): 'from ._client import Client\n__all__ = ["Client"]\n',
        ("v2.0.0", "demo/__init__.py"): 'from ._client import Client\n__all__ = ["Client"]\n',
        ("v1.0.0", "demo/_client.py"): big_from,
        ("v2.0.0", "demo/_client.py"): big_to,
        ("v1.0.0", "demo/extra.py"): "def helper(a: int) -> int:\n    return a\n",
        ("v2.0.0", "demo/extra.py"): "def helper(a: int) -> int:\n    return a\n",
    }
    fake_gh = _FakeGitHubFiles(tree)
    comp = _compare(["demo/_client.py", "demo/extra.py"])
    sync = SyncState(
        package="demo",
        from_version="1.0.0",
        to_version="2.0.0",
        version_window="1.0.0..2.0.0",
        repo_owner="org",
        repo_name="demo",
        from_tag="v1.0.0",
        to_tag="v2.0.0",
        from_tag_confidence="high",
        to_tag_confidence="high",
        status="complete",
        synced_at=datetime(2026, 3, 1, tzinfo=UTC),
    )
    case = IngestedCase(sync_state=sync, compare_result=comp)

    fetched, truncated, _note = await fetch_changed_py_file_contents(
        case,
        fake_gh,  # type: ignore[arg-type]
    )
    assert truncated is False
    assert [fc.path for fc in fetched] == ["demo/__init__.py", "demo/_client.py", "demo/extra.py"]

    # Round-trip through snapshot export/load and diff with default APIDiffLimits (256 KB).
    store = InMemoryIngestionStore()
    store.upsert_package(
        "demo",
        RepoRef(owner="org", name="demo", source="project_urls", url="https://github.com/org/demo"),
    )
    store.upsert_compare_result(comp)
    store.upsert_sync_state(sync)
    stats = export_snapshot_with_stats(
        store,
        "demo",
        "1.0.0",
        "2.0.0",
        tmp_path / "large_snap",
        snapshot_date=date(2026, 3, 15),
        file_contents=fetched,
    )
    assert stats.truncated is False
    loaded = load_case_from_snapshot(stats.path)

    batch = diff_public_api(
        loaded.changed_file_contents,
        version_window="1.0.0..2.0.0",
        compare_result=loaded.compare_result,
    )
    assert [f.affected_symbols[0] for f in batch.findings] == ["demo.Client.__init__"]
    assert "proxies" in batch.findings[0].description

    # Priority order under tight max_total_bytes: __init__.py -> defining module -> other modules.
    tight_cap = len(big_from.encode("utf-8")) + len(big_to.encode("utf-8")) + 120
    tight_fetched, tight_truncated, _ = await fetch_changed_py_file_contents(
        case,
        _FakeGitHubFiles(tree),  # type: ignore[arg-type]
        caps=SnapshotFileCaps(max_files=10, max_bytes_per_file=262_144, max_total_bytes=tight_cap),
    )
    assert tight_truncated is True
    assert [fc.path for fc in tight_fetched] == ["demo/__init__.py", "demo/_client.py"]
