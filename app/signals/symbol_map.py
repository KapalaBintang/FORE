import ast
from collections.abc import Mapping
from dataclasses import dataclass, field

from pydantic import BaseModel, Field

from app.ingestion.snapshot import is_public_python_module_path


class ExportedSymbol(BaseModel):
    """A public API symbol resolved through package __init__.py and re-export chains."""

    public_name: str
    export_path: str
    exported_as: str
    defining_path: str
    defining_symbol: str
    chain: list[str] = Field(default_factory=list)


class PublicSymbolMap(BaseModel):
    """Static AST map from public package symbol names to their defining modules & symbols."""

    symbols: dict[str, ExportedSymbol] = Field(default_factory=dict)
    referenced_paths: list[str] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)
    unresolved_names: list[str] = Field(default_factory=list)
    syntax_error_paths: list[str] = Field(default_factory=list)
    coverage_notes: list[str] = Field(default_factory=list)


@dataclass(slots=True)
class _ModuleExportInfo:
    path: str
    dunder_all: list[str] | None = None
    dunder_all_dynamic: bool = False
    # local_name -> (target_module_rel_parts, imported_name, level)
    relative_imports: dict[str, tuple[str | None, str, int]] = field(default_factory=dict)
    # local_name -> target_local_name for simple `Alias = Target`
    local_aliases: dict[str, str] = field(default_factory=dict)
    # local function / async function / class definitions
    local_defs: set[str] = field(default_factory=set)
    # local assignments (constants/variables) that are not functions or classes
    local_values: set[str] = field(default_factory=set)
    star_imports: list[tuple[str | None, int]] = field(default_factory=list)


def normalize_module_path(path: str) -> str:
    return path.strip().strip("/").replace("\\", "/")


def module_qualname(path: str) -> str:
    clean = normalize_module_path(path)
    if clean.endswith("/__init__.py"):
        clean = clean[: -len("/__init__.py")]
    elif clean.endswith(".py"):
        clean = clean[: -len(".py")]
    # Strip common 'src/' layout prefix when forming public package names.
    if clean.startswith("src/"):
        clean = clean[len("src/") :]
    return clean.replace("/", ".")


def _extract_string_sequence(node: ast.expr | None) -> tuple[list[str], bool]:
    """Extract string literals from list/tuple/set; returns (names, is_dynamic)."""
    if node is None:
        return [], True
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        names: list[str] = []
        dynamic = False
        for elt in node.elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                names.append(elt.value)
            else:
                dynamic = True
        return names, dynamic
    return [], True


def _parse_module_exports(path: str, source: str) -> _ModuleExportInfo:
    tree = ast.parse(source)
    info = _ModuleExportInfo(path=normalize_module_path(path))

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            info.local_defs.add(node.name)
            continue

        if isinstance(node, ast.ImportFrom) and node.level >= 1:
            for alias in node.names:
                if alias.name == "*":
                    info.star_imports.append((node.module, node.level))
                    continue
                bound = alias.asname or alias.name
                info.relative_imports[bound] = (node.module, alias.name, node.level)
            continue

        if isinstance(node, ast.Assign):
            for target in node.targets:
                if not isinstance(target, ast.Name):
                    continue
                if target.id == "__all__":
                    names, is_dyn = _extract_string_sequence(node.value)
                    info.dunder_all = names
                    info.dunder_all_dynamic = info.dunder_all_dynamic or is_dyn
                elif isinstance(node.value, ast.Name):
                    info.local_aliases[target.id] = node.value.id
                else:
                    info.local_values.add(target.id)
            continue

        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == "__all__":
                names, is_dyn = _extract_string_sequence(node.value)
                info.dunder_all = names
                info.dunder_all_dynamic = info.dunder_all_dynamic or is_dyn
            elif isinstance(node.value, ast.Name):
                info.local_aliases[node.target.id] = node.value.id
            else:
                info.local_values.add(node.target.id)
            continue

        if (
            isinstance(node, ast.AugAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__all__"
            and isinstance(node.op, ast.Add)
        ):
            names, is_dyn = _extract_string_sequence(node.value)
            if info.dunder_all is None:
                info.dunder_all = []
            info.dunder_all.extend(names)
            info.dunder_all_dynamic = info.dunder_all_dynamic or is_dyn
            continue

        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and isinstance(node.value.func.value, ast.Name)
            and node.value.func.value.id == "__all__"
            and node.value.func.attr in ("extend", "append")
            and len(node.value.args) == 1
        ):
            arg = node.value.args[0]
            if info.dunder_all is None:
                info.dunder_all = []
            if node.value.func.attr == "append":
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    info.dunder_all.append(arg.value)
                else:
                    info.dunder_all_dynamic = True
            else:
                names, is_dyn = _extract_string_sequence(arg)
                info.dunder_all.extend(names)
                info.dunder_all_dynamic = info.dunder_all_dynamic or is_dyn

    return info


def resolve_relative_import_candidates(
    current_path: str,
    module: str | None,
    imported_name: str,
    level: int,
) -> list[tuple[str, str]]:
    """Return candidate (file_path, symbol_name) targets for a relative ImportFrom."""
    norm = normalize_module_path(current_path)
    parts = norm.split("/")
    # Package directory parts for current file.
    pkg_parts = parts[:-1]

    up = level - 1
    if up > len(pkg_parts):
        return []
    base_parts = pkg_parts[: len(pkg_parts) - up] if up > 0 else list(pkg_parts)

    candidates: list[tuple[str, str]] = []
    if module:
        mod_parts = [p for p in module.split(".") if p]
        target_base = "/".join([*base_parts, *mod_parts])
        candidates.append((f"{target_base}.py", imported_name))
        candidates.append((f"{target_base}/__init__.py", imported_name))
        # Also handle `from .sub import submod` where imported_name is a submodule.
        sub_base = "/".join([*base_parts, *mod_parts, imported_name])
        candidates.append((f"{sub_base}.py", ""))
        candidates.append((f"{sub_base}/__init__.py", ""))
    else:
        # `from . import sub` -> sub.py or sub/__init__.py
        sub_base = "/".join([*base_parts, imported_name])
        candidates.append((f"{sub_base}.py", ""))
        candidates.append((f"{sub_base}/__init__.py", ""))
    return candidates


def discover_reexport_target_paths(
    init_path: str,
    init_source: str,
    *,
    known_paths: set[str] | None = None,
    requested_names: set[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Return (target_file_paths, coverage_notes) referenced by relative re-exports in init_path."""
    try:
        info = _parse_module_exports(init_path, init_source)
    except SyntaxError:
        return [], [f"Could not parse '{init_path}' for re-exports: SyntaxError."]

    notes: list[str] = []
    if info.dunder_all_dynamic:
        notes.append(f"Dynamic __all__ in '{init_path}' cannot be fully resolved statically.")

    if requested_names is not None:
        export_names = sorted(requested_names)
    elif info.dunder_all is not None:
        export_names = list(dict.fromkeys(info.dunder_all))
    else:
        export_names = sorted(k for k in info.relative_imports if not k.startswith("_"))

    targets: list[str] = []
    seen: set[str] = set()
    for name in export_names:
        resolved_local = info.local_aliases.get(name, name)
        imp = info.relative_imports.get(resolved_local)
        if imp is None:
            continue
        mod, imp_name, level = imp
        for cand_path, _ in resolve_relative_import_candidates(init_path, mod, imp_name, level):
            if known_paths is not None and cand_path not in known_paths:
                continue
            if cand_path not in seen:
                seen.add(cand_path)
                targets.append(cand_path)

    for star_mod, star_level in info.star_imports:
        for cand_path, _ in resolve_relative_import_candidates(
            init_path, star_mod, "__init__", star_level
        ):
            if cand_path.endswith("__init__.py") or cand_path.endswith(".py"):
                if known_paths is not None and cand_path not in known_paths:
                    continue
                if cand_path not in seen:
                    seen.add(cand_path)
                    targets.append(cand_path)

    return targets, notes


def build_public_symbol_map(
    files_by_path: Mapping[str, str],
    *,
    max_depth: int = 5,
) -> PublicSymbolMap:
    """Build a public_name -> ExportedSymbol map across __init__.py and public modules."""
    normalized_files = {normalize_module_path(p): src for p, src in files_by_path.items()}
    parsed: dict[str, _ModuleExportInfo] = {}
    syntax_error_paths: list[str] = []
    coverage_notes: list[str] = []

    for path in sorted(normalized_files):
        try:
            parsed[path] = _parse_module_exports(path, normalized_files[path])
        except SyntaxError:
            syntax_error_paths.append(path)
            coverage_notes.append(f"Symbol map skipped '{path}': SyntaxError.")

    symbols: dict[str, ExportedSymbol] = {}
    referenced_paths: set[str] = set()
    unresolved: list[str] = []
    unresolved_names: list[str] = []

    def _resolve_chain(
        start_path: str,
        start_name: str,
        *,
        depth: int = 0,
        visited: tuple[tuple[str, str], ...] = (),
    ) -> tuple[str | None, str | None, list[str], str | None]:
        """Follow relative re-exports and aliases to (path, symbol, chain, reason)."""
        if depth > max_depth:
            return None, None, [f"{p}:{n}" for p, n in visited], "max re-export depth exceeded"
        if (start_path, start_name) in visited:
            return None, None, [f"{p}:{n}" for p, n in visited], "cyclic re-export"

        chain = [*visited, (start_path, start_name)]
        info = parsed.get(start_path)
        if info is None:
            return (
                None,
                None,
                [f"{p}:{n}" for p, n in chain],
                f"module '{start_path}' not available",
            )

        if start_name in info.local_defs:
            return start_path, start_name, [f"{p}:{n}" for p, n in chain], None

        if start_name in info.local_aliases:
            target_local = info.local_aliases[start_name]
            return _resolve_chain(
                start_path,
                target_local,
                depth=depth + 1,
                visited=chain,
            )

        if start_name in info.relative_imports:
            mod, imp_name, level = info.relative_imports[start_name]
            candidates = resolve_relative_import_candidates(start_path, mod, imp_name, level)
            for cand_path, cand_sym in candidates:
                if cand_path in parsed:
                    referenced_paths.add(cand_path)
                    if not cand_sym:
                        # Submodule export (e.g. `from . import sub`), not a callable/class.
                        return None, None, [f"{p}:{n}" for p, n in chain], "submodule export"
                    return _resolve_chain(
                        cand_path,
                        cand_sym,
                        depth=depth + 1,
                        visited=chain,
                    )
            if candidates:
                referenced_paths.add(candidates[0][0])
                return (
                    None,
                    None,
                    [f"{p}:{n}" for p, n in chain],
                    f"target module '{candidates[0][0]}' not in snapshot",
                )

        if info.star_imports:
            missing_star_targets: list[str] = []
            for star_mod, star_level in info.star_imports:
                candidates = resolve_relative_import_candidates(
                    start_path, star_mod, "__init__", star_level
                )[:2]
                matched_path = next((p for p, _ in candidates if p in parsed), None)
                if matched_path is None:
                    if candidates:
                        missing_star_targets.append(candidates[0][0])
                    continue
                referenced_paths.add(matched_path)
                target_info = parsed[matched_path]
                if target_info.dunder_all is not None:
                    exported_here = start_name in target_info.dunder_all
                else:
                    exported_here = not start_name.startswith("_") and (
                        start_name in target_info.local_defs
                        or start_name in target_info.relative_imports
                        or start_name in target_info.local_aliases
                        or start_name in target_info.local_values
                    )
                if exported_here:
                    return _resolve_chain(
                        matched_path,
                        start_name,
                        depth=depth + 1,
                        visited=chain,
                    )
            if missing_star_targets:
                referenced_paths.update(missing_star_targets)
                missing_preview = ", ".join(missing_star_targets[:3])
                return (
                    None,
                    None,
                    [f"{p}:{n}" for p, n in chain],
                    f"star-imported module(s) not in snapshot: {missing_preview}",
                )

        if start_name in info.local_values:
            return None, None, [f"{p}:{n}" for p, n in chain], "non-callable constant/attribute"

        return None, None, [f"{p}:{n}" for p, n in chain], "definition not found statically"

    # Process public __init__.py files first, then other public-path modules.
    public_paths = [p for p in sorted(parsed) if is_public_python_module_path(p)]
    init_paths = [p for p in public_paths if p.endswith("/__init__.py") or p == "__init__.py"]
    other_public_paths = [p for p in public_paths if p not in init_paths]

    for path in [*init_paths, *other_public_paths]:
        info = parsed[path]
        mod_qual = module_qualname(path)

        if info.dunder_all_dynamic:
            coverage_notes.append(
                f"Dynamic __all__ in '{path}' cannot be fully resolved statically."
            )
        if info.star_imports:
            coverage_notes.append(
                f"Star import in '{path}' may export additional symbols not statically resolved."
            )

        if info.dunder_all is not None:
            export_names = list(dict.fromkeys(info.dunder_all))
        else:
            candidate_names = sorted(
                info.local_defs | set(info.relative_imports) | set(info.local_aliases)
            )
            export_names = [n for n in candidate_names if not n.startswith("_")]

        for name in export_names:
            pub_name = f"{mod_qual}.{name}" if mod_qual else name
            if pub_name in symbols:
                continue
            def_path, def_sym, chain, reason = _resolve_chain(path, name)
            if def_path is not None and def_sym is not None:
                referenced_paths.add(def_path)
                symbols[pub_name] = ExportedSymbol(
                    public_name=pub_name,
                    export_path=path,
                    exported_as=name,
                    defining_path=def_path,
                    defining_symbol=def_sym,
                    chain=chain,
                )
            elif reason != "submodule export":
                unresolved.append(f"{pub_name} ({reason})")
                if reason and ("not in snapshot" in reason or "not available" in reason):
                    unresolved_names.append(pub_name)

    if unresolved:
        preview = ", ".join(unresolved[:8])
        extra = f" (+{len(unresolved) - 8} more)" if len(unresolved) > 8 else ""
        coverage_notes.append(f"Unresolved public exports ({len(unresolved)}): {preview}{extra}.")

    return PublicSymbolMap(
        symbols=symbols,
        referenced_paths=sorted(referenced_paths),
        unresolved=unresolved,
        unresolved_names=unresolved_names,
        syntax_error_paths=syntax_error_paths,
        coverage_notes=coverage_notes,
    )
