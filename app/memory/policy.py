import re
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from packaging.utils import canonicalize_name
from pydantic import BaseModel, Field

MemoryScope = Literal["long_term", "session"]

DEFAULT_REPO_CACHE_TTL_DAYS = 30
MAX_SESSION_PINNED_PACKAGES = 500
_ALLOWED_LONG_TERM_SOURCES = frozenset({"project_urls", "home_page"})
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_SAFE_PY_VER_RE = re.compile(r"^[0-9A-Za-z.<>=!~,*,\s-]{1,32}$")
_SAFE_PIN_VAL_RE = re.compile(r"^[0-9A-Za-z._+<>=!~,*,\-\s]{1,64}$")
_SECRET_PATTERNS = (
    "sk-",
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "github_pat_",
    "-----begin ",
    "bearer ",
)
_SOURCE_CODE_MARKERS = ("def ", "class ", "import ", "from ", "return ", "\n", "\r")


class MemoryWriteError(ValueError):
    """Raised when a memory write violates the long-term or session write policy."""


class PackageRepoCacheEntry(BaseModel):
    """Long-term memory entry: verified PyPI package -> GitHub repository mapping only."""

    package: str
    repo_owner: str
    repo_name: str
    repo_url: str
    source: str
    last_verified_at: datetime
    expires_at: datetime
    unverified_context: Literal[True] = True
    citable_as_evidence: Literal[False] = False

    def is_expired(self, *, now: datetime | None = None) -> bool:
        ref = now or datetime.now(UTC)
        exp = self.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=UTC)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=UTC)
        return ref >= exp


class SessionProjectProfile(BaseModel):
    """Short-term per-session profile (cleared at session end): Python version & pinned pkgs."""

    session_id: str
    python_version: str | None = None
    pinned_packages: dict[str, str] = Field(default_factory=dict)
    unverified_context: Literal[True] = True
    citable_as_evidence: Literal[False] = False


class MemoryContext(BaseModel):
    """Wrapper ensuring all memory reads are explicitly marked unverified and non-citable."""

    scope: MemoryScope
    unverified_context: Literal[True] = True
    citable_as_evidence: Literal[False] = False
    label: str = "unverified context (never cite as evidence)"
    repo_cache: PackageRepoCacheEntry | None = None
    session_profile: SessionProjectProfile | None = None


def _contains_forbidden_text(value: str) -> str | None:
    lower = value.lower()
    for pat in _SECRET_PATTERNS:
        if pat in lower:
            return f"secret-like token pattern ({pat!r})"
    for marker in _SOURCE_CODE_MARKERS:
        if marker in value:
            return "source-code or multiline text"
    return None


def validate_long_term_write(entry: Any) -> PackageRepoCacheEntry:
    """Enforce that long-term memory stores ONLY verified package-to-repo mappings."""
    if not isinstance(entry, PackageRepoCacheEntry):
        raise MemoryWriteError(
            "Long-term memory accepts only PackageRepoCacheEntry; "
            "session profiles, user source code, findings, verdicts, and secrets are forbidden."
        )

    pkg = canonicalize_name(entry.package.strip())
    if not pkg or _contains_forbidden_text(entry.package):
        raise MemoryWriteError("Invalid package name for long-term repo cache.")

    owner = entry.repo_owner.strip()
    name = entry.repo_name.strip()
    if not (_SAFE_SEGMENT_RE.match(owner) and _SAFE_SEGMENT_RE.match(name)):
        raise MemoryWriteError("Invalid GitHub repository owner/name for long-term repo cache.")

    expected_url = f"https://github.com/{owner}/{name}"
    if entry.repo_url.strip().rstrip("/") != expected_url:
        raise MemoryWriteError(
            f"Long-term repo cache URL must match canonical GitHub URL {expected_url!r}."
        )

    if entry.source not in _ALLOWED_LONG_TERM_SOURCES:
        raise MemoryWriteError(
            f"Long-term repo cache requires a verified PyPI source "
            f"({sorted(_ALLOWED_LONG_TERM_SOURCES)}), got {entry.source!r}."
        )

    verified = entry.last_verified_at
    expires = entry.expires_at
    if verified.tzinfo is None:
        verified = verified.replace(tzinfo=UTC)
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    if expires <= verified:
        raise MemoryWriteError("expires_at must be strictly later than last_verified_at.")

    return PackageRepoCacheEntry(
        package=pkg,
        repo_owner=owner,
        repo_name=name,
        repo_url=expected_url,
        source=entry.source,
        last_verified_at=verified,
        expires_at=expires,
    )


def validate_session_write(profile: Any) -> SessionProjectProfile:
    """Enforce that session memory stores ONLY Python version and pinned package versions."""
    if not isinstance(profile, SessionProjectProfile):
        raise MemoryWriteError(
            "Session memory accepts only SessionProjectProfile; "
            "user source code, secrets, and arbitrary payloads are forbidden."
        )

    session_id = profile.session_id.strip()
    if not session_id or len(session_id) > 128 or _contains_forbidden_text(session_id):
        raise MemoryWriteError("Invalid session_id for session project profile.")

    py_ver: str | None = None
    if profile.python_version is not None:
        py_clean = profile.python_version.strip()
        if py_clean:
            reason = _contains_forbidden_text(py_clean)
            if reason or not _SAFE_PY_VER_RE.match(py_clean):
                raise MemoryWriteError(
                    f"Invalid python_version in session profile ({reason or 'bad format'})."
                )
            py_ver = py_clean

    if len(profile.pinned_packages) > MAX_SESSION_PINNED_PACKAGES:
        raise MemoryWriteError(
            f"Session profile exceeds max {MAX_SESSION_PINNED_PACKAGES} pinned packages."
        )

    cleaned_pins: dict[str, str] = {}
    for raw_pkg, raw_spec in profile.pinned_packages.items():
        if not isinstance(raw_pkg, str) or not isinstance(raw_spec, str):
            raise MemoryWriteError("Pinned package names and versions must be strings.")
        pkg_reason = _contains_forbidden_text(raw_pkg)
        spec_reason = _contains_forbidden_text(raw_spec)
        if pkg_reason or spec_reason:
            raise MemoryWriteError(
                f"Forbidden content in session profile ({pkg_reason or spec_reason})."
            )
        pkg_clean = canonicalize_name(raw_pkg.strip())
        spec_clean = raw_spec.strip()
        if not pkg_clean or not spec_clean or not _SAFE_PIN_VAL_RE.match(spec_clean):
            raise MemoryWriteError(
                f"Invalid pinned package entry {raw_pkg!r}: {raw_spec!r} in session profile."
            )
        cleaned_pins[pkg_clean] = spec_clean

    return SessionProjectProfile(
        session_id=session_id,
        python_version=py_ver,
        pinned_packages=cleaned_pins,
    )


def make_repo_cache_entry(
    *,
    package: str,
    repo_owner: str,
    repo_name: str,
    source: str,
    ttl_days: int = DEFAULT_REPO_CACHE_TTL_DAYS,
    now: datetime | None = None,
) -> PackageRepoCacheEntry:
    verified_at = now or datetime.now(UTC)
    if verified_at.tzinfo is None:
        verified_at = verified_at.replace(tzinfo=UTC)
    if ttl_days < 1:
        raise MemoryWriteError("ttl_days must be >= 1.")
    return validate_long_term_write(
        PackageRepoCacheEntry(
            package=package,
            repo_owner=repo_owner,
            repo_name=repo_name,
            repo_url=f"https://github.com/{repo_owner.strip()}/{repo_name.strip()}",
            source=source,
            last_verified_at=verified_at,
            expires_at=verified_at + timedelta(days=ttl_days),
        )
    )
