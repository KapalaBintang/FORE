from __future__ import annotations

import contextvars
import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import BaseModel, Field

from app.obs.pricing import CostEstimate, ModelPrice, estimate_generation_cost, load_price_table
from app.obs.redact import collect_settings_secrets, make_langfuse_mask_fn, redact_payload

if TYPE_CHECKING:
    from app.config import Settings

logger = logging.getLogger(__name__)


@dataclass
class GenerationScope:
    name: str
    metadata: dict[str, Any] = field(default_factory=dict)
    recorded: bool = False


ObservationType = Literal["span", "agent", "tool", "retriever", "generation", "chain"]


class TracingConfig(BaseModel):
    enabled: bool = False
    capture_content: bool = False
    host: str | None = None
    public_key: str | None = None
    secret_key: str | None = None
    environment: str = "local"
    release: str | None = None
    extra_secrets: list[str] = Field(default_factory=list)

    @property
    def is_active(self) -> bool:
        return bool(self.enabled and self.host and self.public_key and self.secret_key)


@dataclass
class RunStats:
    """Lightweight per-run counters collected whether Langfuse is enabled or disabled."""

    tool_calls_total: int = 0
    tool_errors_total: int = 0
    llm_generations: int = 0
    llm_requests_total: int = 0
    llm_cache_hits: int = 0
    prompt_tokens_total: int = 0
    completion_tokens_total: int = 0
    actual_cost_usd_total: float = 0.0
    hypothetical_cost_usd_total: float | None = None
    trace_id: str | None = None

    def reset(self) -> None:
        self.tool_calls_total = 0
        self.tool_errors_total = 0
        self.llm_generations = 0
        self.llm_requests_total = 0
        self.llm_cache_hits = 0
        self.prompt_tokens_total = 0
        self.completion_tokens_total = 0
        self.actual_cost_usd_total = 0.0
        self.hypothetical_cost_usd_total = None
        self.trace_id = None


@dataclass
class InMemorySpanRecord:
    """Captured span/generation payload used by tests and offline trace inspection."""

    name: str
    as_type: ObservationType
    trace_id: str
    parent_span_id: str | None = None
    span_id: str = ""
    input: Any = None
    output: Any = None
    metadata: dict[str, Any] = field(default_factory=dict)
    model: str | None = None
    usage_details: dict[str, int] | None = None
    cost_details: dict[str, float] | None = None
    level: str | None = None
    status_message: str | None = None


class TraceBackend(Protocol):
    """Minimal backend surface needed by ReportTracer (satisfied by Langfuse or in-memory fake)."""

    @contextmanager
    def start_root_trace(
        self,
        *,
        name: str,
        session_id: str | None,
        tags: Sequence[str],
        input_data: Any,
        metadata: Mapping[str, Any],
    ) -> Iterator[tuple[str, str, Callable[[Any, Mapping[str, Any] | None], None]]]: ...

    def record_observation(
        self,
        *,
        name: str,
        as_type: ObservationType,
        input_data: Any = None,
        output_data: Any = None,
        metadata: Mapping[str, Any] | None = None,
        model: str | None = None,
        usage_details: Mapping[str, int] | None = None,
        cost_details: Mapping[str, float] | None = None,
        level: str | None = None,
        status_message: str | None = None,
    ) -> None: ...

    def make_langchain_callbacks(
        self,
        *,
        trace_id: str | None,
        parent_span_id: str | None,
    ) -> list[Any]: ...

    def flush(self) -> None: ...


class InMemoryTraceBackend:
    """In-memory TraceBackend for deterministic tests without network or Langfuse server."""

    def __init__(self, *, callback_factory: Callable[[str | None, str | None], Any] | None = None):
        self.records: list[InMemorySpanRecord] = []
        self.flushed: int = 0
        self._seq = 0
        self._active_trace_id: str | None = None
        self._active_root_id: str | None = None
        self._callback_factory = callback_factory

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq:04d}"

    @contextmanager
    def start_root_trace(
        self,
        *,
        name: str,
        session_id: str | None,
        tags: Sequence[str],
        input_data: Any,
        metadata: Mapping[str, Any],
    ) -> Iterator[tuple[str, str, Callable[[Any, Mapping[str, Any] | None], None]]]:
        trace_id = self._next_id("trace")
        root_id = self._next_id("span")
        rec = InMemorySpanRecord(
            name=name,
            as_type="agent",
            trace_id=trace_id,
            span_id=root_id,
            input=input_data,
            metadata={
                **dict(metadata),
                "session_id": session_id,
                "tags": list(tags),
            },
        )
        self.records.append(rec)
        prev_trace = self._active_trace_id
        prev_root = self._active_root_id
        self._active_trace_id = trace_id
        self._active_root_id = root_id

        def _update_root(output_data: Any, extra_meta: Mapping[str, Any] | None = None) -> None:
            rec.output = output_data
            if extra_meta:
                rec.metadata = {**rec.metadata, **dict(extra_meta)}

        try:
            yield trace_id, root_id, _update_root
        finally:
            self._active_trace_id = prev_trace
            self._active_root_id = prev_root

    def record_observation(
        self,
        *,
        name: str,
        as_type: ObservationType,
        input_data: Any = None,
        output_data: Any = None,
        metadata: Mapping[str, Any] | None = None,
        model: str | None = None,
        usage_details: Mapping[str, int] | None = None,
        cost_details: Mapping[str, float] | None = None,
        level: str | None = None,
        status_message: str | None = None,
    ) -> None:
        self.records.append(
            InMemorySpanRecord(
                name=name,
                as_type=as_type,
                trace_id=self._active_trace_id or "detached",
                parent_span_id=self._active_root_id,
                span_id=self._next_id("span"),
                input=input_data,
                output=output_data,
                metadata=dict(metadata or {}),
                model=model,
                usage_details=dict(usage_details) if usage_details is not None else None,
                cost_details=dict(cost_details) if cost_details is not None else None,
                level=level,
                status_message=status_message,
            )
        )

    def make_langchain_callbacks(
        self,
        *,
        trace_id: str | None,
        parent_span_id: str | None,
    ) -> list[Any]:
        if self._callback_factory is None:
            return []
        cb = self._callback_factory(trace_id, parent_span_id)
        return [cb] if cb is not None else []

    def flush(self) -> None:
        self.flushed += 1


class LangfuseTraceBackend:
    """Thin adapter over Langfuse Python SDK v5 (Langfuse + langfuse.langchain.CallbackHandler)."""

    def __init__(
        self,
        config: TracingConfig,
        *,
        mask_fn: Callable[..., Any] | None = None,
    ) -> None:
        from app.extras import require_extra

        langfuse_mod = require_extra("langfuse", "obs", feature="Langfuse tracing")
        Langfuse = langfuse_mod.Langfuse

        self._config = config
        self._client = Langfuse(
            public_key=config.public_key,
            secret_key=config.secret_key,
            host=config.host,
            environment=config.environment,
            release=config.release,
            mask=mask_fn,
        )

    @contextmanager
    def start_root_trace(
        self,
        *,
        name: str,
        session_id: str | None,
        tags: Sequence[str],
        input_data: Any,
        metadata: Mapping[str, Any],
    ) -> Iterator[tuple[str, str, Callable[[Any, Mapping[str, Any] | None], None]]]:
        from langfuse import propagate_attributes

        with ExitStack() as stack:
            root = stack.enter_context(
                self._client.start_as_current_observation(
                    name=name,
                    as_type="agent",
                    input=input_data,
                    metadata=dict(metadata),
                )
            )
            stack.enter_context(
                propagate_attributes(
                    session_id=session_id,
                    trace_name=name,
                    tags=list(tags),
                )
            )
            trace_id = str(getattr(root, "trace_id", "") or "")
            span_id = str(getattr(root, "id", "") or "")

            def _update_root(output_data: Any, extra_meta: Mapping[str, Any] | None = None) -> None:
                try:
                    kwargs: dict[str, Any] = {"output": output_data}
                    if extra_meta:
                        kwargs["metadata"] = dict(extra_meta)
                    root.update(**kwargs)
                except Exception as exc:
                    logger.warning("Failed to update Langfuse root observation: %s", exc)

            yield trace_id, span_id, _update_root

    def record_observation(
        self,
        *,
        name: str,
        as_type: ObservationType,
        input_data: Any = None,
        output_data: Any = None,
        metadata: Mapping[str, Any] | None = None,
        model: str | None = None,
        usage_details: Mapping[str, int] | None = None,
        cost_details: Mapping[str, float] | None = None,
        level: str | None = None,
        status_message: str | None = None,
    ) -> None:
        try:
            kwargs: dict[str, Any] = {
                "name": name,
                "as_type": as_type,
                "input": input_data,
                "output": output_data,
                "metadata": dict(metadata) if metadata else None,
            }
            if model is not None:
                kwargs["model"] = model
            if usage_details is not None:
                kwargs["usage_details"] = dict(usage_details)
            if cost_details is not None:
                kwargs["cost_details"] = dict(cost_details)
            if level is not None:
                kwargs["level"] = level
            if status_message is not None:
                kwargs["status_message"] = status_message
            obs = self._client.start_observation(**kwargs)
            obs.end()
        except Exception as exc:
            logger.warning("Failed to record Langfuse observation %r: %s", name, exc)

    def make_langchain_callbacks(
        self,
        *,
        trace_id: str | None,
        parent_span_id: str | None,
    ) -> list[Any]:
        try:
            from langfuse.langchain import CallbackHandler
            from langfuse.types import TraceContext

            trace_ctx: TraceContext | None = None
            if trace_id:
                if parent_span_id:
                    trace_ctx = {"trace_id": trace_id, "parent_span_id": parent_span_id}
                else:
                    trace_ctx = {"trace_id": trace_id}
            handler = CallbackHandler(
                public_key=self._config.public_key,
                trace_context=trace_ctx,
            )
            return [handler]
        except Exception as exc:
            logger.warning("Failed to build Langfuse CallbackHandler: %s", exc)
            return []

    def flush(self) -> None:
        try:
            self._client.flush()
        except Exception as exc:
            logger.warning("Failed to flush Langfuse client: %s", exc)


class ReportTracer:
    """Thin optional tracing wrapper emitting one trace per report and structured step spans."""

    def __init__(
        self,
        *,
        backend: TraceBackend | None = None,
        sanitize_fn: Callable[[Any], Any] | None = None,
        price_table: Mapping[str, ModelPrice] | None = None,
        secrets: Sequence[str] = (),
        capture_content: bool = False,
    ) -> None:
        self._backend = backend
        self._capture_content = bool(capture_content)
        self._secrets: tuple[str, ...] = tuple(s for s in secrets if s and len(s) >= 4)
        self._sanitize = sanitize_fn or (lambda value: redact_payload(value, secrets=self._secrets))
        self._price_table: dict[str, ModelPrice] = (
            dict(price_table) if price_table is not None else load_price_table()
        )
        self.stats = RunStats()
        self._in_report_trace = False
        self._active_trace_id: str | None = None
        self._active_root_span_id: str | None = None
        self._update_root_fn: Callable[[Any, Mapping[str, Any] | None], None] | None = None
        self._langchain_callbacks: list[Any] = []

    @property
    def capture_content(self) -> bool:
        return self._capture_content

    @property
    def price_table(self) -> dict[str, ModelPrice]:
        return dict(self._price_table)

    @contextmanager
    def generation_scope(
        self,
        name: str,
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> Iterator[GenerationScope]:
        scope = GenerationScope(name=name, metadata=dict(metadata or {}))
        token = _ACTIVE_GENERATION_SCOPE.set(scope)
        try:
            yield scope
        finally:
            _ACTIVE_GENERATION_SCOPE.reset(token)

    def current_generation_scope(self) -> GenerationScope | None:
        return _ACTIVE_GENERATION_SCOPE.get()

    def estimate_cost(
        self,
        model: str,
        *,
        prompt_tokens: int,
        completion_tokens: int,
    ) -> CostEstimate:
        return estimate_generation_cost(
            model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            price_table=self._price_table,
        )

    @property
    def enabled(self) -> bool:
        return self._backend is not None

    @property
    def trace_id(self) -> str | None:
        return self._active_trace_id

    @property
    def in_report_trace(self) -> bool:
        return self._in_report_trace

    def get_langchain_callbacks(self) -> list[Any]:
        return list(self._langchain_callbacks)

    def _clean(self, value: Any) -> Any:
        return self._sanitize(value)

    @contextmanager
    def report_trace(
        self,
        *,
        package: str,
        from_version: str,
        to_version: str,
        mode: str = "agent",
        thread_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> Iterator[ReportTracer]:
        """Open a single report-scoped trace (re-entrant safe; no-op backend when disabled)."""
        if self._in_report_trace:
            yield self
            return

        self.stats.reset()
        self._in_report_trace = True
        self._active_trace_id = None
        self._active_root_span_id = None
        self._update_root_fn = None
        self._langchain_callbacks = []

        token = _ACTIVE_TRACER.set(self)
        trace_name = f"report:{package}:{from_version}->{to_version}"
        root_input = self._clean(
            {
                "package": package,
                "from_version": from_version,
                "to_version": to_version,
                "mode": mode,
            }
        )
        root_meta = self._clean(
            {
                "package": package,
                "version_window": f"{from_version}..{to_version}",
                "mode": mode,
                "thread_id": thread_id,
                **dict(metadata or {}),
            }
        )

        try:
            if self._backend is None:
                yield self
                return

            with self._backend.start_root_trace(
                name=trace_name,
                session_id=thread_id,
                tags=[mode, package],
                input_data=root_input,
                metadata=root_meta,
            ) as (trace_id, root_span_id, update_root):
                self._active_trace_id = trace_id or None
                self._active_root_span_id = root_span_id or None
                self.stats.trace_id = self._active_trace_id
                self._update_root_fn = update_root
                self._langchain_callbacks = self._backend.make_langchain_callbacks(
                    trace_id=self._active_trace_id,
                    parent_span_id=self._active_root_span_id,
                )
                yield self
        finally:
            if self._backend is not None:
                self._backend.flush()
            self._in_report_trace = False
            self._langchain_callbacks = []
            self._update_root_fn = None
            _ACTIVE_TRACER.reset(token)

    def finish_report(
        self,
        *,
        verdict: str,
        stop_reason: str,
        findings_count: int,
        deterministic_findings: int,
        llm_findings: int,
        total_requests: int,
        total_tokens: int,
        total_elapsed_ms: float,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        if self._update_root_fn is None:
            return
        output = self._clean(
            {
                "verdict": verdict,
                "stop_reason": stop_reason,
                "findings_count": findings_count,
                "deterministic_findings": deterministic_findings,
                "llm_findings": llm_findings,
                "total_requests": total_requests,
                "total_tokens": total_tokens,
                "total_elapsed_ms": round(total_elapsed_ms, 2),
                "tool_calls_total": self.stats.tool_calls_total,
                "tool_errors_total": self.stats.tool_errors_total,
                "actual_cost_usd": round(self.stats.actual_cost_usd_total, 8),
                "hypothetical_cost_usd": (
                    round(self.stats.hypothetical_cost_usd_total, 8)
                    if self.stats.hypothetical_cost_usd_total is not None
                    else None
                ),
            }
        )
        cleaned_meta = self._clean(dict(metadata)) if metadata else None
        self._update_root_fn(output, cleaned_meta)

    def record_planning(
        self,
        *,
        package: str,
        from_version: str,
        to_version: str,
        tasks: Sequence[Mapping[str, Any]],
        budgets: Mapping[str, Any] | None = None,
    ) -> None:
        if self._backend is None:
            return
        if self._capture_content:
            output_payload: dict[str, Any] = {
                "planned_tasks": list(tasks),
                "task_count": len(tasks),
            }
        else:
            output_payload = {
                "task_count": len(tasks),
                "sources": [t.get("source") for t in tasks],
                "tools": [t.get("tool_name") for t in tasks],
            }
        self._backend.record_observation(
            name="planning",
            as_type="span",
            input_data=self._clean(
                {
                    "package": package,
                    "from_version": from_version,
                    "to_version": to_version,
                    "budgets": dict(budgets or {}),
                }
            ),
            output_data=self._clean(output_payload),
        )

    def record_tool_call(
        self,
        *,
        tool_name: str,
        arguments: Mapping[str, Any],
        ok: bool,
        elapsed_ms: float,
        attempt: int = 1,
        item_count: int | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        self.stats.tool_calls_total += 1
        if not ok:
            self.stats.tool_errors_total += 1
        if self._backend is None:
            return
        output: dict[str, Any] = {
            "ok": ok,
            "elapsed_ms": round(max(0.0, elapsed_ms), 2),
            "attempt": attempt,
        }
        if item_count is not None:
            output["item_count"] = item_count
        if error_code is not None:
            output["error_code"] = error_code

        if self._capture_content:
            input_payload: dict[str, Any] = dict(arguments)
            if error_message is not None:
                output["error_message"] = error_message
            status_msg = self._clean(error_message) if error_message else None
        else:
            safe_keys = ("package", "from_version", "to_version", "view", "limit")
            input_payload = {k: arguments[k] for k in safe_keys if k in arguments}
            input_payload["arg_count"] = len(arguments)
            input_payload["has_query"] = bool(arguments.get("query"))
            input_payload["has_cursor"] = bool(arguments.get("cursor"))
            status_msg = error_code if not ok else None

        self._backend.record_observation(
            name=f"tool:{tool_name}",
            as_type="tool",
            input_data=self._clean(input_payload),
            output_data=self._clean(output),
            level="ERROR" if not ok else "DEFAULT",
            status_message=status_msg,
        )

    def record_retrieval(
        self,
        *,
        query: str,
        mode: str,
        index_name: str,
        package: str,
        version_window: str,
        chunks: Sequence[Mapping[str, Any]],
        elapsed_ms: float,
    ) -> None:
        if self._backend is None:
            return
        if self._capture_content:
            in_payload: dict[str, Any] = {
                "query": query,
                "mode": mode,
                "index_name": index_name,
                "package": package,
                "version_window": version_window,
            }
            chunk_rows = list(chunks)
        else:
            in_payload = {
                "query_chars": len(query),
                "mode": mode,
                "index_name": index_name,
                "package": package,
                "version_window": version_window,
            }
            chunk_rows = [
                {
                    "rank": c.get("rank"),
                    "chunk_id": c.get("chunk_id"),
                    "source_type": c.get("source_type"),
                    "score": c.get("score"),
                }
                for c in chunks
            ]
        self._backend.record_observation(
            name="retrieval",
            as_type="retriever",
            input_data=self._clean(in_payload),
            output_data=self._clean(
                {
                    "chunk_count": len(chunks),
                    "chunks": chunk_rows,
                    "elapsed_ms": round(max(0.0, elapsed_ms), 2),
                }
            ),
        )

    def record_reranking(
        self,
        *,
        query: str,
        model_name: str,
        before: Sequence[Mapping[str, Any]],
        after: Sequence[Mapping[str, Any]],
        elapsed_ms: float,
        truncated_pairs: int = 0,
    ) -> None:
        if self._backend is None:
            return
        if self._capture_content:
            before_rows = list(before)
            after_rows = list(after)
            in_payload: dict[str, Any] = {
                "query": query,
                "model_name": model_name,
                "candidate_count": len(before),
                "before_order": before_rows,
            }
        else:
            before_rows = [
                {
                    "rank": c.get("rank"),
                    "chunk_id": c.get("chunk_id"),
                    "source_type": c.get("source_type"),
                    "score": c.get("score"),
                }
                for c in before
            ]
            after_rows = [
                {
                    "rank": c.get("rank"),
                    "chunk_id": c.get("chunk_id"),
                    "source_type": c.get("source_type"),
                    "score": c.get("score"),
                }
                for c in after
            ]
            in_payload = {
                "query_chars": len(query),
                "model_name": model_name,
                "candidate_count": len(before),
                "before_order": before_rows,
            }
        self._backend.record_observation(
            name="reranking",
            as_type="retriever",
            input_data=self._clean(in_payload),
            output_data=self._clean(
                {
                    "returned_count": len(after),
                    "after_order": after_rows,
                    "elapsed_ms": round(max(0.0, elapsed_ms), 2),
                    "truncated_pairs": truncated_pairs,
                }
            ),
        )

    def record_signals(
        self,
        *,
        package: str,
        version_window: str,
        findings: Sequence[Mapping[str, Any]],
        signals_seen: int,
        signals_total: int,
        capped: bool,
        unavailable_reason: str | None = None,
    ) -> None:
        if self._backend is None:
            return
        if self._capture_content:
            out_payload: dict[str, Any] = {
                "signals_seen": signals_seen,
                "signals_total": signals_total,
                "capped": capped,
                "unavailable_reason": unavailable_reason,
                "findings": list(findings),
            }
            status_msg = self._clean(unavailable_reason) if unavailable_reason else None
        else:
            out_payload = {
                "signals_seen": signals_seen,
                "signals_total": signals_total,
                "capped": capped,
                "finding_count": len(findings),
                "status": "unavailable" if unavailable_reason else "ok",
            }
            status_msg = "signals_unavailable" if unavailable_reason else None
        self._backend.record_observation(
            name="signals",
            as_type="span",
            input_data=self._clean(
                {
                    "package": package,
                    "version_window": version_window,
                }
            ),
            output_data=self._clean(out_payload),
            level="WARNING" if unavailable_reason else "DEFAULT",
            status_message=status_msg,
        )

    def record_generation(
        self,
        *,
        name: str | None = None,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        output_text: str,
        prompt_tokens: int,
        completion_tokens: int,
        requests_made: int,
        latency_s: float,
        cache_hit: bool,
        actual_cost_usd: float | None = None,
        hypothetical_cost_usd: float | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> CostEstimate:
        scope = _ACTIVE_GENERATION_SCOPE.get()
        resolved_name = name or (scope.name if scope is not None else "llm_generation")
        merged_meta: dict[str, Any] = {}
        if scope is not None:
            merged_meta.update(scope.metadata)
            scope.recorded = True
        if metadata:
            merged_meta.update(metadata)

        estimate = self.estimate_cost(
            model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
        eff_actual = (
            estimate.actual_cost_usd if actual_cost_usd is None else max(0.0, actual_cost_usd)
        )
        eff_hypo = (
            estimate.hypothetical_cost_usd
            if hypothetical_cost_usd is None
            else max(0.0, hypothetical_cost_usd)
        )

        self.stats.llm_generations += 1
        self.stats.llm_requests_total += max(0, requests_made)
        if cache_hit:
            self.stats.llm_cache_hits += 1
        self.stats.prompt_tokens_total += max(0, prompt_tokens)
        self.stats.completion_tokens_total += max(0, completion_tokens)
        if eff_actual is not None:
            self.stats.actual_cost_usd_total += eff_actual
        if eff_hypo is not None:
            self.stats.hypothetical_cost_usd_total = (
                self.stats.hypothetical_cost_usd_total or 0.0
            ) + eff_hypo

        if self._backend is None:
            return estimate
        total_tokens = max(0, prompt_tokens) + max(0, completion_tokens)
        gen_meta = {
            "requests_made": requests_made,
            "cache_hit": cache_hit,
            "latency_ms": round(max(0.0, latency_s) * 1000.0, 2),
            "actual_cost_usd": round(eff_actual, 8) if eff_actual is not None else None,
            "hypothetical_cost_usd": round(eff_hypo, 8) if eff_hypo is not None else None,
            "hypothetical_cost_status": "computed" if eff_hypo is not None else "unknown",
            "price_table_key": estimate.matched_price_key,
            "input_per_1m_usd": estimate.input_per_1m_usd,
            "output_per_1m_usd": estimate.output_per_1m_usd,
            "price_source": estimate.price_source,
            "price_as_of": estimate.price_as_of,
            "content_captured": self._capture_content,
            **merged_meta,
        }
        if self._capture_content:
            gen_input: Any = self._clean(list(messages))
            gen_output: Any = self._clean(output_text)
        else:
            gen_input = {
                "message_count": len(messages),
                "content_captured": False,
            }
            gen_output = {
                "output_chars": len(output_text),
                "content_captured": False,
            }
        self._backend.record_observation(
            name=resolved_name,
            as_type="generation",
            model=model,
            input_data=gen_input,
            output_data=gen_output,
            usage_details={
                "input": max(0, prompt_tokens),
                "output": max(0, completion_tokens),
                "total": total_tokens,
            },
            cost_details={"total": round(eff_actual, 8)} if eff_actual is not None else None,
            metadata=self._clean(gen_meta),
        )
        return estimate


class NullReportTracer(ReportTracer):
    """Disabled tracer: tracks lightweight local RunStats with zero Langfuse calls or network."""

    def __init__(
        self,
        *,
        price_table: Mapping[str, ModelPrice] | None = None,
        capture_content: bool = False,
    ) -> None:
        super().__init__(
            backend=None,
            price_table=price_table,
            capture_content=capture_content,
        )


_ACTIVE_TRACER: contextvars.ContextVar[ReportTracer | None] = contextvars.ContextVar(
    "repo_analyst_active_tracer",
    default=None,
)
_ACTIVE_GENERATION_SCOPE: contextvars.ContextVar[GenerationScope | None] = contextvars.ContextVar(
    "repo_analyst_generation_scope",
    default=None,
)


def get_current_tracer() -> ReportTracer:
    active = _ACTIVE_TRACER.get()
    if active is not None:
        return active
    return NullReportTracer()


@contextmanager
def use_tracer(tracer: ReportTracer) -> Iterator[ReportTracer]:
    token = _ACTIVE_TRACER.set(tracer)
    try:
        yield tracer
    finally:
        _ACTIVE_TRACER.reset(token)


def create_tracer_from_settings(
    settings: Settings,
    *,
    extra_secrets: Sequence[str] = (),
) -> ReportTracer:
    """Create a ReportTracer from Settings; returns NullReportTracer when disabled."""
    try:
        price_table = load_price_table(overrides_json=settings.langfuse_pricing_json)
    except ValueError as exc:
        logger.warning("%s; falling back to default price table.", exc)
        price_table = load_price_table()

    secret_key = (
        settings.langfuse_secret_key.get_secret_value()
        if settings.langfuse_secret_key is not None
        else None
    )
    all_secrets = [*collect_settings_secrets(settings), *extra_secrets]
    config = TracingConfig(
        enabled=settings.langfuse_enabled,
        capture_content=settings.langfuse_capture_content,
        host=settings.langfuse_host,
        public_key=settings.langfuse_public_key,
        secret_key=secret_key,
        extra_secrets=all_secrets,
    )
    if not config.is_active:
        if config.enabled:
            logger.warning(
                "LANGFUSE_ENABLED=true but LANGFUSE_HOST, LANGFUSE_PUBLIC_KEY, or "
                "LANGFUSE_SECRET_KEY is missing; running with tracing disabled."
            )
        return NullReportTracer(
            price_table=price_table,
            capture_content=config.capture_content,
        )

    try:
        backend = LangfuseTraceBackend(
            config,
            mask_fn=make_langfuse_mask_fn(
                all_secrets,
                capture_content=config.capture_content,
            ),
        )
    except Exception as exc:
        logger.warning("Failed to initialize Langfuse client (%s); tracing disabled.", exc)
        return NullReportTracer(
            price_table=price_table,
            capture_content=config.capture_content,
        )
    return ReportTracer(
        backend=backend,
        price_table=price_table,
        secrets=all_secrets,
        capture_content=config.capture_content,
    )
