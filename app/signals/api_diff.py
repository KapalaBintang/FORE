import ast
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

from app.agent.dedup import normalize_symbol
from app.agent.evidence_store import StoredEvidence
from app.ingestion.models import CompareResult, SnapshotFileContent
from app.ingestion.snapshot import is_package_python_path, is_public_python_module_path
from app.mcp_server.models import make_evidence_id, make_snippet
from app.report.schema import (
    Confidence,
    Finding,
    FindingCategory,
    GroundingStatus,
    Severity,
    StepGrounding,
)
from app.retrieval.urls import normalize_url
from app.signals.models import SignalBatch
from app.signals.symbol_map import (
    ExportedSymbol,
    build_public_symbol_map,
    module_qualname,
    normalize_module_path,
    resolve_relative_import_candidates,
)

OUT_OF_SCOPE_NOTE = (
    "Out of scope for AST public API diff: class attributes, module-level constants, "
    "type annotations, and runtime behavior changes."
)

_BUILTIN_NON_PACKAGE_BASES: frozenset[str] = frozenset(
    {
        "object",
        "BaseException",
        "Exception",
        "ArithmeticError",
        "AssertionError",
        "AttributeError",
        "BufferError",
        "EOFError",
        "ImportError",
        "LookupError",
        "IndexError",
        "KeyError",
        "MemoryError",
        "NameError",
        "OSError",
        "ReferenceError",
        "RuntimeError",
        "NotImplementedError",
        "StopIteration",
        "StopAsyncIteration",
        "SyntaxError",
        "SystemError",
        "TypeError",
        "ValueError",
        "UnicodeError",
        "UnicodeDecodeError",
        "UnicodeEncodeError",
        "Warning",
        "UserWarning",
        "DeprecationWarning",
        "PendingDeprecationWarning",
        "RuntimeWarning",
        "FutureWarning",
        "dict",
        "list",
        "set",
        "frozenset",
        "tuple",
        "str",
        "bytes",
        "bytearray",
        "int",
        "float",
        "bool",
        "type",
    }
)

_MARKER_IMPORT_BASES: frozenset[tuple[str, str]] = frozenset(
    {
        ("typing", "Generic"),
        ("typing_extensions", "Generic"),
        ("typing", "Protocol"),
        ("typing_extensions", "Protocol"),
        ("typing", "NamedTuple"),
        ("typing_extensions", "NamedTuple"),
        ("typing", "TypedDict"),
        ("typing_extensions", "TypedDict"),
        ("abc", "ABC"),
        *(("builtins", name) for name in _BUILTIN_NON_PACKAGE_BASES),
    }
)

ParamKind = Literal["posonly", "positional_or_keyword", "vararg", "kwonly", "varkw"]


class APIDiffLimits(BaseModel):
    max_files: int = Field(default=25, ge=1)
    max_bytes_per_file: int = Field(default=262_144, ge=1024)
    max_total_bytes: int = Field(default=512_000, ge=1024)
    max_symbols: int = Field(default=500, ge=1)


@dataclass(slots=True)
class ParamSpec:
    name: str
    kind: ParamKind
    position: int | None  # 0-based index among positional params (posonly + pos_or_kw)
    has_default: bool
    default_repr: str | None = None


@dataclass(slots=True)
class FuncSpec:
    name: str
    is_async: bool
    params: list[ParamSpec] = field(default_factory=list)
    lineno: int | None = None


@dataclass(slots=True)
class ClassSpec:
    name: str
    methods: dict[str, FuncSpec] = field(default_factory=dict)
    bases: list[str] = field(default_factory=list)
    has_dynamic_base: bool = False


@dataclass(slots=True)
class ModuleAPI:
    functions: dict[str, FuncSpec] = field(default_factory=dict)
    classes: dict[str, ClassSpec] = field(default_factory=dict)
    relative_imports: dict[str, tuple[str | None, str, int]] = field(default_factory=dict)
    absolute_imports: dict[str, tuple[str, str]] = field(default_factory=dict)
    module_imports: dict[str, str] = field(default_factory=dict)
    local_aliases: dict[str, str] = field(default_factory=dict)
    star_imports: list[tuple[str | None, int]] = field(default_factory=list)


def _extract_dunder_all(tree: ast.Module) -> set[str] | None:
    for node in tree.body:
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__all__":
                    value = node.value
                    break
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__all__"
        ):
            value = node.value

        if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
            names: set[str] = set()
            all_strings = True
            for elt in value.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    names.add(elt.value)
                else:
                    all_strings = False
                    break
            if all_strings:
                return names
    return None


def _extract_func_spec(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    drop_self: bool = False,
) -> FuncSpec:
    args = node.args
    pos_args = list(args.posonlyargs) + list(args.args)
    pos_defaults_offset = len(pos_args) - len(args.defaults)

    params: list[ParamSpec] = []
    pos_index = 0
    for idx, arg in enumerate(pos_args):
        if drop_self and idx == 0 and arg.arg in ("self", "cls"):
            continue
        kind: ParamKind = "posonly" if idx < len(args.posonlyargs) else "positional_or_keyword"
        default_node = (
            args.defaults[idx - pos_defaults_offset] if idx >= pos_defaults_offset else None
        )
        params.append(
            ParamSpec(
                name=arg.arg,
                kind=kind,
                position=pos_index,
                has_default=default_node is not None,
                default_repr=ast.unparse(default_node) if default_node is not None else None,
            )
        )
        pos_index += 1

    if args.vararg is not None:
        params.append(
            ParamSpec(
                name=args.vararg.arg,
                kind="vararg",
                position=None,
                has_default=True,
                default_repr=None,
            )
        )

    for kw_arg, kw_default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        params.append(
            ParamSpec(
                name=kw_arg.arg,
                kind="kwonly",
                position=None,
                has_default=kw_default is not None,
                default_repr=ast.unparse(kw_default) if kw_default is not None else None,
            )
        )

    if args.kwarg is not None:
        params.append(
            ParamSpec(
                name=args.kwarg.arg,
                kind="varkw",
                position=None,
                has_default=True,
                default_repr=None,
            )
        )

    return FuncSpec(
        name=node.name,
        is_async=isinstance(node, ast.AsyncFunctionDef),
        params=params,
        lineno=getattr(node, "lineno", None),
    )


def _extract_dotted_name(node: ast.expr) -> str | None:
    """Return dotted name for Name / Attribute / Subscript[Name|Attribute], else None."""
    target: ast.expr = node
    while isinstance(target, ast.Subscript):
        target = target.value
    parts: list[str] = []
    while isinstance(target, ast.Attribute):
        parts.append(target.attr)
        target = target.value
    if isinstance(target, ast.Name):
        parts.append(target.id)
        return ".".join(reversed(parts))
    return None


def extract_all_module_defs(source: str) -> ModuleAPI:
    """Parse Python source with ast and extract top-level defs, imports, and class bases."""
    tree = ast.parse(source)
    api = ModuleAPI()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            api.functions[node.name] = _extract_func_spec(node, drop_self=False)
        elif isinstance(node, ast.ClassDef):
            methods: dict[str, FuncSpec] = {}
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                    item.name == "__init__" or not item.name.startswith("_")
                ):
                    methods[item.name] = _extract_func_spec(item, drop_self=True)
            bases: list[str] = []
            has_dynamic_base = False
            for base in node.bases:
                dotted = _extract_dotted_name(base)
                if dotted is not None:
                    bases.append(dotted)
                else:
                    has_dynamic_base = True
            api.classes[node.name] = ClassSpec(
                name=node.name,
                methods=methods,
                bases=bases,
                has_dynamic_base=has_dynamic_base,
            )
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    api.star_imports.append((node.module, node.level))
                    continue
                bound = alias.asname or alias.name
                if node.level >= 1:
                    api.relative_imports[bound] = (node.module, alias.name, node.level)
                elif node.module:
                    api.absolute_imports[bound] = (node.module, alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    api.module_imports[alias.asname] = alias.name
                else:
                    top = alias.name.split(".", 1)[0]
                    api.module_imports[top] = top
        elif isinstance(node, ast.Assign):
            if isinstance(node.value, ast.Name):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id != "__all__":
                        api.local_aliases[target.id] = node.value.id
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id != "__all__"
            and isinstance(node.value, ast.Name)
        ):
            api.local_aliases[node.target.id] = node.value.id
    return api


def extract_module_api(source: str) -> ModuleAPI:
    """Parse Python source with ast and extract its public functions, classes, and methods."""
    tree = ast.parse(source)
    dunder_all = _extract_dunder_all(tree)

    def _is_public_top(name: str) -> bool:
        if dunder_all is not None:
            return name in dunder_all
        return not name.startswith("_")

    api = ModuleAPI()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if _is_public_top(node.name):
                api.functions[node.name] = _extract_func_spec(node, drop_self=False)
        elif isinstance(node, ast.ClassDef):
            if not _is_public_top(node.name):
                continue
            methods: dict[str, FuncSpec] = {}
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                    item.name == "__init__" or not item.name.startswith("_")
                ):
                    methods[item.name] = _extract_func_spec(item, drop_self=True)
            api.classes[node.name] = ClassSpec(name=node.name, methods=methods)
    return api


def _module_qualname(path: str) -> str:
    clean = path.strip().strip("/").replace("\\", "/")
    if clean.endswith("/__init__.py"):
        clean = clean[: -len("/__init__.py")]
    elif clean.endswith(".py"):
        clean = clean[: -len(".py")]
    return clean.replace("/", ".")


def _diff_func_signatures(
    qual_symbol: str,
    old_fn: FuncSpec,
    new_fn: FuncSpec,
) -> list[tuple[FindingCategory, Severity, Confidence, str, str]]:
    """Return deterministic signature break tuples: (category, severity, confidence, key, desc)."""
    changes: list[tuple[FindingCategory, Severity, Confidence, str, str]] = []

    # 1. Sync <-> Async change.
    if old_fn.is_async != new_fn.is_async:
        before = "async def" if old_fn.is_async else "def"
        after = "async def" if new_fn.is_async else "def"
        changes.append(
            (
                "signature_changed",
                "high",
                "high",
                f"async_change:{qual_symbol}",
                f"Public symbol `{qual_symbol}` changed from `{before}` to `{after}`.",
            )
        )

    old_by_name = {p.name: p for p in old_fn.params if p.kind not in ("vararg", "varkw")}
    new_by_name = {p.name: p for p in new_fn.params if p.kind not in ("vararg", "varkw")}
    old_pos = [p for p in old_fn.params if p.position is not None]
    new_pos = [p for p in new_fn.params if p.position is not None]

    # 2. Detect renamed parameters (same positional slot, old name gone, new name not in old).
    renamed_old: set[str] = set()
    renamed_new: set[str] = set()
    for o_p in old_pos:
        if o_p.name in new_by_name:
            continue
        if o_p.position is not None and o_p.position < len(new_pos):
            candidate = new_pos[o_p.position]
            if candidate.name not in old_by_name:
                renamed_old.add(o_p.name)
                renamed_new.add(candidate.name)
                changes.append(
                    (
                        "signature_changed",
                        "high",
                        "medium",
                        f"param_renamed:{qual_symbol}:{o_p.name}->{candidate.name}",
                        (
                            f"Parameter `{o_p.name}` of `{qual_symbol}` appears renamed to "
                            f"`{candidate.name}` at position {o_p.position}."
                        ),
                    )
                )

    # 3. Removed parameters (excluding renamed ones).
    for o_name in sorted(old_by_name):
        if o_name not in new_by_name and o_name not in renamed_old:
            changes.append(
                (
                    "signature_changed",
                    "high",
                    "high",
                    f"param_removed:{qual_symbol}:{o_name}",
                    f"Removed parameter `{o_name}` from `{qual_symbol}`.",
                )
            )

    # 4. New required parameters (ignore added optional parameters).
    for n_name in sorted(new_by_name):
        if n_name not in old_by_name and n_name not in renamed_new:
            n_param = new_by_name[n_name]
            if not n_param.has_default:
                changes.append(
                    (
                        "signature_changed",
                        "high",
                        "high",
                        f"param_new_required:{qual_symbol}:{n_name}",
                        f"Added new required parameter `{n_name}` to `{qual_symbol}`.",
                    )
                )

    # 5. Parameter order changes among shared positional parameters.
    shared_old_order = [
        p.name
        for p in old_pos
        if p.name in new_by_name and new_by_name[p.name].position is not None
    ]
    shared_new_order = [
        p.name
        for p in new_pos
        if p.name in old_by_name and old_by_name[p.name].position is not None
    ]
    if shared_old_order != shared_new_order and set(shared_old_order) == set(shared_new_order):
        changes.append(
            (
                "signature_changed",
                "high",
                "high",
                f"param_reordered:{qual_symbol}",
                (
                    f"Reordered positional parameters of `{qual_symbol}`: "
                    f"{shared_old_order} -> {shared_new_order}."
                ),
            )
        )

    # 6. Positional-only / keyword-only kind changes and default value changes on shared params.
    for name in sorted(set(old_by_name) & set(new_by_name)):
        o_p = old_by_name[name]
        n_p = new_by_name[name]
        if o_p.kind != n_p.kind:
            changes.append(
                (
                    "signature_changed",
                    "high",
                    "high",
                    f"param_kind:{qual_symbol}:{name}:{o_p.kind}->{n_p.kind}",
                    (
                        f"Parameter `{name}` of `{qual_symbol}` changed kind from "
                        f"`{o_p.kind}` to `{n_p.kind}`."
                    ),
                )
            )
        if o_p.has_default and not n_p.has_default:
            changes.append(
                (
                    "signature_changed",
                    "high",
                    "high",
                    f"param_made_required:{qual_symbol}:{name}",
                    (
                        f"Parameter `{name}` of `{qual_symbol}` lost its default value "
                        f"(`{o_p.default_repr}`) and is now required."
                    ),
                )
            )
        elif o_p.has_default and n_p.has_default and o_p.default_repr != n_p.default_repr:
            changes.append(
                (
                    "signature_changed",
                    "medium",
                    "high",
                    f"param_default:{qual_symbol}:{name}",
                    (
                        f"Default value of parameter `{name}` in `{qual_symbol}` changed "
                        f"from `{o_p.default_repr}` to `{n_p.default_repr}`."
                    ),
                )
            )

    # 7. Variadic *args / **kwargs removals.
    old_has_vararg = any(p.kind == "vararg" for p in old_fn.params)
    new_has_vararg = any(p.kind == "vararg" for p in new_fn.params)
    if old_has_vararg and not new_has_vararg:
        changes.append(
            (
                "signature_changed",
                "high",
                "high",
                f"vararg_removed:{qual_symbol}",
                f"Removed variadic positional parameter (*args) from `{qual_symbol}`.",
            )
        )

    old_has_varkw = any(p.kind == "varkw" for p in old_fn.params)
    new_has_varkw = any(p.kind == "varkw" for p in new_fn.params)
    if old_has_varkw and not new_has_varkw:
        changes.append(
            (
                "signature_changed",
                "high",
                "high",
                f"varkw_removed:{qual_symbol}",
                f"Removed variadic keyword parameter (**kwargs) from `{qual_symbol}`.",
            )
        )

    return changes


def _dedupe_urls(urls: Sequence[str | None]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        if not raw:
            continue
        norm = normalize_url(raw)
        if norm and norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def diff_public_api(
    file_contents: Sequence[SnapshotFileContent],
    *,
    version_window: str,
    compare_result: CompareResult | None = None,
    limits: APIDiffLimits | None = None,
) -> SignalBatch:
    """Deterministically diff public Python APIs by public name using AST + re-export maps."""
    resolved_limits = limits or APIDiffLimits()
    compare_url = normalize_url(compare_result.url) if compare_result is not None else ""

    changed_pkg_paths: set[str] | None = None
    changed_public_paths: set[str] | None = None
    removed_file_paths: set[str] = set()
    if compare_result is not None:
        changed_pkg_paths = {
            normalize_module_path(f.filename)
            for f in compare_result.files
            if is_package_python_path(f.filename)
        }
        changed_public_paths = {p for p in changed_pkg_paths if is_public_python_module_path(p)}
        removed_file_paths = {
            normalize_module_path(f.filename) for f in compare_result.files if f.status == "removed"
        }

    raw_by_path: dict[str, SnapshotFileContent] = {}
    for fc in file_contents:
        norm_p = normalize_module_path(fc.path)
        if not is_package_python_path(norm_p):
            continue
        raw_by_path[norm_p] = fc

    coverage_notes: list[str] = []
    truncated = False
    complete = True

    if not raw_by_path and compare_result is None:
        return SignalBatch(
            coverage_notes=[
                "API diff skipped: no compare result or changed .py file contents.",
                OUT_OF_SCOPE_NOTE,
            ],
            complete=False,
        )

    # Bound files under APIDiffLimits, prioritizing __init__.py so symbol maps stay intact.
    bounded_by_path: dict[str, SnapshotFileContent] = {}
    files_processed = 0
    bytes_processed = 0
    ordered_raw_paths = sorted(
        raw_by_path,
        key=lambda p: (not p.endswith("__init__.py"), p),
    )

    for path in ordered_raw_paths:
        fc = raw_by_path[path]
        if files_processed >= resolved_limits.max_files:
            truncated = True
            complete = False
            coverage_notes.append(f"API diff truncated at max_files={resolved_limits.max_files}.")
            break

        from_bytes = len((fc.from_content or "").encode("utf-8"))
        to_bytes = len((fc.to_content or "").encode("utf-8"))
        if (
            from_bytes > resolved_limits.max_bytes_per_file
            or to_bytes > resolved_limits.max_bytes_per_file
        ):
            truncated = True
            complete = False
            coverage_notes.append(
                f"API diff skipped '{path}': exceeds max_bytes_per_file "
                f"({resolved_limits.max_bytes_per_file} bytes)."
            )
            continue

        if bytes_processed + from_bytes + to_bytes > resolved_limits.max_total_bytes:
            truncated = True
            complete = False
            coverage_notes.append(
                f"API diff truncated at max_total_bytes={resolved_limits.max_total_bytes}."
            )
            break

        files_processed += 1
        bytes_processed += from_bytes + to_bytes
        if fc.truncated:
            truncated = True
            complete = False
        bounded_by_path[path] = fc

    from_files: dict[str, str] = {}
    to_files: dict[str, str] = {}
    from_urls: dict[str, str] = {}
    to_urls: dict[str, str] = {}
    skipped_missing_to_paths: set[str] = set()

    for path, fc in bounded_by_path.items():
        if fc.from_content is not None:
            from_files[path] = fc.from_content
        if fc.to_content is not None:
            to_files[path] = fc.to_content
        elif (
            fc.from_content is not None
            and compare_result is not None
            and path not in removed_file_paths
            and changed_pkg_paths is not None
            and path in changed_pkg_paths
        ):
            # Modified file whose to_content was unavailable (e.g. exceeded size cap).
            skipped_missing_to_paths.add(path)
            complete = False
            coverage_notes.append(f"API diff missing to_tag content for modified file '{path}'.")
        if fc.from_url:
            from_urls[path] = fc.from_url
        if fc.to_url:
            to_urls[path] = fc.to_url

    from_map = build_public_symbol_map(from_files)
    to_map = build_public_symbol_map(to_files)
    to_syntax_errors = set(to_map.syntax_error_paths)
    to_unresolved_names = set(to_map.unresolved_names)
    if from_map.syntax_error_paths or to_map.syntax_error_paths:
        complete = False

    for note in [*from_map.coverage_notes, *to_map.coverage_notes]:
        if note not in coverage_notes:
            coverage_notes.append(note)

    if changed_public_paths is not None:
        expected_paths = set(changed_public_paths)
        if changed_pkg_paths is not None:
            expected_paths |= (
                set(from_map.referenced_paths) | set(to_map.referenced_paths)
            ) & changed_pkg_paths
        missing_paths = sorted(expected_paths - set(bounded_by_path))
        if missing_paths:
            complete = False
            coverage_notes.append(
                f"API diff missing file contents for {len(missing_paths)}/"
                f"{len(expected_paths)} changed public/defining .py file(s)."
            )

    # Cache parsed definitions per (side, path) so each defining module is parsed at most once.
    defs_cache: dict[tuple[str, str], ModuleAPI | None] = {}
    qual_to_path: dict[str, dict[str, str]] = {
        "from": {module_qualname(p): p for p in sorted(from_files)},
        "to": {module_qualname(p): p for p in sorted(to_files)},
    }

    def _get_defs(side: str, path: str) -> ModuleAPI | None:
        cache_key = (side, path)
        if cache_key in defs_cache:
            return defs_cache[cache_key]
        src = from_files.get(path) if side == "from" else to_files.get(path)
        if src is None:
            defs_cache[cache_key] = None
            return None
        try:
            parsed = extract_all_module_defs(src)
        except SyntaxError:
            nonlocal complete
            complete = False
            note = f"API diff skipped '{path}' ({side}_tag): SyntaxError."
            if note not in coverage_notes:
                coverage_notes.append(note)
            defs_cache[cache_key] = None
            return None
        defs_cache[cache_key] = parsed
        return parsed

    def _follow_symbol_to_class(
        side: str,
        module_path: str,
        sym_name: str,
        *,
        depth: int = 0,
        visited: set[tuple[str, str]] | None = None,
    ) -> tuple[tuple[str, str] | None, bool]:
        """Resolve a symbol reference to ((defining_path, cls_name), is_known_non_package)."""
        if depth > 8:
            return None, False
        seen = visited if visited is not None else set()
        state = (module_path, sym_name)
        if state in seen:
            return None, False
        seen.add(state)

        defs = _get_defs(side, module_path)
        if defs is None:
            return None, False

        if sym_name in defs.classes:
            return (module_path, sym_name), False

        if sym_name in defs.local_aliases:
            return _follow_symbol_to_class(
                side, module_path, defs.local_aliases[sym_name], depth=depth + 1, visited=seen
            )

        side_files = from_files if side == "from" else to_files
        if sym_name in defs.relative_imports:
            mod, imp_name, level = defs.relative_imports[sym_name]
            for cand_path, cand_sym in resolve_relative_import_candidates(
                module_path, mod, imp_name, level
            ):
                if cand_path in side_files and cand_sym:
                    return _follow_symbol_to_class(
                        side, cand_path, cand_sym, depth=depth + 1, visited=seen
                    )
            return None, False

        if sym_name in defs.absolute_imports:
            mod, imp_name = defs.absolute_imports[sym_name]
            if (mod, imp_name) in _MARKER_IMPORT_BASES:
                return None, True
            target_path = qual_to_path[side].get(mod)
            if target_path is not None:
                return _follow_symbol_to_class(
                    side, target_path, imp_name, depth=depth + 1, visited=seen
                )
            return None, False

        for star_mod, star_level in defs.star_imports:
            target_path = None
            if star_level >= 1:
                cands = resolve_relative_import_candidates(
                    module_path, star_mod, "__init__", star_level
                )[:2]
                target_path = next((p for p, _ in cands if p in side_files), None)
            elif star_mod:
                target_path = qual_to_path[side].get(star_mod)
            if target_path is not None:
                res = _follow_symbol_to_class(
                    side, target_path, sym_name, depth=depth + 1, visited=seen
                )
                if res[0] is not None or res[1]:
                    return res

        if sym_name in _BUILTIN_NON_PACKAGE_BASES:
            return None, True
        return None, False

    def _resolve_base_expr(
        side: str,
        module_path: str,
        base_expr: str,
    ) -> tuple[tuple[str, str] | None, bool]:
        defs = _get_defs(side, module_path)
        if defs is None:
            return None, False

        if "." not in base_expr:
            return _follow_symbol_to_class(side, module_path, base_expr)

        head, tail = base_expr.split(".", 1)
        side_files = from_files if side == "from" else to_files
        full_dotted: str | None = None

        if head in defs.module_imports:
            full_dotted = f"{defs.module_imports[head]}.{tail}"
        elif head in defs.absolute_imports:
            mod, imp_name = defs.absolute_imports[head]
            full_dotted = f"{mod}.{imp_name}.{tail}"
        elif head in defs.relative_imports:
            mod, imp_name, level = defs.relative_imports[head]
            cands = resolve_relative_import_candidates(module_path, mod, imp_name, level)
            # First check if head is a submodule (cand_sym == "").
            for cand_path, cand_sym in cands:
                if not cand_sym and cand_path in side_files:
                    sub_qual = module_qualname(cand_path)
                    full_dotted = f"{sub_qual}.{tail}"
                    break
            if full_dotted is None and cands:
                # Even if subpackage __init__.py is absent, compute its dotted qualname.
                sub_cand = next((p for p, s in cands if not s), cands[0][0])
                full_dotted = f"{module_qualname(sub_cand)}.{tail}"
        else:
            full_dotted = base_expr

        mod_part, _, cls_part = full_dotted.rpartition(".")
        if (mod_part, cls_part) in _MARKER_IMPORT_BASES:
            return None, True
        target_path = qual_to_path[side].get(mod_part)
        if target_path is not None:
            return _follow_symbol_to_class(side, target_path, cls_part)
        return None, False

    def _collect_class_methods(
        side: str,
        module_path: str,
        cls_name: str,
        *,
        depth: int = 0,
        visited: set[tuple[str, str]] | None = None,
    ) -> tuple[dict[str, tuple[FuncSpec, str]], list[str]]:
        """Collect class and inherited methods as {meth: (spec, path)} plus unresolved bases."""
        if depth > 8:
            return {}, [f"{cls_name} (max inheritance depth)"]
        seen = visited if visited is not None else set()
        key = (module_path, cls_name)
        if key in seen:
            return {}, []
        seen = seen | {key}

        defs = _get_defs(side, module_path)
        if defs is None:
            return {}, [cls_name]
        cls_spec = defs.classes.get(cls_name)
        if cls_spec is None:
            return {}, [cls_name]

        collected: dict[str, tuple[FuncSpec, str]] = {}
        unresolved_bases: list[str] = []
        if cls_spec.has_dynamic_base:
            unresolved_bases.append("<dynamic base>")

        # Walk bases right-to-left so earlier bases take precedence over later ones.
        for base_expr in reversed(cls_spec.bases):
            resolved, is_known_non_pkg = _resolve_base_expr(side, module_path, base_expr)
            if is_known_non_pkg:
                continue
            if resolved is None:
                if base_expr not in unresolved_bases:
                    unresolved_bases.append(base_expr)
                continue
            base_path, base_cls = resolved
            base_methods, base_unresolved = _collect_class_methods(
                side, base_path, base_cls, depth=depth + 1, visited=seen
            )
            collected.update(base_methods)
            for ub in base_unresolved:
                if ub not in unresolved_bases:
                    unresolved_bases.append(ub)

        # Subclass methods override inherited ones.
        for meth_name, meth_spec in cls_spec.methods.items():
            collected[meth_name] = (meth_spec, module_path)
        return collected, unresolved_bases

    findings: list[Finding] = []
    evidence: list[StoredEvidence] = []
    symbols_checked = 0
    finding_idx = 1
    # Collect removed-parameter hits so removals of the same param across many functions
    # are grouped into one finding with a symbol list and one evidence URL per symbol.
    param_removed_groups: dict[
        str,
        list[tuple[list[str], str, int | None, Sequence[str | None]]],
    ] = {}

    def _alias_suffix(aliases: Sequence[str]) -> str:
        if len(aliases) <= 1:
            return ""
        extras = ", ".join(f"`{a}`" for a in aliases[1:])
        return f" (also exported as {extras})"

    def _add_finding(
        *,
        category: FindingCategory,
        severity: Severity,
        confidence: Confidence,
        key: str,
        symbol: str,
        description: str,
        evidence_urls: Sequence[str | None],
        affected_symbols: Sequence[str] | None = None,
        exact_evidence_urls: Sequence[str] | None = None,
        change_kind: str | None = None,
        parameter_name: str | None = None,
        recorded_symbols: Sequence[str] | None = None,
    ) -> None:
        nonlocal finding_idx
        if exact_evidence_urls is not None:
            urls = list(exact_evidence_urls)
        else:
            urls = _dedupe_urls([*evidence_urls, compare_url])
        primary_url = urls[0] if urls else "https://github.com"
        ev_id = make_evidence_id(f"signal:{key}", primary_url, version_window)
        ev = StoredEvidence(
            evidence_id=ev_id,
            source_group="signals",
            source_type="signal",
            url=primary_url,
            title=f"AST API diff: {symbol}",
            snippet=make_snippet(description),
            full_text=description,
            untrusted=False,
            metadata={"signal_key": key},
        )
        evidence.append(ev)
        resolved_change_kind = change_kind or (key.split(":", 1)[0] if ":" in key else None)
        resolved_affected = list(affected_symbols) if affected_symbols is not None else [symbol]
        findings.append(
            Finding(
                id=f"SIG-API-{finding_idx:03d}",
                category=category,
                severity=severity,
                description=description,
                affected_symbols=resolved_affected,
                evidence=urls or [primary_url],
                evidence_ids=[ev.evidence_id],
                confidence=confidence,
                deterministic=True,
                change_kind=resolved_change_kind,
                parameter_name=parameter_name,
                recorded_symbols=list(recorded_symbols) if recorded_symbols is not None else [],
            )
        )
        finding_idx += 1

    def _extract_param_from_signal_key(key: str) -> str | None:
        parts = key.split(":")
        kind = parts[0] if parts else ""
        if kind in {"param_removed", "param_new_required", "param_made_required", "param_default"}:
            return parts[-1] if len(parts) >= 3 else None
        if kind == "param_renamed" and len(parts) >= 3:
            return parts[2].split("->", 1)[0] or None
        if kind == "param_kind" and len(parts) >= 3:
            return parts[2] or None
        return None

    def _record_signature_changes(
        *,
        qual_symbol: str,
        aliases: Sequence[str],
        old_spec: FuncSpec,
        new_spec: FuncSpec,
        from_url: str | None,
        to_url: str | None,
        ev_urls: Sequence[str | None],
    ) -> None:
        alias_list = list(aliases) if aliases else [qual_symbol]
        for cat, sev, conf, key, desc in _diff_func_signatures(qual_symbol, old_spec, new_spec):
            if key.startswith("param_removed:"):
                param_name = key.rsplit(":", 1)[-1]
                primary_base = normalize_url(to_url or from_url or compare_url or "")
                line = new_spec.lineno if to_url else old_spec.lineno
                param_removed_groups.setdefault(param_name, []).append(
                    (alias_list, primary_base, line, ev_urls)
                )
                continue
            _add_finding(
                category=cat,
                severity=sev,
                confidence=conf,
                key=key,
                symbol=qual_symbol,
                description=desc,
                evidence_urls=ev_urls,
                affected_symbols=alias_list,
                change_kind=key.split(":", 1)[0],
                parameter_name=_extract_param_from_signal_key(key),
            )

    def _canonical_sort_key(sym: ExportedSymbol) -> tuple[int, str]:
        return (sym.public_name.count("."), sym.public_name)

    to_by_def: dict[tuple[str, str], list[ExportedSymbol]] = {}
    for sym in to_map.symbols.values():
        to_by_def.setdefault((sym.defining_path, sym.defining_symbol), []).append(sym)
    for syms in to_by_def.values():
        syms.sort(key=_canonical_sort_key)

    from_by_def: dict[tuple[str, str], list[ExportedSymbol]] = {}
    for sym in from_map.symbols.values():
        from_by_def.setdefault((sym.defining_path, sym.defining_symbol), []).append(sym)
    for syms in from_by_def.values():
        syms.sort(key=_canonical_sort_key)

    ordered_groups = sorted(
        from_by_def.items(),
        key=lambda item: (_canonical_sort_key(item[1][0]), item[0]),
    )

    for (from_def_path, from_def_sym), group in ordered_groups:
        old_defs = _get_defs("from", from_def_path)
        if old_defs is None:
            continue
        old_fn = old_defs.functions.get(from_def_sym)
        old_cls = old_defs.classes.get(from_def_sym)

        surviving: list[ExportedSymbol] = []
        unresolved_missing: list[ExportedSymbol] = []
        dropped: list[ExportedSymbol] = []
        for sym in group:
            if sym.public_name in to_map.symbols:
                surviving.append(sym)
            elif (
                sym.public_name in to_unresolved_names
                or sym.defining_path in skipped_missing_to_paths
                or sym.defining_path in to_syntax_errors
                or sym.export_path in to_syntax_errors
            ):
                unresolved_missing.append(sym)
            else:
                dropped.append(sym)

        if unresolved_missing:
            complete = False

        still_public_targets = to_by_def.get((from_def_path, from_def_sym), [])

        # Case 1: symbol disappeared from all public exports (and is not public elsewhere).
        if not surviving and not unresolved_missing and not still_public_targets and dropped:
            if symbols_checked >= resolved_limits.max_symbols:
                truncated = True
                complete = False
                coverage_notes.append(
                    f"API diff truncated at max_symbols={resolved_limits.max_symbols}."
                )
                break
            symbols_checked += 1

            aliases = [s.public_name for s in dropped]
            primary = aliases[0]
            suffix = _alias_suffix(aliases)
            if old_fn is not None:
                desc = f"Removed public function `{primary}`{suffix}."
                key = f"func_removed:{primary}"
            elif old_cls is not None:
                desc = f"Removed public class `{primary}`{suffix}."
                key = f"class_removed:{primary}"
            else:
                desc = f"Removed public symbol `{primary}`{suffix} from package exports."
                key = f"symbol_removed:{primary}"
            ev_urls = [
                from_urls.get(from_def_path) or from_urls.get(dropped[0].export_path),
                *(to_urls.get(s.export_path) for s in dropped),
            ]
            _add_finding(
                category="api_removed",
                severity="high",
                confidence="high",
                key=key,
                symbol=primary,
                description=desc,
                evidence_urls=ev_urls,
                affected_symbols=aliases,
            )
            continue

        # Case 2: dropped re-import(s) where the symbol remains public at its defining module.
        if dropped and (still_public_targets or surviving):
            target_candidates = still_public_targets or [
                to_map.symbols[s.public_name] for s in surviving
            ]
            defining_target = next(
                (t for t in target_candidates if t.export_path == t.defining_path),
                target_candidates[0],
            )
            for dropped_sym in dropped:
                if symbols_checked >= resolved_limits.max_symbols:
                    truncated = True
                    complete = False
                    coverage_notes.append(
                        f"API diff truncated at max_symbols={resolved_limits.max_symbols}."
                    )
                    break
                symbols_checked += 1

                export_mod = module_qualname(dropped_sym.export_path)
                ev_urls = [
                    from_urls.get(dropped_sym.export_path),
                    to_urls.get(dropped_sym.export_path),
                    to_urls.get(defining_target.defining_path),
                ]
                _add_finding(
                    category="other",
                    severity="medium",
                    confidence="high",
                    key=f"import_path_changed:{dropped_sym.public_name}",
                    symbol=dropped_sym.public_name,
                    description=(
                        f"Import path changed: `{dropped_sym.public_name}` is no longer "
                        f"re-exported from `{export_mod}`; still public at "
                        f"`{defining_target.public_name}`."
                    ),
                    evidence_urls=ev_urls,
                    affected_symbols=[dropped_sym.public_name],
                    change_kind="import_path_changed",
                )

        if not surviving:
            continue

        # Case 3: diff surviving exports once per canonical (to_defining_path, to_defining_symbol).
        by_to_def: dict[tuple[str, str], list[ExportedSymbol]] = {}
        for from_sym in surviving:
            to_sym = to_map.symbols[from_sym.public_name]
            by_to_def.setdefault((to_sym.defining_path, to_sym.defining_symbol), []).append(
                from_sym
            )

        for (to_def_path, to_def_sym), sub_group in sorted(
            by_to_def.items(),
            key=lambda item: (_canonical_sort_key(item[1][0]), item[0]),
        ):
            aliases = [s.public_name for s in sub_group]
            primary = aliases[0]
            primary_from = sub_group[0]
            primary_to = to_map.symbols[primary]

            # Alias target changed (e.g. `from ._a import Foo as Bar` -> `Baz as Bar`).
            # Note: moving the same symbol between private modules is NOT a finding.
            if from_def_sym != to_def_sym:
                if symbols_checked >= resolved_limits.max_symbols:
                    truncated = True
                    complete = False
                    coverage_notes.append(
                        f"API diff truncated at max_symbols={resolved_limits.max_symbols}."
                    )
                    break
                symbols_checked += 1
                ev_urls = [
                    from_urls.get(from_def_path) or from_urls.get(primary_from.export_path),
                    to_urls.get(to_def_path) or to_urls.get(primary_to.export_path),
                ]
                _add_finding(
                    category="signature_changed",
                    severity="medium",
                    confidence="medium",
                    key=f"alias_changed:{primary}",
                    symbol=primary,
                    description=(
                        f"Public alias `{primary}`{_alias_suffix(aliases)} changed target from "
                        f"`{from_def_sym}` to `{to_def_sym}`."
                    ),
                    evidence_urls=ev_urls,
                    affected_symbols=aliases,
                )

            new_defs = _get_defs("to", to_def_path)
            if new_defs is None:
                continue

            new_fn = new_defs.functions.get(to_def_sym)
            new_cls = new_defs.classes.get(to_def_sym)

            new_cls_methods: dict[str, tuple[FuncSpec, str]] = {}
            new_unresolved_bases: list[str] = []
            if old_cls is not None and new_cls is not None:
                new_cls_methods, new_unresolved_bases = _collect_class_methods(
                    "to", to_def_path, to_def_sym
                )

            # Skip untouched symbols whose defining, export, and base files did not change.
            if changed_pkg_paths is not None:
                base_paths = {p for _, p in new_cls_methods.values()}
                touched = (
                    from_def_path in changed_pkg_paths
                    or to_def_path in changed_pkg_paths
                    or from_def_path != to_def_path
                    or from_def_sym != to_def_sym
                    or any(s.export_path in changed_pkg_paths for s in sub_group)
                    or any(
                        to_map.symbols[s.public_name].export_path in changed_pkg_paths
                        for s in sub_group
                    )
                    or bool(base_paths & changed_pkg_paths)
                )
                if not touched:
                    continue

            if symbols_checked >= resolved_limits.max_symbols:
                truncated = True
                complete = False
                coverage_notes.append(
                    f"API diff truncated at max_symbols={resolved_limits.max_symbols}."
                )
                break
            symbols_checked += 1

            from_def_url = from_urls.get(from_def_path) or from_urls.get(primary_from.export_path)
            to_def_url = to_urls.get(to_def_path) or to_urls.get(primary_to.export_path)
            ev_urls = [from_def_url, to_def_url]

            if old_fn is not None and new_fn is not None:
                _record_signature_changes(
                    qual_symbol=primary,
                    aliases=aliases,
                    old_spec=old_fn,
                    new_spec=new_fn,
                    from_url=from_def_url,
                    to_url=to_def_url,
                    ev_urls=ev_urls,
                )
            elif old_cls is not None and new_cls is not None:
                unverified_removed_methods: list[str] = []
                for meth_name in sorted(old_cls.methods):
                    if symbols_checked >= resolved_limits.max_symbols:
                        truncated = True
                        complete = False
                        coverage_notes.append(
                            f"API diff truncated at max_symbols={resolved_limits.max_symbols}."
                        )
                        break
                    symbols_checked += 1
                    meth_aliases = [f"{a}.{meth_name}" for a in aliases]
                    meth_primary = meth_aliases[0]
                    if meth_name not in new_cls_methods:
                        if new_unresolved_bases:
                            unverified_removed_methods.append(meth_name)
                            continue
                        _add_finding(
                            category="api_removed",
                            severity="high",
                            confidence="high",
                            key=f"method_removed:{meth_primary}",
                            symbol=meth_primary,
                            description=(
                                f"Removed public method `{meth_primary}`"
                                f"{_alias_suffix(meth_aliases)}."
                            ),
                            evidence_urls=ev_urls,
                            affected_symbols=meth_aliases,
                        )
                        continue
                    new_meth_spec, new_meth_path = new_cls_methods[meth_name]
                    meth_to_url = to_urls.get(new_meth_path) or to_def_url
                    _record_signature_changes(
                        qual_symbol=meth_primary,
                        aliases=meth_aliases,
                        old_spec=old_cls.methods[meth_name],
                        new_spec=new_meth_spec,
                        from_url=from_def_url,
                        to_url=meth_to_url,
                        ev_urls=[from_def_url, meth_to_url],
                    )
                if unverified_removed_methods:
                    complete = False
                    bases_str = ", ".join(new_unresolved_bases)
                    preview = ", ".join(unverified_removed_methods[:6])
                    extra = (
                        f" (+{len(unverified_removed_methods) - 6} more)"
                        if len(unverified_removed_methods) > 6
                        else ""
                    )
                    coverage_notes.append(
                        f"Unverified method removal(s) on `{primary}`: unresolved base "
                        f"class(es) [{bases_str}] ({len(unverified_removed_methods)} method(s): "
                        f"{preview}{extra})."
                    )
            elif (old_fn is not None and new_cls is not None) or (
                old_cls is not None and new_fn is not None
            ):
                _add_finding(
                    category="signature_changed",
                    severity="high",
                    confidence="high",
                    key=f"kind_changed:{primary}",
                    symbol=primary,
                    description=(
                        f"Public symbol `{primary}`{_alias_suffix(aliases)} changed between "
                        "function and class."
                    ),
                    evidence_urls=ev_urls,
                    affected_symbols=aliases,
                )

    for param_name in sorted(param_removed_groups):
        entries = sorted(param_removed_groups[param_name], key=lambda item: item[0][0])
        if len(entries) == 1:
            aliases, _, _, ev_urls = entries[0]
            primary = aliases[0]
            _add_finding(
                category="signature_changed",
                severity="high",
                confidence="high",
                key=f"param_removed:{primary}:{param_name}",
                symbol=primary,
                description=(
                    f"Removed parameter `{param_name}` from `{primary}`{_alias_suffix(aliases)}."
                ),
                evidence_urls=ev_urls,
                affected_symbols=aliases,
                change_kind="param_removed",
                parameter_name=param_name,
            )
            continue

        symbols: list[str] = []
        base_url_counts: dict[str, int] = {}
        expanded_entries: list[tuple[str, str, int | None]] = []
        for aliases, base_url, lineno, _ in entries:
            for sym in aliases:
                if sym not in symbols:
                    symbols.append(sym)
                    expanded_entries.append((sym, base_url, lineno))
                    if base_url:
                        base_url_counts[base_url] = base_url_counts.get(base_url, 0) + 1

        per_symbol_urls: list[str] = []
        for _, base_url, lineno in expanded_entries:
            if not base_url:
                url = compare_url or "https://github.com"
            elif base_url_counts.get(base_url, 0) > 1 and lineno is not None:
                url = f"{base_url}#L{lineno}"
            else:
                url = base_url
            per_symbol_urls.append(url)

        sym_list = ", ".join(f"`{s}`" for s in symbols)
        _add_finding(
            category="signature_changed",
            severity="high",
            confidence="high",
            key=f"param_removed_group:{param_name}:{','.join(symbols)}",
            symbol=f"{param_name} ({len(symbols)} symbols)",
            description=(
                f"Removed parameter `{param_name}` from {len(symbols)} public symbols: {sym_list}."
            ),
            evidence_urls=(),
            affected_symbols=symbols,
            exact_evidence_urls=per_symbol_urls,
            change_kind="param_removed",
            parameter_name=param_name,
            recorded_symbols=symbols,
        )

    # Collect all public API names, parameter lists, and uncaptured exports for grounding.
    known_public_symbols: set[str] = set()
    uncaptured_symbols: set[str] = set(from_map.unresolved_names) | set(to_map.unresolved_names)
    symbol_params_sets: dict[str, set[str]] = {}

    for side, sym_map in (("from", from_map), ("to", to_map)):
        for pub_name, sym_info in sym_map.symbols.items():
            defs = _get_defs(side, sym_info.defining_path)
            if defs is None:
                uncaptured_symbols.add(pub_name)
                continue
            known_public_symbols.add(pub_name)
            fn_spec = defs.functions.get(sym_info.defining_symbol)
            if fn_spec is not None:
                symbol_params_sets.setdefault(pub_name, set()).update(
                    p.name for p in fn_spec.params if p.name
                )
            cls_spec = defs.classes.get(sym_info.defining_symbol)
            if cls_spec is not None:
                all_methods, _ = _collect_class_methods(
                    side, sym_info.defining_path, sym_info.defining_symbol
                )
                for meth_name, (meth_spec, _) in all_methods.items():
                    meth_qual = f"{pub_name}.{meth_name}"
                    known_public_symbols.add(meth_qual)
                    pnames = [p.name for p in meth_spec.params if p.name]
                    if pnames:
                        symbol_params_sets.setdefault(meth_qual, set()).update(pnames)
                        if meth_name == "__init__":
                            symbol_params_sets.setdefault(pub_name, set()).update(pnames)

    # A symbol captured at either version is grounded, not uncaptured.
    uncaptured_symbols -= known_public_symbols
    symbol_params = {k: sorted(v) for k, v in sorted(symbol_params_sets.items()) if v}

    coverage_notes.append(OUT_OF_SCOPE_NOTE)

    return SignalBatch(
        findings=findings,
        evidence=evidence,
        public_symbols=sorted(known_public_symbols),
        symbol_params=symbol_params,
        uncaptured_symbols=sorted(uncaptured_symbols),
        coverage_notes=coverage_notes,
        truncated=truncated,
        complete=complete,
    )


def _extract_dotted_package_symbols(text: str, *, package: str) -> list[str]:
    """Extract dotted package names like `httpx.SSLContext` from free text (excluding paths)."""
    pkg_clean = package.strip().lower()
    if not pkg_clean:
        return []
    pkg_variants = sorted({pkg_clean, pkg_clean.replace("-", "_")}, key=len, reverse=True)
    alt = "|".join(re.escape(v) for v in pkg_variants)
    pattern = re.compile(
        rf"(?<![A-Za-z0-9_./:-])(?:{alt})(?:\.[A-Za-z_][A-Za-z0-9_]*)+",
        re.IGNORECASE,
    )
    found: list[str] = []
    seen: set[str] = set()
    for m in pattern.finditer(text):
        token = m.group(0).rstrip(".,;:")
        low = token.lower()
        # Exclude module file names like httpx.py or foo.txt.
        if low.endswith((".py", ".md", ".rst", ".txt", ".json", ".toml", ".yaml", ".yml")):
            continue
        if low not in seen:
            seen.add(low)
            found.append(token)
    return found


def _raw_symbol_segments(raw_sym: str) -> list[str]:
    cleaned = raw_sym.strip().strip("`'\"()[]{}").rstrip(".,;:")
    return [seg for seg in cleaned.split(".") if seg]


def _has_private_segment(raw_sym: str) -> bool:
    """Return True if any non-dunder segment after the package name starts with '_'."""
    segs = _raw_symbol_segments(raw_sym)
    for seg in segs[1:]:
        if seg.startswith("_") and not (
            len(seg) >= 4 and seg.startswith("__") and seg.endswith("__")
        ):
            return True
    return False


def _is_constant_or_class_attr(raw_sym: str) -> bool:
    """Return True for ALL_CAPS module constants or class attributes (<pkg>.Class.ATTRIBUTE)."""
    segs = _raw_symbol_segments(raw_sym)
    if len(segs) < 2:
        return False
    last = segs[-1]
    return any(ch.isalpha() for ch in last) and last == last.upper()


def _classify_symbol_grounding(
    raw_sym: str,
    *,
    known: set[str],
    params_by_owner: Mapping[str, set[str]],
    uncaptured: set[str],
) -> tuple[GroundingStatus, str | None]:
    norm = normalize_symbol(raw_sym)
    if not norm:
        return "cannot_check", "empty symbol"
    if _has_private_segment(raw_sym):
        return "cannot_check", "private module, outside the public API diff"
    if not known and not uncaptured:
        return "cannot_check", "no public API AST available"
    if norm in known:
        return "grounded", None

    owner, sep, member = norm.rpartition(".")
    if sep:
        if owner in known and member in params_by_owner.get(owner, set()):
            return "grounded", None
        if owner in uncaptured:
            return "cannot_check", "defining module absent from snapshot"

    if _is_constant_or_class_attr(raw_sym):
        return "cannot_check", "class attribute or module constant, outside the public API diff"

    if norm in uncaptured:
        return "cannot_check", "defining module absent from snapshot"

    parts = norm.split(".")
    if len(parts) >= 2 and f"{parts[0]}.{parts[1]}" in uncaptured:
        return "cannot_check", "defining module absent from snapshot"

    return "symbol_not_found", None


def _build_grounding_sets(
    public_symbols: Sequence[str],
    symbol_params: Mapping[str, Sequence[str]] | None,
    uncaptured_symbols: Sequence[str] | None,
) -> tuple[set[str], dict[str, set[str]], set[str]]:
    known = {norm for s in public_symbols if (norm := normalize_symbol(s))}
    uncaptured = {norm for s in (uncaptured_symbols or ()) if (norm := normalize_symbol(s))}
    uncaptured -= known
    params_by_owner: dict[str, set[str]] = {}
    for owner, params in (symbol_params or {}).items():
        norm_owner = normalize_symbol(owner)
        if not norm_owner:
            continue
        cleaned_params = {p.strip().lower() for p in params if p and p.strip()}
        if cleaned_params:
            params_by_owner.setdefault(norm_owner, set()).update(cleaned_params)
    return known, params_by_owner, uncaptured


def ground_llm_findings(
    findings: Sequence[Finding],
    *,
    package: str,
    public_symbols: Sequence[str],
    symbol_params: Mapping[str, Sequence[str]] | None = None,
    uncaptured_symbols: Sequence[str] | None = None,
) -> list[Finding]:
    """Deterministically ground LLM findings' symbols & descriptions against AST public API."""
    pkg_clean = package.strip().lower()
    if not pkg_clean:
        return list(findings)

    known, params_by_owner, uncaptured = _build_grounding_sets(
        public_symbols, symbol_params, uncaptured_symbols
    )
    if not known and not uncaptured:
        return list(findings)

    prefixes = (f"{pkg_clean}.", f"{pkg_clean.replace('-', '_')}.")
    grounded: list[Finding] = []
    for finding in findings:
        if finding.deterministic:
            grounded.append(finding)
            continue

        pkg_symbols: list[str] = []
        seen_norms: set[str] = set()
        for raw_sym in finding.affected_symbols:
            norm = normalize_symbol(raw_sym)
            if norm and norm not in seen_norms and any(norm.startswith(p) for p in prefixes):
                seen_norms.add(norm)
                pkg_symbols.append(raw_sym.strip())

        for desc_sym in _extract_dotted_package_symbols(finding.description, package=package):
            norm = normalize_symbol(desc_sym)
            if norm and norm not in seen_norms:
                seen_norms.add(norm)
                pkg_symbols.append(desc_sym)

        if not pkg_symbols:
            grounded.append(finding)
            continue

        missing: list[str] = []
        cannot_check: list[tuple[str, str]] = []
        for sym in pkg_symbols:
            status, reason = _classify_symbol_grounding(
                sym,
                known=known,
                params_by_owner=params_by_owner,
                uncaptured=uncaptured,
            )
            if status == "symbol_not_found":
                missing.append(sym)
            elif status == "cannot_check":
                cannot_check.append((sym, reason or "defining module absent from snapshot"))

        if missing:
            grounded.append(
                finding.model_copy(
                    update={
                        "grounding": "symbol_not_found",
                        "grounding_note": (
                            f"Symbol(s) not found in from/to public API AST: {', '.join(missing)}"
                        ),
                    }
                )
            )
        elif cannot_check:
            detail = "; ".join(f"{sym} ({reason})" for sym, reason in cannot_check)
            grounded.append(
                finding.model_copy(
                    update={
                        "grounding": "cannot_check",
                        "grounding_note": f"Symbol(s) could not be checked: {detail}",
                    }
                )
            )
        else:
            grounded.append(
                finding.model_copy(
                    update={
                        "grounding": "grounded",
                        "grounding_note": None,
                    }
                )
            )
    return grounded


def ground_recommended_steps(
    steps: Sequence[str],
    *,
    package: str,
    public_symbols: Sequence[str],
    symbol_params: Mapping[str, Sequence[str]] | None = None,
    uncaptured_symbols: Sequence[str] | None = None,
) -> tuple[list[str], list[StepGrounding]]:
    """Scan recommended steps for dotted package names and flag ungrounded ones without removing."""
    if not steps:
        return [], []

    known, params_by_owner, uncaptured = _build_grounding_sets(
        public_symbols, symbol_params, uncaptured_symbols
    )
    if not known and not uncaptured:
        return list(steps), []

    updated_steps: list[str] = []
    step_groundings: list[StepGrounding] = []
    for idx, step in enumerate(steps):
        syms = _extract_dotted_package_symbols(step, package=package)
        if not syms:
            updated_steps.append(step)
            continue

        missing: list[str] = []
        cannot_check: list[str] = []
        for sym in syms:
            status, _ = _classify_symbol_grounding(
                sym,
                known=known,
                params_by_owner=params_by_owner,
                uncaptured=uncaptured,
            )
            if status == "symbol_not_found":
                missing.append(sym)
            elif status == "cannot_check":
                cannot_check.append(sym)

        if missing:
            flag = f"[ungrounded symbol_not_found: {', '.join(missing)}]"
            flagged_step = step if flag in step else f"{step} {flag}"
            updated_steps.append(flagged_step)
            step_groundings.append(
                StepGrounding(
                    index=idx,
                    step=flagged_step,
                    grounding="symbol_not_found",
                    missing_symbols=missing,
                    cannot_check_symbols=cannot_check,
                )
            )
        elif cannot_check:
            updated_steps.append(step)
            step_groundings.append(
                StepGrounding(
                    index=idx,
                    step=step,
                    grounding="cannot_check",
                    missing_symbols=[],
                    cannot_check_symbols=cannot_check,
                )
            )
        else:
            updated_steps.append(step)
            step_groundings.append(
                StepGrounding(
                    index=idx,
                    step=step,
                    grounding="grounded",
                    missing_symbols=[],
                    cannot_check_symbols=[],
                )
            )

    return updated_steps, step_groundings
