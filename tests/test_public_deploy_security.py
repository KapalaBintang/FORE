from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from app.api.gallery import StaticGallery
from app.api.jobs import BYOKCredentials, ReportJobManager, _run_signals_only_job
from app.api.limits import IPRateLimiter
from app.api.main import create_app
from app.api.schemas import CreateReportRequest
from app.api.security import extract_client_ip
from app.config import Settings
from app.quickcheck import QuickcheckResult
from app.report.schema import Coverage, Finding, UpgradeReport


def _dummy_request_obj(client_host: str | None, headers: dict[str, str]) -> Any:
    class _Client:
        def __init__(self, host: str) -> None:
            self.host = host

    class _Req:
        def __init__(self) -> None:
            self.client = _Client(client_host) if client_host is not None else None
            self.headers = {k.lower(): v for k, v in headers.items()}

    return _Req()


def test_extract_client_ip_ignores_spoofed_xff_and_reads_rightmost_untrusted_from_proxy() -> None:
    # 1. Default (no trusted proxies): ignore X-Forwarded-For completely.
    req_untrusted = _dummy_request_obj("198.51.100.9", {"x-forwarded-for": "1.2.3.4, 5.6.7.8"})
    assert extract_client_ip(req_untrusted, trusted_proxies=()) == "198.51.100.9"

    # 2. Trusted Docker reverse proxy (Caddy at 172.20.0.5) appends real client on the right:
    #    attacker sent X-Forwarded-For: 1.2.3.4 -> Caddy forwarded "1.2.3.4, 198.51.100.77".
    req_spoofed_behind_proxy = _dummy_request_obj(
        "172.20.0.5", {"x-forwarded-for": "1.2.3.4, 198.51.100.77"}
    )
    assert (
        extract_client_ip(req_spoofed_behind_proxy, trusted_proxies=("172.16.0.0/12", "127.0.0.1"))
        == "198.51.100.77"
    )

    # 3. Multi-hop trusted proxy chain skips trusted proxy IPs from the right.
    req_multi_hop = _dummy_request_obj(
        "172.20.0.5", {"x-forwarded-for": "1.2.3.4, 203.0.113.42, 172.20.0.2"}
    )
    assert extract_client_ip(req_multi_hop, trusted_proxies=("172.16.0.0/12",)) == "203.0.113.42"

    # 4. Untrusted peer cannot spoof X-Forwarded-For even when trusted_proxies is configured.
    assert extract_client_ip(req_untrusted, trusted_proxies=("172.16.0.0/12",)) == "198.51.100.9"


def test_untrusted_client_cannot_spoof_xff_to_bypass_rate_limit_or_https_check() -> None:
    async def _fast_runner(
        req: CreateReportRequest, _creds: BYOKCredentials, _emit: Any
    ) -> UpgradeReport:
        return UpgradeReport(
            package=req.package,
            from_version=req.from_version,
            to_version=req.to_version,
            mode="signals-only",
            verdict="unknown",
            summary="Signals-only check. Changelog, PR, and issue text were NOT analyzed.",
            coverage=Coverage(sources_found=["pypi_metadata"]),
        )

    settings = Settings(
        self_host=False,
        api_require_https=True,
        api_trusted_proxies=[],
        api_rate_limit_rpm=2,
        api_max_concurrent_jobs_per_ip=2,
        langfuse_enabled=False,
    )
    app = create_app(settings=settings, job_runner=_fast_runner, gallery=StaticGallery({}))

    with TestClient(app) as client:
        # Spoofed X-Forwarded-Proto: https MUST be rejected when peer is not a trusted proxy.
        r_proto = client.post(
            "/v1/reports",
            json={"package": "httpx", "from_version": "0.27.0", "to_version": "0.28.0"},
            headers={
                "X-Forwarded-Proto": "https",
                "X-LLM-Api-Key": "sk-user-key",
            },
        )
        assert r_proto.status_code == 400
        assert r_proto.json()["error"]["code"] == "https_required"

        # Rotating spoofed X-Forwarded-For MUST NOT bypass per-IP rate limit.
        codes = []
        for idx in range(3):
            resp = client.post(
                "/v1/reports",
                json={"package": "httpx", "from_version": "0.27.0", "to_version": "0.28.0"},
                headers={"X-Forwarded-For": f"203.0.113.{idx + 10}"},
            )
            codes.append(resp.status_code)
        assert codes == [202, 202, 429], f"Spoofed XFF bypassed rate limit: {codes}"


def test_request_body_over_max_bytes_rejected_with_413() -> None:
    settings = Settings(
        self_host=False,
        api_max_request_body_bytes=4096,
        langfuse_enabled=False,
    )
    app = create_app(settings=settings, gallery=StaticGallery({}))

    with TestClient(app) as client:
        oversized = {
            "package": "httpx",
            "from_version": "0.27.0",
            "to_version": "0.28.0",
            "requirements_text": "httpx==0.27.0\n" + ("# padding\n" * 600),
        }
        resp = client.post("/v1/reports", json=oversized)
        assert resp.status_code == 413
        assert resp.json()["error"]["code"] == "payload_too_large"


def test_signals_only_job_uses_bounded_quickcheck_and_never_uses_server_github_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []

    async def _fake_quickcheck(
        package: str,
        from_version: str,
        to_version: str,
        *,
        repo_override: str | None = None,
        github_token: str | None = None,
        limits: Any = None,
        python_versions: Any = None,
        **_kwargs: Any,
    ) -> QuickcheckResult:
        captured.append(
            {
                "package": package,
                "from_version": from_version,
                "to_version": to_version,
                "repo_override": repo_override,
                "github_token": github_token,
                "limits": limits,
                "python_versions": python_versions,
            }
        )
        rep = UpgradeReport(
            package=package,
            from_version=from_version,
            to_version=to_version,
            mode="signals-only",
            verdict="high",
            summary=(
                "Found 1 deterministic finding. Changelog, PR, and issue text were NOT analyzed."
            ),
            findings=[
                Finding(
                    id="SIG-API-001",
                    category="signature_changed",
                    severity="high",
                    description="Removed parameter `proxies`.",
                    affected_symbols=["httpx.Client.__init__"],
                    evidence=["https://github.com/encode/httpx/compare/0.27.0...0.28.0"],
                    deterministic=True,
                )
            ],
            not_found=["Changelog, PR, and issue text were NOT analyzed."],
            coverage=Coverage(sources_found=["pypi_metadata", "compare"]),
        )
        return QuickcheckResult(
            report=rep,
            pypi_requests=2,
            github_requests=5,
            total_requests=7,
            ast_diff_complete=True,
        )

    import app.api.jobs as jobs_mod

    monkeypatch.setattr(jobs_mod, "run_quickcheck", _fake_quickcheck)

    settings = Settings(
        self_host=False,
        github_token="ghp_server_secret_must_never_be_used_in_hosted_mode",
        api_signals_max_github_requests_anon=15,
        api_signals_max_github_requests_with_token=60,
        langfuse_enabled=False,
    )
    req = CreateReportRequest(package="httpx", from_version="0.27.0", to_version="0.28.0")
    events: list[Any] = []

    # 1. Anonymous public request -> MUST NOT use server GITHUB_TOKEN and MUST enforce anon cap.
    report_anon = asyncio.run(
        _run_signals_only_job(req, BYOKCredentials(), settings, events.append)
    )
    assert report_anon.mode == "signals-only"
    assert report_anon.verdict == "high"
    assert len(captured) == 1
    assert captured[0]["github_token"] is None
    assert captured[0]["limits"].max_github_requests == 15

    # 2. User-supplied X-GitHub-Token -> uses user token and with-token cap.
    asyncio.run(
        _run_signals_only_job(
            req,
            BYOKCredentials(github_token="ghp_user_provided_token"),
            settings,
            events.append,
        )
    )
    assert len(captured) == 2
    assert captured[1]["github_token"] == "ghp_user_provided_token"
    assert captured[1]["limits"].max_github_requests == 60


def test_job_ttl_pruning_and_rate_limiter_stale_ip_eviction() -> None:
    # 1. Job TTL pruning removes expired completed jobs.
    settings = Settings(
        api_job_ttl_seconds=60.0,
        api_max_stored_jobs=50,
        langfuse_enabled=False,
    )
    mgr = ReportJobManager(settings)
    from app.api.jobs import JobRecord

    old_rec = JobRecord(
        id="expiredjob1",
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        mode="signals-only",
        notice=None,
        client_ip="198.51.100.1",
        status="completed",
        completed_at=datetime.now(UTC) - timedelta(seconds=120),
    )
    fresh_rec = JobRecord(
        id="freshjob1",
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        mode="signals-only",
        notice=None,
        client_ip="198.51.100.1",
        status="completed",
        completed_at=datetime.now(UTC),
    )
    mgr._jobs[old_rec.id] = old_rec
    mgr._jobs[fresh_rec.id] = fresh_rec

    assert mgr.get_job("expiredjob1") is None
    assert mgr.get_job("freshjob1") is not None

    # 2. IPRateLimiter evicts expired IP buckets so rotating IPs do not leak memory.
    now = [1000.0]
    limiter = IPRateLimiter(
        max_requests_per_window=5,
        window_seconds=60.0,
        max_concurrent_per_ip=2,
        max_concurrent_global=10,
        clock_fn=lambda: now[0],
        max_tracked_ips=10,
    )
    for i in range(15):
        ip = f"198.51.100.{i}"
        limiter.acquire_job_slot(ip)
        limiter.release_job_slot(ip)
    now[0] += 120.0
    limiter.acquire_job_slot("203.0.113.1")
    limiter.release_job_slot("203.0.113.1")
    assert len(limiter._timestamps_by_ip) <= 2


def test_hosted_mode_serves_spa_only_when_explicitly_enabled(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text(
        "<!doctype html><html><body>ok</body></html>", encoding="utf-8"
    )

    # Default hosted mode keeps SPA off.
    app_off = create_app(
        settings=Settings(
            self_host=False,
            api_serve_web_dist=False,
            api_web_dist_dir=dist,
            langfuse_enabled=False,
        ),
        gallery=StaticGallery({}),
    )
    with TestClient(app_off) as client:
        assert client.get("/").status_code == 404

    # Hosted mode with explicit API_SERVE_WEB_DIST=true serves SPA while remaining hosted.
    app_on = create_app(
        settings=Settings(
            self_host=False,
            api_serve_web_dist=True,
            api_web_dist_dir=dist,
            langfuse_enabled=False,
        ),
        gallery=StaticGallery({}),
    )
    with TestClient(app_on) as client:
        assert client.get("/").status_code == 200
        assert client.get("/healthz").json()["mode"] == "hosted"
        ssrf = client.post(
            "/v1/reports",
            json={"package": "httpx", "from_version": "0.27.0", "to_version": "0.28.0"},
            headers={
                "X-LLM-Api-Key": "sk-user",
                "X-LLM-Base-Url": "http://127.0.0.1:11434/v1",
            },
        )
        assert ssrf.status_code == 403


def test_prod_compose_caddyfile_and_env_example_meet_security_requirements() -> None:
    prod_path = Path("docker-compose.prod.yml")
    caddy_path = Path("Caddyfile")
    env_example_path = Path(".env.prod.example")

    assert prod_path.is_file(), "Missing docker-compose.prod.yml"
    assert caddy_path.is_file(), "Missing Caddyfile"
    assert env_example_path.is_file(), "Missing .env.prod.example"

    compose = yaml.safe_load(prod_path.read_text(encoding="utf-8"))
    services = compose["services"]
    assert set(services) == {"db", "app", "caddy"}

    # Only Caddy publishes host ports (80 and 443); db and app publish NO host ports.
    assert not services["db"].get("ports"), "Postgres must NOT publish any host port in prod"
    assert not services["app"].get("ports"), "App must NOT publish any host port in prod"
    caddy_ports = [str(p) for p in services["caddy"].get("ports", [])]
    assert any(":80" in p for p in caddy_ports)
    assert any(":443" in p for p in caddy_ports)

    # All services have restart policies, healthchecks, memory limits, and log rotation.
    for name, svc in services.items():
        assert svc.get("restart") in ("unless-stopped", "always"), f"{name} missing restart policy"
        assert svc.get("healthcheck"), f"{name} missing healthcheck"
        has_mem = bool(svc.get("mem_limit")) or bool(
            (svc.get("deploy") or {}).get("resources", {}).get("limits", {}).get("memory")
        )
        assert has_mem, f"{name} missing memory limit"
        logging_cfg = svc.get("logging") or {}
        opts = logging_cfg.get("options") or {}
        assert opts.get("max-size") and opts.get("max-file"), f"{name} missing log rotation"

    # App runs in public mode (SELF_HOST=false), HTTPS required, no OpenRouter/GitHub server keys.
    app_env = services["app"]["environment"]
    assert str(app_env["SELF_HOST"]).lower() == "false"
    assert str(app_env["API_REQUIRE_HTTPS"]).lower() == "true"
    assert app_env.get("API_TRUSTED_PROXIES")
    assert "OPENROUTER_API_KEY" not in app_env
    assert "GITHUB_TOKEN" not in app_env

    # Postgres password must require env substitution (no hardcoded literal password).
    db_pw = str(services["db"]["environment"]["POSTGRES_PASSWORD"])
    assert db_pw.startswith("${POSTGRES_PASSWORD"), db_pw

    # Dockerfile runs as non-root user.
    dockerfile_text = Path("Dockerfile").read_text(encoding="utf-8")
    assert "USER appuser" in dockerfile_text

    # Caddyfile strips sensitive headers from access logs and overwrites X-Forwarded-For.
    caddy_text = caddy_path.read_text(encoding="utf-8")
    assert "X-Llm-Api-Key" in caddy_text
    assert "X-Github-Token" in caddy_text
    assert "X-Forwarded-For" in caddy_text
    assert "request_body" in caddy_text

    # .env.prod.example must not require OPENROUTER_API_KEY and must not hold real secrets.
    env_text = env_example_path.read_text(encoding="utf-8")
    assert "APP_DOMAIN=" in env_text
    assert "POSTGRES_PASSWORD=" in env_text
    assert "sk-or-v1-" not in env_text
    assert "ghp_" not in env_text
    assert "OPENROUTER_API_KEY=" not in env_text
