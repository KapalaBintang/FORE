from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse

from app import __version__
from app.api.gallery import StaticGallery
from app.api.jobs import BYOKCredentials, JobRunnerFn, ReportJobManager
from app.api.limits import IPRateLimiter, RateLimitError
from app.api.render_html import render_report_html, render_verdict_badge_svg
from app.api.schemas import (
    CreateReportRequest,
    ErrorDetail,
    ErrorResponse,
    GalleryDetailResponse,
    GalleryListResponse,
    HealthResponse,
    JobCreatedResponse,
    JobStatusResponse,
    ModelsResponse,
)
from app.api.security import extract_client_ip, install_security_middleware
from app.config import Settings, get_settings
from app.guardrails.policy import PolicyViolationError
from app.llm.exceptions import LLMConfigError
from app.llm.models import FreeModelsCache
from app.llm.providers import list_allowed_providers
from app.obs.redact import collect_settings_secrets, install_secret_redaction_filter
from app.report.schema import UpgradeReport


def _error_response(
    status_code: int,
    code: str,
    message: str,
    *,
    hint: str | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    payload = ErrorResponse(error=ErrorDetail(code=code, message=message, hint=hint))
    return JSONResponse(
        status_code=status_code,
        content=payload.model_dump(exclude_none=True),
        headers=headers,
    )


def create_app(
    *,
    settings: Settings | None = None,
    job_runner: JobRunnerFn | None = None,
    models_cache: FreeModelsCache | None = None,
    gallery: StaticGallery | None = None,
    rate_limiter: IPRateLimiter | None = None,
) -> FastAPI:
    """Create the read-only Upgrade Risk Analyst public FastAPI application."""
    cfg = settings or get_settings()
    install_secret_redaction_filter(extra_secrets=collect_settings_secrets(cfg))

    resolved_gallery = (
        gallery if gallery is not None else StaticGallery.from_directory(cfg.api_gallery_dir)
    )
    resolved_models_cache = models_cache or FreeModelsCache(
        ttl_seconds=cfg.api_models_cache_ttl_seconds
    )
    job_manager = ReportJobManager(
        cfg,
        rate_limiter=rate_limiter,
        job_runner=job_runner,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await job_manager.start()
        try:
            yield
        finally:
            await job_manager.stop()

    app = FastAPI(
        title="Upgrade Risk Analyst API",
        version=__version__,
        description=(
            "Read-only public API for cited Python package upgrade risk reports, "
            "deterministic signals, precomputed gallery, and ephemeral BYOK execution."
        ),
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.gallery = resolved_gallery
    app.state.models_cache = resolved_models_cache
    app.state.job_manager = job_manager

    install_security_middleware(app, cfg)

    @app.get("/healthz", response_model=HealthResponse)
    async def healthz() -> HealthResponse:
        return HealthResponse(
            status="ok",
            version=__version__,
            mode="self-host" if cfg.self_host else "hosted",
            gallery_count=len(resolved_gallery),
            queue_depth=job_manager.queue_depth,
            active_jobs=job_manager.active_jobs,
        )

    @app.get("/v1/models", response_model=ModelsResponse)
    async def get_models(response: Response) -> ModelsResponse | JSONResponse:
        try:
            models, cache_hit, stale = resolved_models_cache.get()
        except Exception:
            return _error_response(
                503,
                "models_unavailable",
                "Could not fetch free models from OpenRouter.",
                hint="Retry shortly or specify a model via X-LLM-Model.",
            )
        response.headers["Cache-Control"] = f"public, max-age={cfg.api_models_cache_ttl_seconds}"
        return ModelsResponse(
            provider="openrouter",
            self_host=cfg.self_host,
            cache_hit=cache_hit,
            stale=stale,
            models=[m.to_dict() for m in models],
            providers=list_allowed_providers(),
        )

    @app.get("/v1/gallery", response_model=GalleryListResponse)
    async def list_gallery(response: Response) -> GalleryListResponse:
        items = resolved_gallery.list_items()
        response.headers["Cache-Control"] = "public, max-age=300"
        return GalleryListResponse(items=items, total=len(items))

    @app.get("/v1/gallery/{slug}", response_model=GalleryDetailResponse)
    async def get_gallery_item(
        slug: str, response: Response
    ) -> GalleryDetailResponse | JSONResponse:
        detail = resolved_gallery.detail(slug)
        if detail is None:
            return _error_response(404, "not_found", f"Gallery entry {slug!r} not found.")
        response.headers["Cache-Control"] = "public, max-age=300"
        return detail

    @app.post("/v1/reports", response_model=JobCreatedResponse, status_code=202)
    async def create_report_job(
        payload: CreateReportRequest,
        request: Request,
        response: Response,
        x_llm_api_key: str | None = Header(default=None, alias="X-LLM-Api-Key"),
        x_llm_provider: str | None = Header(default=None, alias="X-LLM-Provider"),
        x_llm_model: str | None = Header(default=None, alias="X-LLM-Model"),
        x_llm_base_url: str | None = Header(default=None, alias="X-LLM-Base-Url"),
        x_github_token: str | None = Header(default=None, alias="X-GitHub-Token"),
    ) -> JobCreatedResponse | JSONResponse:
        creds = BYOKCredentials(
            llm_api_key=x_llm_api_key,
            llm_provider=x_llm_provider,
            llm_model=x_llm_model,
            llm_base_url=x_llm_base_url,
            github_token=x_github_token,
        )
        client_ip = extract_client_ip(request, trusted_proxies=cfg.api_trusted_proxies)
        try:
            created = await job_manager.submit(
                payload,
                credentials=creds,
                client_ip=client_ip,
            )
        except PolicyViolationError as exc:
            status = 403 if exc.code == "not_allowed" else 400
            return _error_response(status, exc.code, exc.detail, hint=exc.hint or None)
        except LLMConfigError as exc:
            return _error_response(400, "invalid_llm_config", str(exc))
        except RateLimitError as exc:
            return _error_response(
                429,
                exc.code,
                exc.message,
                headers={"Retry-After": str(exc.retry_after_s)},
            )
        response.headers["Cache-Control"] = "no-store"
        return created

    @app.get("/v1/reports/{job_id}", response_model=JobStatusResponse)
    async def get_report_job(job_id: str, response: Response) -> JobStatusResponse | JSONResponse:
        status_obj = job_manager.get_status(job_id)
        if status_obj is None:
            return _error_response(404, "not_found", f"Report job {job_id!r} not found.")
        response.headers["Cache-Control"] = "no-store"
        return status_obj

    @app.get("/v1/reports/{job_id}/events")
    async def stream_report_events(job_id: str) -> Response:
        if job_manager.get_job(job_id) is None:
            return _error_response(404, "not_found", f"Report job {job_id!r} not found.")
        return StreamingResponse(
            job_manager.stream_events(job_id),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    def _resolve_permalink_report(
        identifier: str,
    ) -> tuple[UpgradeReport, str] | None:
        gallery_entry = resolved_gallery.get(identifier)
        if gallery_entry is not None:
            return gallery_entry.report, gallery_entry.generated_at
        job = job_manager.get_job(identifier)
        if job is not None and job.status == "completed" and job.report is not None:
            dt = (job.completed_at or job.created_at).strftime("%Y-%m-%d")
            return job.report, dt
        return None

    @app.get("/r/{report_id}")
    async def get_permalink(report_id: str, request: Request) -> Response:
        resolved = _resolve_permalink_report(report_id)
        if resolved is None:
            return _error_response(404, "not_found", f"Completed report {report_id!r} not found.")
        report, generated_at = resolved
        accept = (request.headers.get("accept") or "").lower()
        if "application/json" in accept and "text/html" not in accept:
            return JSONResponse(
                content={
                    "id": report_id,
                    "generated_at": generated_at,
                    "report": report.model_dump(mode="json"),
                },
                headers={"Cache-Control": "public, max-age=300"},
            )
        html_doc = render_report_html(report, report_id=report_id, generated_at=generated_at)
        return HTMLResponse(
            content=html_doc,
            headers={"Cache-Control": "public, max-age=300"},
        )

    @app.get("/badge/{report_id}.svg")
    async def get_verdict_badge(report_id: str) -> Response:
        resolved = _resolve_permalink_report(report_id)
        if resolved is None:
            return _error_response(404, "not_found", f"Completed report {report_id!r} not found.")
        report, generated_at = resolved
        svg = render_verdict_badge_svg(
            verdict=report.verdict,
            date_label=generated_at,
            mode=report.mode,
        )
        return Response(
            content=svg,
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=300"},
        )

    web_dist = cfg.api_web_dist_dir.resolve()
    web_index = web_dist / "index.html"
    if (cfg.self_host or cfg.api_serve_web_dist) and web_index.is_file():
        reserved_exact = frozenset({"v1", "healthz", "docs", "redoc", "openapi.json"})
        reserved_prefixes = ("v1/", "badge/", "r/")

        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa(full_path: str) -> Response:
            cleaned = full_path.lstrip("/")
            if cleaned in reserved_exact or cleaned.startswith(reserved_prefixes):
                return _error_response(404, "not_found", f"Endpoint '/{cleaned}' not found.")

            if cleaned:
                candidate = (web_dist / cleaned).resolve()
                if candidate.is_relative_to(web_dist) and candidate.is_file():
                    cache_control = (
                        "public, max-age=31536000, immutable"
                        if cleaned.startswith("assets/")
                        else "public, max-age=300"
                    )
                    return FileResponse(candidate, headers={"Cache-Control": cache_control})

            return FileResponse(
                web_index,
                media_type="text/html",
                headers={"Cache-Control": "no-cache"},
            )

    return app


app = create_app()
