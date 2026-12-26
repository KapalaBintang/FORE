import ipaddress
import re
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict

PolicyErrorCode = Literal["not_allowed", "invalid_input"]

ALLOWED_FETCH_HOSTS: frozenset[str] = frozenset({"pypi.org", "api.github.com"})
ALLOWED_HTTP_METHODS: frozenset[str] = frozenset({"GET", "HEAD"})
ALLOWED_REPO_HOSTS: frozenset[str] = frozenset({"github.com", "www.github.com"})
ALLOWED_READ_OPERATIONS: frozenset[str] = frozenset(
    {"read", "get", "head", "list", "search", "resolve", "compare", "analyze", "inspect", "verify"}
)
ALLOWED_READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "resolve_package",
        "list_releases",
        "get_changelog_section",
        "compare_versions",
        "search_prs",
        "search_issues",
        "search_code_context",
        "get_file_at_tag",
        "get_upgrade_signals",
        "get_evidence_bundle",
        "scan_impact",
    }
)
_WRITE_TOOL_PREFIXES: tuple[str, ...] = (
    "write_",
    "create_",
    "update_",
    "delete_",
    "remove_",
    "put_",
    "post_",
    "patch_",
    "modify_",
    "edit_",
    "exec_",
    "run_",
    "shell_",
    "open_pr",
    "push_",
    "commit_",
)
_RESERVED_GITHUB_OWNERS: frozenset[str] = frozenset(
    {
        "about",
        "apps",
        "collections",
        "enterprise",
        "explore",
        "features",
        "issues",
        "login",
        "marketplace",
        "notifications",
        "orgs",
        "pricing",
        "pulls",
        "search",
        "security",
        "settings",
        "sponsors",
        "topics",
        "trending",
    }
)

_PACKAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x1f\x7f\s]")


class PolicyViolationError(PermissionError):
    """Raised when a request violates the central read-only or host-allowlist policy."""

    def __init__(
        self,
        code: PolicyErrorCode,
        detail: str,
        *,
        hint: str = "",
    ) -> None:
        super().__init__(detail)
        self.code: PolicyErrorCode = code
        self.detail = detail
        self.hint = hint


def _is_ip_literal(host: str) -> bool:
    stripped = host.strip("[]")
    try:
        ipaddress.ip_address(stripped)
    except ValueError:
        return False
    return True


class PermissionPolicy(BaseModel):
    """Central read-only permission policy and outbound host allowlist."""

    model_config = ConfigDict(frozen=True)

    read_only: bool = True
    allowed_fetch_hosts: frozenset[str] = ALLOWED_FETCH_HOSTS
    allowed_http_methods: frozenset[str] = ALLOWED_HTTP_METHODS
    allowed_repo_hosts: frozenset[str] = ALLOWED_REPO_HOSTS
    allowed_tool_names: frozenset[str] = ALLOWED_READ_ONLY_TOOLS

    def check_operation(self, operation: str) -> str:
        normalized = operation.strip().lower()
        if not normalized:
            raise PolicyViolationError("not_allowed", "Operation must not be empty.")
        if self.read_only and normalized not in ALLOWED_READ_OPERATIONS:
            raise PolicyViolationError(
                "not_allowed",
                f"Operation {operation!r} is forbidden by the read-only permission policy.",
                hint="Only read-only inspection and analysis operations are permitted.",
            )
        return normalized

    def check_tool_call(
        self,
        tool_name: str,
        *,
        allow_custom_read_only: bool = False,
    ) -> str:
        cleaned = tool_name.strip()
        if not cleaned:
            raise PolicyViolationError("invalid_input", "Tool name must not be empty.")
        lowered = cleaned.lower()
        if self.read_only and lowered.startswith(_WRITE_TOOL_PREFIXES):
            raise PolicyViolationError(
                "not_allowed",
                f"Write/mutating tool {cleaned!r} is blocked by the read-only policy.",
                hint="Only read-only evidence tools are permitted.",
            )
        if not allow_custom_read_only and cleaned not in self.allowed_tool_names:
            raise PolicyViolationError(
                "not_allowed",
                f"Tool {cleaned!r} is not on the read-only tool allowlist.",
                hint=f"Allowed tools: {', '.join(sorted(self.allowed_tool_names))}.",
            )
        return cleaned

    def check_http_request(
        self,
        method: str,
        url: str,
        *,
        allowed_hosts: frozenset[str] | None = None,
    ) -> str:
        verb = method.strip().upper()
        if self.read_only and verb not in self.allowed_http_methods:
            raise PolicyViolationError(
                "not_allowed",
                f"HTTP method {verb!r} is forbidden by the read-only policy.",
                hint=f"Only {', '.join(sorted(self.allowed_http_methods))} requests are allowed.",
            )

        cleaned = url.strip()
        if not cleaned or _CONTROL_OR_SPACE_RE.search(cleaned) or "\\" in cleaned:
            raise PolicyViolationError(
                "not_allowed",
                "Malformed URL rejected by host allowlist policy.",
                hint="Provide a well-formed HTTPS URL on an allowlisted host.",
            )

        hosts_hint = (
            f"Only HTTPS requests to {', '.join(sorted(self.allowed_fetch_hosts))} are permitted."
        )
        parsed = urlparse(cleaned)
        if parsed.scheme.lower() != "https":
            raise PolicyViolationError(
                "not_allowed",
                f"Scheme {parsed.scheme or '<empty>'!r} is not allowed; only HTTPS is permitted.",
                hint=hosts_hint,
            )

        if parsed.username is not None or parsed.password is not None:
            raise PolicyViolationError(
                "not_allowed",
                "Embedded credentials in URLs are forbidden.",
                hint="Pass authentication via headers, never embedded in the URL.",
            )

        try:
            port = parsed.port
        except ValueError as exc:
            raise PolicyViolationError("not_allowed", "Invalid port in URL.") from exc
        if port is not None and port != 443:
            raise PolicyViolationError(
                "not_allowed",
                f"Non-standard port {port} is not allowed by host allowlist policy.",
            )

        host = (parsed.hostname or "").lower().rstrip(".")
        if not host or _is_ip_literal(host):
            raise PolicyViolationError(
                "not_allowed",
                f"Host {host or '<empty>'!r} is not on the read-only allowlist.",
                hint=hosts_hint,
            )

        # Callers may only narrow the central allowlist, never widen it.
        effective_hosts = (
            self.allowed_fetch_hosts & allowed_hosts
            if allowed_hosts is not None
            else self.allowed_fetch_hosts
        )
        if host not in effective_hosts:
            raise PolicyViolationError(
                "not_allowed",
                f"Host {host!r} is not on the read-only allowlist.",
                hint=f"Only HTTPS requests to {', '.join(sorted(effective_hosts))} are permitted.",
            )
        return cleaned

    def check_url(
        self,
        url: str,
        *,
        allowed_hosts: frozenset[str] | None = None,
    ) -> str:
        return self.check_http_request("GET", url, allowed_hosts=allowed_hosts)

    def validate_package_name(self, package: str) -> str:
        cleaned = package.strip()
        if not cleaned:
            raise PolicyViolationError("invalid_input", "package name must not be empty.")
        if (
            "://" in cleaned
            or "\\" in cleaned
            or ".." in cleaned
            or "/" in cleaned
            or "@" in cleaned
            or "?" in cleaned
            or "#" in cleaned
            or _CONTROL_OR_SPACE_RE.search(cleaned)
            or not _PACKAGE_RE.match(cleaned)
        ):
            raise PolicyViolationError(
                "invalid_input",
                f"Invalid PyPI package name: {cleaned!r}.",
                hint="Pass a bare PyPI package name such as 'httpx' or 'pydantic'.",
            )
        return cleaned

    def validate_repo_reference(
        self,
        repo: str,
        *,
        allow_github_url: bool = True,
    ) -> tuple[str, str]:
        cleaned = repo.strip()
        if not cleaned:
            raise PolicyViolationError("invalid_input", "repository reference must not be empty.")
        if (
            "\\" in cleaned
            or ".." in cleaned
            or "?" in cleaned
            or "#" in cleaned
            or "@" in cleaned
            or _CONTROL_OR_SPACE_RE.search(cleaned)
        ):
            raise PolicyViolationError(
                "invalid_input",
                f"Invalid repository reference {cleaned!r}.",
                hint="Provide a bare 'owner/repo' slug on github.com.",
            )

        if "://" in cleaned:
            if not allow_github_url:
                raise PolicyViolationError(
                    "invalid_input",
                    f"Invalid repository slug {cleaned!r}: full URLs are not allowed here.",
                    hint="Provide a bare 'owner/repo' slug, not a full URL.",
                )
            parsed = urlparse(cleaned)
            if parsed.scheme.lower() != "https":
                raise PolicyViolationError(
                    "not_allowed",
                    f"Non-HTTPS repository URL {cleaned!r} is rejected by policy.",
                    hint="Use 'owner/repo' or an HTTPS https://github.com/owner/repo URL.",
                )
            host = (parsed.hostname or "").lower().rstrip(".")
            if host not in self.allowed_repo_hosts or parsed.port not in (None, 443):
                raise PolicyViolationError(
                    "not_allowed",
                    (
                        f"Repository host {host or '<empty>'!r} is not allowed; "
                        "only github.com is supported."
                    ),
                    hint="Provide a public github.com 'owner/repo' reference.",
                )
            parts = [seg for seg in parsed.path.split("/") if seg]
            if len(parts) != 2:
                raise PolicyViolationError(
                    "invalid_input",
                    f"Invalid GitHub repository URL {cleaned!r}; expected https://github.com/owner/repo.",
                )
            owner, name = parts[0], parts[1].removesuffix(".git")
        else:
            parts = cleaned.split("/")
            if len(parts) != 2:
                raise PolicyViolationError(
                    "invalid_input",
                    f"Invalid repository slug {cleaned!r}; expected 'owner/name'.",
                    hint="Provide a bare 'owner/repo' slug.",
                )
            owner, name = parts[0], parts[1].removesuffix(".git")

        if (
            owner.lower() in _RESERVED_GITHUB_OWNERS
            or not _REPO_SEGMENT_RE.match(owner)
            or not _REPO_SEGMENT_RE.match(name)
        ):
            raise PolicyViolationError(
                "invalid_input",
                f"Invalid repository slug {cleaned!r}; expected 'owner/name'.",
            )
        return owner, name


DEFAULT_POLICY = PermissionPolicy()
