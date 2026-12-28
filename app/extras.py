"""Lazy optional-dependency loader with actionable install hints."""

from __future__ import annotations

import importlib
from types import ModuleType
from typing import Any


class MissingExtraError(ImportError):
    """Raised when a feature requires an uninstalled optional dependency extra."""

    def __init__(
        self,
        extra: str,
        *,
        feature: str,
        missing: str | None = None,
    ) -> None:
        self.extra = extra
        self.feature = feature
        self.missing = missing
        super().__init__(missing_extra_message(extra, feature=feature, missing=missing))


def missing_extra_message(
    extra: str,
    *,
    feature: str,
    missing: str | None = None,
) -> str:
    detail = f" (missing '{missing}')" if missing else ""
    return (
        f"{feature} requires the '{extra}' optional extra{detail}. "
        f'Install from a source checkout with: pip install ".[{extra}]" '
        f"(or uv sync --extra {extra}); once published to PyPI (not yet published): "
        f'pip install "repo-analyst[{extra}]".'
    )


def _matches_module(missing_name: str | None, expected_roots: tuple[str, ...]) -> bool:
    if not missing_name:
        return True
    root = missing_name.split(".", 1)[0]
    return root in expected_roots


def require_extra(
    module_name: str,
    extra: str,
    *,
    feature: str,
    expected_missing_roots: tuple[str, ...] | None = None,
) -> ModuleType:
    """Import module_name or raise MissingExtraError naming the extra to install."""
    roots = expected_missing_roots or (module_name.split(".", 1)[0],)
    try:
        return importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if _matches_module(exc.name, roots):
            raise MissingExtraError(
                extra, feature=feature, missing=exc.name or module_name
            ) from exc
        raise


def require_psycopg(feature: str) -> tuple[Any, Any, Any, Any]:
    """Lazily load psycopg, sql, dict_row, and Jsonb or raise MissingExtraError('db')."""
    psycopg_mod = require_extra("psycopg", "db", feature=feature)
    sql_mod = require_extra("psycopg.sql", "db", feature=feature)
    rows_mod = require_extra("psycopg.rows", "db", feature=feature)
    json_mod = require_extra("psycopg.types.json", "db", feature=feature)
    return psycopg_mod, sql_mod, rows_mod.dict_row, json_mod.Jsonb


def is_psycopg_operational_error(exc: BaseException) -> bool:
    """Return True if exc is psycopg.OperationalError without importing psycopg."""
    return type(exc).__name__ == "OperationalError" and type(exc).__module__.startswith("psycopg")
