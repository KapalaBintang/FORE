import ast
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

from app.agent.evidence_store import StoredEvidence
from app.ingestion.models import CompareResult, SnapshotFileContent
from app.ingestion.snapshot import is_public_python_module_path
from app.mcp_server.models import make_evidence_id, make_snippet
from app.report.schema import Confidence, Finding, FindingCategory, Severity
from app.retrieval.urls import normalize_url
from app.signals.models import SignalBatch

ParamKind = Literal["posonly", "positional_or_keyword", "vararg", "kwonly", "varkw"]


class APIDiffLimits(BaseModel):
    max_files: int = Field(default=25, ge=1)
    max_bytes_per_file: int = Field(default=65_536, ge=1024)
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


@dataclass(slots=True)
class ClassSpec:
    name: str
    methods: dict[str, FuncSpec] = field(default_factory=dict)


@dataclass(slots=True)
class ModuleAPI:
    functions: dict[str, FuncSpec] = field(default_factory=dict)
    classes: dict[str, ClassSpec] = field(default_factory=dict)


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
    )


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

    return changes


def diff_public_api(
    file_contents: Sequence[SnapshotFileContent],
    *,
    version_window: str,
    compare_result: CompareResult | None = None,
    limits: APIDiffLimits | None = None,
) -> SignalBatch:
    """Deterministically diff public Python APIs across changed .py files using ast."""
    resolved_limits = limits or APIDiffLimits()
    compare_url = normalize_url(compare_result.url) if compare_result is not None else ""

    changed_public_paths: set[str] | None = None
    if compare_result is not None:
        changed_public_paths = {
            f.filename.strip().strip("/").replace("\\", "/")
            for f in compare_result.files
            if is_public_python_module_path(f.filename)
        }

    by_path: dict[str, SnapshotFileContent] = {}
    for fc in file_contents:
        norm_p = fc.path.strip().strip("/").replace("\\", "/")
        if not is_public_python_module_path(norm_p):
            continue
        if changed_public_paths is not None and norm_p not in changed_public_paths:
            continue
        by_path[norm_p] = fc

    coverage_notes: list[str] = []
    truncated = False
    complete = True

    if changed_public_paths is not None and changed_public_paths:
        missing_paths = sorted(changed_public_paths - set(by_path))
        if missing_paths:
            complete = False
            coverage_notes.append(
                f"API diff missing file contents for {len(missing_paths)}/"
                f"{len(changed_public_paths)} changed public .py file(s)."
            )
    elif not by_path and compare_result is None:
        return SignalBatch(
            coverage_notes=["API diff skipped: no compare result or changed .py file contents."],
            complete=False,
        )

    findings: list[Finding] = []
    evidence: list[StoredEvidence] = []
    files_processed = 0
    bytes_processed = 0
    symbols_checked = 0
    finding_idx = 1

    def _add_finding(
        *,
        category: FindingCategory,
        severity: Severity,
        confidence: Confidence,
        key: str,
        symbol: str,
        description: str,
        url: str,
    ) -> None:
        nonlocal finding_idx
        norm_url = normalize_url(url) or compare_url or "https://github.com"
        ev_id = make_evidence_id(f"signal:{key}", norm_url, version_window)
        ev = StoredEvidence(
            evidence_id=ev_id,
            source_group="signals",
            source_type="signal",
            url=norm_url,
            title=f"AST API diff: {symbol}",
            snippet=make_snippet(description),
            full_text=description,
            untrusted=False,
            metadata={"signal_key": key},
        )
        evidence.append(ev)
        findings.append(
            Finding(
                id=f"SIG-API-{finding_idx:03d}",
                category=category,
                severity=severity,
                description=description,
                affected_symbols=[symbol],
                evidence=[ev.url],
                evidence_ids=[ev.evidence_id],
                confidence=confidence,
                deterministic=True,
            )
        )
        finding_idx += 1

    for path in sorted(by_path):
        fc = by_path[path]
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

        # File added only in to_tag -> new symbols only, no breaking removals.
        if fc.from_content is None:
            continue

        try:
            old_api = extract_module_api(fc.from_content)
        except SyntaxError:
            complete = False
            coverage_notes.append(f"API diff skipped '{path}' (from_tag): SyntaxError.")
            continue

        if fc.to_content is None:
            new_api = ModuleAPI()
        else:
            try:
                new_api = extract_module_api(fc.to_content)
            except SyntaxError:
                complete = False
                coverage_notes.append(f"API diff skipped '{path}' (to_tag): SyntaxError.")
                continue

        mod_name = _module_qualname(path)
        ev_url = fc.to_url or fc.from_url or compare_url

        # Compare module-level public functions.
        for fn_name in sorted(old_api.functions):
            if symbols_checked >= resolved_limits.max_symbols:
                truncated = True
                complete = False
                coverage_notes.append(
                    f"API diff truncated at max_symbols={resolved_limits.max_symbols}."
                )
                break
            symbols_checked += 1
            qual = f"{mod_name}.{fn_name}"
            if fn_name not in new_api.functions:
                _add_finding(
                    category="api_removed",
                    severity="high",
                    confidence="high",
                    key=f"func_removed:{qual}",
                    symbol=qual,
                    description=f"Removed public function `{qual}`.",
                    url=ev_url,
                )
                continue
            for cat, sev, conf, key, desc in _diff_func_signatures(
                qual, old_api.functions[fn_name], new_api.functions[fn_name]
            ):
                _add_finding(
                    category=cat,
                    severity=sev,
                    confidence=conf,
                    key=key,
                    symbol=qual,
                    description=desc,
                    url=ev_url,
                )

        # Compare public classes and their public methods (+ __init__).
        for cls_name in sorted(old_api.classes):
            if symbols_checked >= resolved_limits.max_symbols:
                truncated = True
                complete = False
                coverage_notes.append(
                    f"API diff truncated at max_symbols={resolved_limits.max_symbols}."
                )
                break
            symbols_checked += 1
            cls_qual = f"{mod_name}.{cls_name}"
            if cls_name not in new_api.classes:
                _add_finding(
                    category="api_removed",
                    severity="high",
                    confidence="high",
                    key=f"class_removed:{cls_qual}",
                    symbol=cls_qual,
                    description=f"Removed public class `{cls_qual}`.",
                    url=ev_url,
                )
                continue

            old_cls = old_api.classes[cls_name]
            new_cls = new_api.classes[cls_name]
            for meth_name in sorted(old_cls.methods):
                if symbols_checked >= resolved_limits.max_symbols:
                    truncated = True
                    complete = False
                    coverage_notes.append(
                        f"API diff truncated at max_symbols={resolved_limits.max_symbols}."
                    )
                    break
                symbols_checked += 1
                meth_qual = f"{cls_qual}.{meth_name}"
                if meth_name not in new_cls.methods:
                    _add_finding(
                        category="api_removed",
                        severity="high",
                        confidence="high",
                        key=f"method_removed:{meth_qual}",
                        symbol=meth_qual,
                        description=f"Removed public method `{meth_qual}`.",
                        url=ev_url,
                    )
                    continue
                for cat, sev, conf, key, desc in _diff_func_signatures(
                    meth_qual, old_cls.methods[meth_name], new_cls.methods[meth_name]
                ):
                    _add_finding(
                        category=cat,
                        severity=sev,
                        confidence=conf,
                        key=key,
                        symbol=meth_qual,
                        description=desc,
                        url=ev_url,
                    )

    return SignalBatch(
        findings=findings,
        evidence=evidence,
        coverage_notes=coverage_notes,
        truncated=truncated,
        complete=complete,
    )
