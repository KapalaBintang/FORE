import logging
import time
from collections.abc import Callable

import httpx
import pytest
from fastapi.testclient import TestClient

from app.agent.trace import NodeStreamEvent
from app.api.gallery import StaticGallery
from app.api.jobs import BYOKCredentials
from app.api.main import create_app
from app.api.schemas import CreateReportRequest
from app.config import Settings
from app.llm.openrouter import OpenRouterClient
from app.obs.redact import make_langfuse_mask_fn
from app.report.schema import Coverage, Finding, UpgradeReport


def _wait_terminal(client: TestClient, job_id: str) -> dict:
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        body = client.get(f"/v1/reports/{job_id}").json()
        if body["status"] in ("completed", "failed"):
            return body
        time.sleep(0.02)
    raise AssertionError("Job did not finish in time")


def test_byok_sentinel_key_and_user_code_absent_from_all_outputs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sentinel_llm_key = "SENTINEL_BYOK_LLM_KEY_XYZ99887766"
    sentinel_gh_token = "SENTINEL_BYOK_GH_TOKEN_ABC11223344"
    sentinel_user_code = "SENTINEL_PRIVATE_USER_SOURCE_FUNCTION_7788"

    captured_traces: list[dict] = []
    mask_fn = make_langfuse_mask_fn(capture_content=True)

    async def _runner_with_leaks(
        req: CreateReportRequest,
        creds: BYOKCredentials,
        emit: Callable[[NodeStreamEvent], None],
    ) -> UpgradeReport:
        assert creds.llm_api_key == sentinel_llm_key
        assert creds.github_token == sentinel_gh_token

        # Simulate noisy log + trace emission while inside the job scope.
        logging.getLogger("app.api.jobs").warning(
            "Diagnostic log mentioning %s and %s", creds.llm_api_key, creds.github_token
        )
        captured_traces.append(
            mask_fn(
                data={
                    "headers": {
                        "X-LLM-Api-Key": creds.llm_api_key,
                        "X-GitHub-Token": creds.github_token,
                    },
                    "text": f"Echo {creds.llm_api_key} / {creds.github_token}",
                }
            )
        )
        emit(NodeStreamEvent(node="resolve", status="ran", requests_used=0, elapsed_s=0.1))
        emit(NodeStreamEvent(node="finalize", status="ran", requests_used=1, elapsed_s=0.2))

        # Even if a downstream component echoed keys into the report, redact_report strips them.
        return UpgradeReport(
            package=req.package,
            from_version=req.from_version,
            to_version=req.to_version,
            mode="agent",
            verdict="high",
            summary=f"Upgrade report (echo {creds.llm_api_key} / {creds.github_token}).",
            findings=[
                Finding(
                    id="F-001",
                    category="signature_changed",
                    severity="high",
                    description=f"Removed `proxies` parameter ({creds.llm_api_key}).",
                    affected_symbols=["httpx.Client.__init__"],
                    evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
                    deterministic=True,
                )
            ],
            coverage=Coverage(sources_found=["mapped_tags", "releases", "changelog", "compare"]),
        )

    app = create_app(
        settings=Settings(langfuse_enabled=False),
        job_runner=_runner_with_leaks,
        gallery=StaticGallery({}),
    )

    with (
        caplog.at_level(logging.INFO),
        TestClient(app) as client,
    ):
        created = client.post(
            "/v1/reports",
            json={
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "requirements_text": "httpx==0.27.0\n",
                "source_files": {
                    "my_app.py": (
                        f"import httpx\n"
                        f"def {sentinel_user_code}():\n"
                        f"    return httpx.Client(proxies='http://proxy')\n"
                    )
                },
                "store_impact": False,
            },
            headers={
                "X-LLM-Api-Key": sentinel_llm_key,
                "X-LLM-Provider": "openrouter",
                "X-LLM-Model": "demo/model:free",
                "X-GitHub-Token": sentinel_gh_token,
            },
        )
        assert created.status_code == 202
        job_id = created.json()["id"]

        final_json = _wait_terminal(client, job_id)
        assert final_json["status"] == "completed"
        # store_impact=False -> user impact/code is NOT persisted on stored report.
        assert final_json["report"]["impact"] is None

        sse_text = client.get(f"/v1/reports/{job_id}/events").text
        html_text = client.get(f"/r/{job_id}").text
        badge_text = client.get(f"/badge/{job_id}.svg").text
        job_rec = app.state.job_manager.get_job(job_id)

        all_outputs = "\n".join(
            [
                created.text,
                str(final_json),
                sse_text,
                html_text,
                badge_text,
                str(job_rec),
                str(captured_traces),
                "\n".join(r.getMessage() + (r.exc_text or "") for r in caplog.records),
            ]
        )
        assert sentinel_llm_key not in all_outputs
        assert sentinel_gh_token not in all_outputs
        assert sentinel_user_code not in all_outputs


def test_byok_failing_job_redacts_sentinel_key_from_error_sse_and_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sentinel_llm_key = "SENTINEL_FAIL_BYOK_KEY_4455667788"

    def _error_transport(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"error": {"message": f"Invalid key: {sentinel_llm_key}"}},
        )

    async def _failing_runner(
        req: CreateReportRequest,
        creds: BYOKCredentials,
        emit: Callable[[NodeStreamEvent], None],
    ) -> UpgradeReport:
        _ = (req, emit)
        with httpx.Client(transport=httpx.MockTransport(_error_transport)) as hc:
            llm = OpenRouterClient.for_byok(
                api_key=creds.llm_api_key or "",
                provider="openrouter",
                model="demo/model:free",
                http_client=hc,
            )
            llm.chat([{"role": "user", "content": "hi"}])
        raise AssertionError("unreachable")

    app = create_app(
        settings=Settings(langfuse_enabled=False),
        job_runner=_failing_runner,
        gallery=StaticGallery({}),
    )

    with (
        caplog.at_level(logging.INFO),
        TestClient(app) as client,
    ):
        created = client.post(
            "/v1/reports",
            json={"package": "httpx", "from_version": "0.27.0", "to_version": "0.28.0"},
            headers={
                "X-LLM-Api-Key": sentinel_llm_key,
                "X-LLM-Provider": "openrouter",
                "X-LLM-Model": "demo/model:free",
            },
        )
        assert created.status_code == 202
        job_id = created.json()["id"]
        final_json = _wait_terminal(client, job_id)
        assert final_json["status"] == "failed"

        sse_text = client.get(f"/v1/reports/{job_id}/events").text
        all_outputs = "\n".join(
            [
                str(final_json),
                sse_text,
                "\n".join(r.getMessage() + (r.exc_text or "") for r in caplog.records),
            ]
        )
        assert sentinel_llm_key not in all_outputs
