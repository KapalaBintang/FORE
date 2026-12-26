from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.schemas import ErrorDetail, ErrorResponse
from app.config import Settings

_FORBIDDEN_QUERY_KEY_NAMES: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "x-llm-api-key",
        "llm_api_key",
        "openrouter_api_key",
        "token",
        "github_token",
        "x-github-token",
        "access_token",
        "secret",
    }
)

_API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
_HTML_CSP = (
    "default-src 'none'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)
_SPA_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; font-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
    "form-action 'none'"
)
_SVG_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"

_BYOK_SECRET_HEADERS: tuple[str, ...] = (
    "x-llm-api-key",
    "x-github-token",
)


def extract_client_ip(request: Request) -> str:
    """Return a normalized client IP string for per-IP rate limiting."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        first = forwarded.split(",", 1)[0].strip()
        if first:
            return first
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _is_https_request(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    if proto:
        return proto == "https"
    return request.url.scheme.lower() == "https"


def _error_json(status_code: int, code: str, message: str, hint: str | None = None) -> JSONResponse:
    payload = ErrorResponse(error=ErrorDetail(code=code, message=message, hint=hint))
    return JSONResponse(status_code=status_code, content=payload.model_dump(exclude_none=True))


def apply_security_headers(response: Response, *, path: str) -> None:
    content_type = (response.headers.get("content-type") or "").lower()
    if "image/svg+xml" in content_type or path.startswith("/badge/"):
        csp = _SVG_CSP
    elif path.startswith("/r/"):
        csp = _HTML_CSP
    elif "text/html" in content_type:
        csp = _SPA_CSP
    else:
        csp = _API_CSP

    response.headers["Content-Security-Policy"] = csp
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains; preload"
    # Public mode sets no cookies.
    if "set-cookie" in response.headers:
        del response.headers["set-cookie"]


def install_security_middleware(app: FastAPI, settings: Settings) -> None:
    """Attach CORS allowlist, query-secret rejection, HTTPS BYOK enforcement, and CSP headers."""
    allowed_origins = [o.strip() for o in settings.api_cors_origins if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=[
            "Content-Type",
            "Accept",
            "X-LLM-Api-Key",
            "X-LLM-Provider",
            "X-LLM-Model",
            "X-LLM-Base-Url",
            "X-GitHub-Token",
        ],
        expose_headers=["Retry-After"],
    )

    @app.middleware("http")
    async def _security_guard_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        # 1. Never accept API keys or tokens in URL query parameters.
        for param_name in request.query_params:
            if param_name.strip().lower() in _FORBIDDEN_QUERY_KEY_NAMES:
                resp = _error_json(
                    400,
                    "secret_in_query",
                    "API keys and tokens must never be sent in URL query parameters.",
                    hint="Send user keys only in X-LLM-Api-Key or X-GitHub-Token headers.",
                )
                apply_security_headers(resp, path=request.url.path)
                return resp

        # 2. Enforce HTTPS for BYOK headers when API_REQUIRE_HTTPS=true.
        if (
            settings.api_require_https
            and any((request.headers.get(h) or "").strip() for h in _BYOK_SECRET_HEADERS)
            and not _is_https_request(request)
        ):
            resp = _error_json(
                400,
                "https_required",
                "HTTPS is required when sending X-LLM-Api-Key or X-GitHub-Token headers.",
                hint="Send BYOK requests over HTTPS only.",
            )
            apply_security_headers(resp, path=request.url.path)
            return resp

        response = await call_next(request)
        apply_security_headers(response, path=request.url.path)
        return response
