from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from app.agent.gateway import InProcessToolGateway
from app.agent.graph import run_agent_graph
from app.agent.state import AgentBudgets
from app.agent.trace import NodeStreamEvent
from app.api.limits import IPRateLimiter, RateLimitError
from app.api.schemas import (
    CreateReportRequest,
    JobCreatedResponse,
    JobStatus,
    JobStatusResponse,
)
from app.config import Settings
from app.guardrails.policy import DEFAULT_POLICY, PolicyViolationError
from app.guardrails.redaction import redact_report
from app.impact.models import ImpactResult, ImpactScanCoverage
from app.impact.requirements import check_target_dependency, parse_requirements_txt_text
from app.impact.scan import (
    _extract_finding_targets,
    _finalize_impact_result,
    scan_python_source,
)
from app.ingestion.github_client import GitHubClient
from app.ingestion.pypi_client import PyPIClient
from app.ingestion.sync import SyncService
from app.llm.openrouter import OpenRouterClient
from app.mcp_server.data_source import EvidenceDataSource
from app.mcp_server.server import MCPServerContext
from app.obs.redact import ephemeral_secrets, redact_text
from app.report.schema import Coverage, UpgradeReport, compute_coverage_from_sources
from app.signals.api_diff import diff_public_api
from app.signals.metadata_diff import diff_package_metadata

logger = logging.getLogger(__name__)

_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+!-]{0,63}$")

NO_KEY_NOTICE = (
    "No X-LLM-Api-Key header provided: running deterministic PyPI metadata and AST API "
    "signals only (zero LLM calls). Supply your own key or browse /v1/gallery for full "
    "LLM-synthesized reports."
)


@dataclass(slots=True)
class BYOKCredentials:
    """Request-scoped secrets held strictly in RAM for the duration of one job."""

    llm_api_key: str | None = None
    llm_provider: str | None = None
    llm_model: str | None = None
    llm_base_url: str | None = None
    github_token: str | None = None

    def secret_values(self) -> list[str]:
        vals: list[str] = []
        if self.llm_api_key and self.llm_api_key.strip():
            vals.append(self.llm_api_key.strip())
        if self.github_token and self.github_token.strip():
            vals.append(self.github_token.strip())
        return vals

    def clear(self) -> None:
        self.llm_api_key = None
        self.github_token = None


@dataclass(slots=True)
class SSEMessage:
    event: str
    data: dict[str, Any]

    def format_sse(self) -> str:
        payload = json.dumps(self.data, separators=(",", ":"))
        return f"event: {self.event}\ndata: {payload}\n\n"


@dataclass(slots=True)
class JobRecord:
    """Stored job state — NEVER holds API keys, tokens, or raw user source code."""

    id: str
    package: str
    from_version: str
    to_version: str
    mode: Literal["agent", "signals-only"]
    notice: str | None
    client_ip: str
    status: JobStatus = "queued"
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str | None = None
    report: UpgradeReport | None = None
    events: list[SSEMessage] = field(default_factory=list)
    subscribers: list[asyncio.Queue[SSEMessage | None]] = field(default_factory=list)


@dataclass(slots=True)
class _QueuedWork:
    job_id: str
    request: CreateReportRequest
    credentials: BYOKCredentials


JobRunnerFn = Callable[
    [CreateReportRequest, BYOKCredentials, Callable[[NodeStreamEvent], None]],
    Awaitable[UpgradeReport],
]


def _scan_in_memory_impact(
    report: UpgradeReport,
    *,
    requirements_text: str | None,
    source_files: dict[str, str] | None,
) -> ImpactResult | None:
    """Run deterministic local AST/requirements impact scan in memory after the agent graph."""
    if not requirements_text and not source_files:
        return None
    targets = _extract_finding_targets(report.findings)
    coverage = ImpactScanCoverage()
    hits = []
    symbol_hits = []
    manual_hits = []
    matched_ids: set[str] = set()

    dependency = None
    if requirements_text:
        reqs = parse_requirements_txt_text(requirements_text)
        dependency = check_target_dependency(
            reqs,
            package=report.package,
            to_version=report.to_version,
            source_file="requirements.txt",
        )

    for rel_path, content in sorted((source_files or {}).items()):
        if not rel_path.lower().endswith(".py"):
            continue
        try:
            f_hits, f_sym, f_manual, f_ids = scan_python_source(
                content, rel_path=rel_path, targets=targets
            )
        except SyntaxError:
            coverage.skipped["syntax_error"] = coverage.skipped.get("syntax_error", 0) + 1
            continue
        coverage.files_scanned += 1
        coverage.bytes_scanned += len(content.encode("utf-8"))
        hits.extend(f_hits)
        symbol_hits.extend(f_sym)
        manual_hits.extend(f_manual)
        matched_ids.update(f_ids)

    return _finalize_impact_result(
        target_label="submitted-files",
        dependency=dependency,
        hits=hits,
        symbol_hits=symbol_hits,
        manual_hits=manual_hits,
        matched_finding_ids=matched_ids,
        findings=report.findings,
        coverage=coverage,
    )


async def _run_signals_only_job(
    request: CreateReportRequest,
    credentials: BYOKCredentials,
    settings: Settings,
    emit: Callable[[NodeStreamEvent], None],
) -> UpgradeReport:
    """Run deterministic PyPI metadata + AST API diff only (zero LLM calls)."""
    emit(NodeStreamEvent(node="resolve", status="ran", requests_used=0, elapsed_s=0.0))
    from app.db.repository import InMemoryIngestionStore

    store = InMemoryIngestionStore()
    gh_token = credentials.github_token or (
        settings.github_token.get_secret_value()
        if settings.self_host and settings.github_token is not None
        else None
    )
    pypi = PyPIClient()
    gh = GitHubClient(token=gh_token)
    sync_service = SyncService(store=store, pypi_client=pypi, github_client=gh)
    case = await sync_service.sync(
        request.package,
        request.from_version,
        request.to_version,
        repo_override=request.repo,
    )
    emit(NodeStreamEvent(node="signals", status="ran", requests_used=0, elapsed_s=0.0))

    by_ver = {v.version: v for v in case.versions}
    meta_batch = diff_package_metadata(
        by_ver.get(request.from_version),
        by_ver.get(request.to_version),
        version_window=case.sync_state.version_window,
        python_versions=settings.python_versions,
    )
    api_batch = diff_public_api(
        case.changed_file_contents,
        version_window=case.sync_state.version_window,
        compare_result=case.compare_result,
    )
    findings = [*meta_batch.findings, *api_batch.findings]
    tags_mapped = bool(
        case.sync_state.from_tag
        and case.sync_state.to_tag
        and case.sync_state.status != "unmapped_tags"
    )
    coverage: Coverage = compute_coverage_from_sources(
        {
            "mapped_tags": tags_mapped,
            "releases": bool(case.releases),
            "changelog": bool(case.changelog_sections),
            "compare": case.compare_result is not None,
            "prs": bool(case.pull_requests),
            "issues": bool(case.issues),
        },
        tags_mapped=tags_mapped,
    )
    if any(f.severity == "high" for f in findings):
        verdict = "high"
    elif any(f.severity == "medium" for f in findings):
        verdict = "medium"
    elif coverage.is_low_coverage:
        verdict = "unknown"
    else:
        verdict = "unknown" if not findings else "low"

    summary = (
        f"{NO_KEY_NOTICE} Deterministic signals found {len(findings)} finding(s) for "
        f"{request.package} {request.from_version} -> {request.to_version}."
    )
    emit(NodeStreamEvent(node="finalize", status="ran", requests_used=0, elapsed_s=0.0))
    return UpgradeReport(
        package=request.package,
        from_version=request.from_version,
        to_version=request.to_version,
        mode="signals-only",
        verdict=verdict,
        summary=summary,
        findings=findings,
        coverage=coverage,
        not_found=["LLM changelog/PR/issue synthesis skipped (no X-LLM-Api-Key provided)."],
    )


async def _default_run_job(
    request: CreateReportRequest,
    credentials: BYOKCredentials,
    settings: Settings,
    emit: Callable[[NodeStreamEvent], None],
) -> UpgradeReport:
    if not credentials.llm_api_key:
        return await _run_signals_only_job(request, credentials, settings, emit)

    llm = OpenRouterClient.for_byok(
        api_key=credentials.llm_api_key,
        provider=credentials.llm_provider,
        model=credentials.llm_model,
        custom_base_url=credentials.llm_base_url,
        self_host=settings.self_host,
        default_openrouter_model=settings.openrouter_model,
        extra_redacted_secrets=credentials.secret_values(),
    )
    gh_token = credentials.github_token or (
        settings.github_token.get_secret_value()
        if settings.self_host and settings.github_token is not None
        else None
    )
    data_source = EvidenceDataSource(
        mode="live",
        allow_live_fallback=True,
        github_token=gh_token,
    )
    gateway = InProcessToolGateway(MCPServerContext(data_source=data_source))
    budgets = AgentBudgets(
        max_llm_requests=8,
        max_tokens=settings.agent_max_tokens,
        max_wall_seconds=min(settings.agent_max_wall_seconds, settings.api_job_timeout_seconds),
        context_token_budget=settings.llm_context_token_budget,
    )
    # BYOK jobs NEVER persist LangGraph checkpoints so keys/prompts stay strictly ephemeral.
    final_state = await run_agent_graph(
        gateway,
        package=request.package,
        from_version=request.from_version,
        to_version=request.to_version,
        llm=llm,
        repo_override=request.repo,
        signals_enabled=request.signals_enabled,
        budgets=budgets,
        checkpointer=None,
        on_node_event=emit,
    )
    report = final_state.get("report")
    if report is None:
        raise RuntimeError("Agent completed without producing a report.")
    return report


class ReportJobManager:
    """Bounded async job queue, worker pool, SSE event hub, and ephemeral BYOK lifecycle."""

    def __init__(
        self,
        settings: Settings,
        *,
        rate_limiter: IPRateLimiter | None = None,
        job_runner: JobRunnerFn | None = None,
        max_stored_jobs: int = 200,
    ) -> None:
        self._settings = settings
        self.rate_limiter = rate_limiter or IPRateLimiter(
            max_requests_per_window=settings.api_rate_limit_rpm,
            window_seconds=60.0,
            max_concurrent_per_ip=settings.api_max_concurrent_jobs_per_ip,
            max_concurrent_global=settings.api_max_concurrent_jobs_global,
        )
        self._job_runner = job_runner
        self._max_stored_jobs = max(10, max_stored_jobs)
        self._jobs: dict[str, JobRecord] = {}
        self._queue: asyncio.Queue[_QueuedWork | None] = asyncio.Queue(
            maxsize=settings.api_max_queue_size
        )
        self._workers: list[asyncio.Task[None]] = []
        self._started = False

    @property
    def queue_depth(self) -> int:
        return self._queue.qsize()

    @property
    def active_jobs(self) -> int:
        return self.rate_limiter.active_global

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        worker_count = max(1, min(self._settings.api_max_concurrent_jobs_global, 8))
        self._workers = [
            asyncio.create_task(self._worker_loop(idx), name=f"report-worker-{idx}")
            for idx in range(worker_count)
        ]

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        for _ in self._workers:
            with contextlib.suppress(asyncio.QueueFull):
                self._queue.put_nowait(None)
        for task in self._workers:
            task.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

    def _validate_request(self, req: CreateReportRequest) -> CreateReportRequest:
        pkg = DEFAULT_POLICY.validate_package_name(req.package)
        from_v = req.from_version.strip()
        to_v = req.to_version.strip()
        if not _VERSION_RE.match(from_v):
            raise PolicyViolationError("invalid_input", f"Invalid from_version: {from_v!r}.")
        if not _VERSION_RE.match(to_v):
            raise PolicyViolationError("invalid_input", f"Invalid to_version: {to_v!r}.")
        if from_v == to_v:
            raise PolicyViolationError(
                "invalid_input",
                "from_version and to_version must be different.",
            )
        repo: str | None = None
        if req.repo:
            owner, name = DEFAULT_POLICY.validate_repo_reference(req.repo)
            repo = f"{owner}/{name}"
        if req.requirements_text is not None:
            req_bytes = len(req.requirements_text.encode("utf-8"))
            if req_bytes > self._settings.api_max_requirements_bytes:
                raise PolicyViolationError(
                    "invalid_input",
                    f"requirements_text exceeds max size "
                    f"({self._settings.api_max_requirements_bytes} bytes).",
                )
        if req.source_files is not None:
            if len(req.source_files) > self._settings.api_max_source_files:
                raise PolicyViolationError(
                    "invalid_input",
                    f"source_files exceeds max file count ({self._settings.api_max_source_files}).",
                )
            total_bytes = sum(len(v.encode("utf-8")) for v in req.source_files.values())
            if total_bytes > self._settings.api_max_source_bytes:
                raise PolicyViolationError(
                    "invalid_input",
                    f"source_files exceeds max total size "
                    f"({self._settings.api_max_source_bytes} bytes).",
                )
        return req.model_copy(
            update={
                "package": pkg,
                "from_version": from_v,
                "to_version": to_v,
                "repo": repo,
            }
        )

    def _publish(self, job: JobRecord, message: SSEMessage, *, terminal: bool = False) -> None:
        job.events.append(message)
        for subscriber in list(job.subscribers):
            try:
                subscriber.put_nowait(message)
                if terminal:
                    subscriber.put_nowait(None)
            except asyncio.QueueFull:
                pass

    def _prune_old_jobs(self) -> None:
        if len(self._jobs) <= self._max_stored_jobs:
            return
        completed_ids = [
            jid
            for jid, rec in self._jobs.items()
            if rec.status in ("completed", "failed") and not rec.subscribers
        ]
        for jid in completed_ids[: max(0, len(self._jobs) - self._max_stored_jobs)]:
            self._jobs.pop(jid, None)

    async def submit(
        self,
        request: CreateReportRequest,
        *,
        credentials: BYOKCredentials,
        client_ip: str,
    ) -> JobCreatedResponse:
        validated = self._validate_request(request)

        # Validate provider / SSRF policy synchronously before queueing.
        if credentials.llm_api_key or credentials.llm_base_url or credentials.llm_provider:
            from app.llm.providers import resolve_provider_endpoint

            resolve_provider_endpoint(
                credentials.llm_provider,
                custom_base_url=credentials.llm_base_url,
                self_host=self._settings.self_host,
            )

        if not self._started:
            await self.start()

        self.rate_limiter.acquire_job_slot(client_ip)
        try:
            if self._queue.full():
                raise RateLimitError(
                    "queue_full",
                    f"Report queue is full (max {self._settings.api_max_queue_size}). "
                    "Retry shortly.",
                    retry_after_s=5,
                )

            job_id = secrets.token_hex(8)
            has_key = bool(credentials.llm_api_key and credentials.llm_api_key.strip())
            mode: Literal["agent", "signals-only"] = "agent" if has_key else "signals-only"
            notice = None if has_key else NO_KEY_NOTICE
            record = JobRecord(
                id=job_id,
                package=validated.package,
                from_version=validated.from_version,
                to_version=validated.to_version,
                mode=mode,
                notice=notice,
                client_ip=client_ip,
                status="queued",
            )
            self._jobs[job_id] = record
            self._prune_old_jobs()
            self._publish(
                record,
                SSEMessage(
                    event="status",
                    data={"job_id": job_id, "status": "queued", "mode": mode},
                ),
            )
            self._queue.put_nowait(
                _QueuedWork(job_id=job_id, request=validated, credentials=credentials)
            )
        except Exception:
            self.rate_limiter.release_job_slot(client_ip)
            credentials.clear()
            raise

        return JobCreatedResponse(
            id=job_id,
            status="queued",
            mode=mode,
            notice=notice,
            created_at=record.created_at,
            status_url=f"/v1/reports/{job_id}",
            events_url=f"/v1/reports/{job_id}/events",
            permalink_url=f"/r/{job_id}",
            badge_url=f"/badge/{job_id}.svg",
        )

    def get_job(self, job_id: str) -> JobRecord | None:
        return self._jobs.get(job_id.strip())

    def get_status(self, job_id: str) -> JobStatusResponse | None:
        rec = self.get_job(job_id)
        if rec is None:
            return None
        return JobStatusResponse(
            id=rec.id,
            package=rec.package,
            from_version=rec.from_version,
            to_version=rec.to_version,
            status=rec.status,
            mode=rec.mode,
            notice=rec.notice,
            created_at=rec.created_at,
            started_at=rec.started_at,
            completed_at=rec.completed_at,
            error=rec.error,
            report=rec.report,
            permalink_url=f"/r/{rec.id}",
            badge_url=f"/badge/{rec.id}.svg",
        )

    async def stream_events(self, job_id: str) -> AsyncIterator[str]:
        rec = self.get_job(job_id)
        if rec is None:
            return

        # Replay already-emitted events cleanly before subscribing to live events.
        sub_queue: asyncio.Queue[SSEMessage | None] = asyncio.Queue(maxsize=128)
        rec.subscribers.append(sub_queue)
        try:
            emitted_count = len(rec.events)
            for msg in list(rec.events):
                yield msg.format_sse()
            if rec.status in ("completed", "failed"):
                return

            # Drain any events appended while yielding history.
            while len(rec.events) > emitted_count:
                msg = rec.events[emitted_count]
                emitted_count += 1
                yield msg.format_sse()
                if msg.event in ("complete", "error"):
                    return

            while True:
                item = await sub_queue.get()
                if item is None:
                    break
                yield item.format_sse()
                if item.event in ("complete", "error"):
                    break
        finally:
            if sub_queue in rec.subscribers:
                rec.subscribers.remove(sub_queue)

    async def _worker_loop(self, worker_idx: int) -> None:
        while True:
            work = await self._queue.get()
            if work is None:
                self._queue.task_done()
                return
            try:
                await self._execute_work(work)
            except Exception as exc:  # pragma: no cover - defensive worker guard
                logger.error("Worker %d unexpected error: %s", worker_idx, type(exc).__name__)
            finally:
                self._queue.task_done()

    async def _execute_work(self, work: _QueuedWork) -> None:
        rec = self._jobs.get(work.job_id)
        if rec is None:
            work.credentials.clear()
            return

        secret_literals = work.credentials.secret_values()
        rec.status = "running"
        rec.started_at = datetime.now(UTC)
        self._publish(
            rec,
            SSEMessage(
                event="status",
                data={"job_id": rec.id, "status": "running", "mode": rec.mode},
            ),
        )

        def _emit_node(ev: NodeStreamEvent) -> None:
            self._publish(
                rec,
                SSEMessage(
                    event="node",
                    data={
                        "job_id": rec.id,
                        "node": ev.node,
                        "status": ev.status,
                        "requests_used": ev.requests_used,
                        "elapsed_s": ev.elapsed_s,
                    },
                ),
            )

        try:
            with ephemeral_secrets(secret_literals):
                if self._job_runner is not None:
                    coro = self._job_runner(work.request, work.credentials, _emit_node)
                else:
                    coro = _default_run_job(
                        work.request, work.credentials, self._settings, _emit_node
                    )

                report = await asyncio.wait_for(
                    coro,
                    timeout=self._settings.api_job_timeout_seconds,
                )

                # Post-graph local impact scan (user code NEVER enters LLM/traces/cache).
                impact = _scan_in_memory_impact(
                    report,
                    requirements_text=work.request.requirements_text,
                    source_files=work.request.source_files,
                )
                if impact is not None and work.request.store_impact:
                    report = report.model_copy(update={"impact": impact})

                # Always redact secrets and emails from the final stored report.
                clean_report = redact_report(report, secrets=secret_literals)
                rec.report = clean_report
                rec.status = "completed"
                rec.completed_at = datetime.now(UTC)
                self._publish(
                    rec,
                    SSEMessage(
                        event="complete",
                        data={
                            "job_id": rec.id,
                            "status": "completed",
                            "verdict": clean_report.verdict,
                            "report_url": f"/v1/reports/{rec.id}",
                            "permalink_url": f"/r/{rec.id}",
                            "badge_url": f"/badge/{rec.id}.svg",
                        },
                    ),
                    terminal=True,
                )
        except TimeoutError:
            rec.status = "failed"
            rec.completed_at = datetime.now(UTC)
            rec.error = (
                f"Job timed out after {int(self._settings.api_job_timeout_seconds)} seconds."
            )
            self._publish(
                rec,
                SSEMessage(
                    event="error",
                    data={"job_id": rec.id, "status": "failed", "error": rec.error},
                ),
                terminal=True,
            )
        except Exception as exc:
            rec.status = "failed"
            rec.completed_at = datetime.now(UTC)
            rec.error = redact_text(str(exc), secrets=secret_literals) or type(exc).__name__
            logger.warning("Report job %s failed: %s", rec.id, rec.error)
            self._publish(
                rec,
                SSEMessage(
                    event="error",
                    data={"job_id": rec.id, "status": "failed", "error": rec.error},
                ),
                terminal=True,
            )
        finally:
            work.credentials.clear()
            self.rate_limiter.release_job_slot(rec.client_ip)
