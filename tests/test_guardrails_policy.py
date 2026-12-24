import pytest
from pydantic import ValidationError

from app.agent.gateway import InProcessToolGateway
from app.db.repository import InMemoryIngestionStore
from app.guardrails.policy import (
    ALLOWED_FETCH_HOSTS,
    ALLOWED_READ_ONLY_TOOLS,
    DEFAULT_POLICY,
    PermissionPolicy,
    PolicyViolationError,
)
from app.mcp_server.data_source import EvidenceDataSource
from app.mcp_server.server import MCPServerContext


def test_policy_allows_only_read_only_operations_and_http_verbs() -> None:
    assert DEFAULT_POLICY.read_only is True
    assert DEFAULT_POLICY.allowed_fetch_hosts == frozenset({"pypi.org", "api.github.com"})
    assert DEFAULT_POLICY.allowed_fetch_hosts == ALLOWED_FETCH_HOSTS

    for op in ("read", "get", "head", "list", "search", "resolve", "compare", "analyze"):
        assert DEFAULT_POLICY.check_operation(op) == op

    for op in ("write", "post", "put", "patch", "delete", "create", "update", "exec", "open_pr"):
        with pytest.raises(PolicyViolationError) as exc_info:
            DEFAULT_POLICY.check_operation(op)
        assert exc_info.value.code == "not_allowed"

    assert DEFAULT_POLICY.check_http_request("GET", "https://pypi.org/pypi/httpx/json").startswith(
        "https://pypi.org"
    )
    assert DEFAULT_POLICY.check_http_request(
        "HEAD", "https://api.github.com/repos/encode/httpx"
    ).startswith("https://api.github.com")

    for verb in ("POST", "PUT", "PATCH", "DELETE"):
        with pytest.raises(PolicyViolationError) as exc_info:
            DEFAULT_POLICY.check_http_request(verb, "https://api.github.com/repos/encode/httpx")
        assert exc_info.value.code == "not_allowed"


def test_policy_host_allowlist_blocks_ssrf_and_bypass_attempts() -> None:
    allowed_urls = [
        "https://pypi.org/pypi/httpx/json",
        "https://pypi.org:443/pypi/httpx/0.28.0/json",
        "https://api.github.com/repos/encode/httpx/releases",
        "https://API.GITHUB.COM/search/issues?q=repo:encode/httpx",
    ]
    for url in allowed_urls:
        assert DEFAULT_POLICY.check_url(url) == url

    blocked_urls = [
        "http://pypi.org/pypi/httpx/json",
        "http://api.github.com/repos/encode/httpx",
        "file:///etc/passwd",
        "gopher://127.0.0.1:6379/_INFO",
        "https://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1/admin",
        "https://[::1]/internal",
        "https://localhost/secret",
        "https://evil.example.com/pypi/httpx/json",
        "https://api.github.com.evil.com/repos/encode/httpx",
        "https://api.github.com@evil.com/repos/encode/httpx",
        "https://user:pass@pypi.org/pypi/httpx/json",
        "https://pypi.org:8443/pypi/httpx/json",
        "https://raw.githubusercontent.com/encode/httpx/main/README.md",
        "https://github.com/encode/httpx",
        "https://pypi.org/pypi/httpx/json\nHost: evil.com",
        "https://pypi.org\\@evil.com/x",
    ]
    for url in blocked_urls:
        with pytest.raises(PolicyViolationError) as exc_info:
            DEFAULT_POLICY.check_url(url)
        assert exc_info.value.code == "not_allowed", f"Expected not_allowed for {url!r}"

    # Callers may narrow the allowlist, never widen it.
    with pytest.raises(PolicyViolationError):
        DEFAULT_POLICY.check_url(
            "https://evil.example.com/x",
            allowed_hosts=frozenset({"evil.example.com"}),
        )
    with pytest.raises(PolicyViolationError):
        DEFAULT_POLICY.check_url(
            "https://pypi.org/pypi/httpx/json",
            allowed_hosts=frozenset({"api.github.com"}),
        )


def test_policy_validates_package_names_and_repo_references() -> None:
    assert DEFAULT_POLICY.validate_package_name("httpx") == "httpx"
    assert DEFAULT_POLICY.validate_package_name("typing-extensions") == "typing-extensions"

    for bad_pkg in [
        "",
        "http://169.254.169.254/latest/meta-data/",
        "https://evil.com/pkg",
        "../etc/passwd",
        "pkg/subpath",
        "pkg?foo=bar",
        "pkg#frag",
        "pkg@evil.com",
    ]:
        with pytest.raises(PolicyViolationError) as exc_info:
            DEFAULT_POLICY.validate_package_name(bad_pkg)
        assert exc_info.value.code == "invalid_input"

    assert DEFAULT_POLICY.validate_repo_reference("encode/httpx") == ("encode", "httpx")
    assert DEFAULT_POLICY.validate_repo_reference("https://github.com/encode/httpx.git") == (
        "encode",
        "httpx",
    )

    for bad_repo in [
        "http://169.254.169.254/a/b",
        "https://evil.example.com/org/repo",
        "https://github.com@evil.com/org/repo",
        "file:///etc/passwd",
        "https://github.com:8443/encode/httpx",
        "../../etc/passwd",
        "sponsors/octocat",
    ]:
        with pytest.raises(PolicyViolationError):
            DEFAULT_POLICY.validate_repo_reference(bad_repo)


@pytest.mark.asyncio
async def test_policy_blocks_write_and_unlisted_tools_in_gateway() -> None:
    for tool in ALLOWED_READ_ONLY_TOOLS:
        assert DEFAULT_POLICY.check_tool_call(tool) == tool

    for bad_tool in ("write_file", "create_pr", "delete_branch", "exec_shell", "unknown_tool"):
        with pytest.raises(PolicyViolationError) as exc_info:
            DEFAULT_POLICY.check_tool_call(bad_tool)
        assert exc_info.value.code == "not_allowed"

    # Gateway rejects write/unlisted tool calls with structured not_allowed error.
    ds = EvidenceDataSource(mode="db", ingestion_store=InMemoryIngestionStore())
    gw = InProcessToolGateway(MCPServerContext(data_source=ds))
    res = await gw.call("write_file", {"path": "x.py"})
    assert res.ok is False
    assert res.error is not None
    assert res.error.code == "not_allowed"

    # Policy model itself is immutable (frozen).
    policy = PermissionPolicy()
    with pytest.raises(ValidationError):
        policy.read_only = False  # type: ignore[misc]
