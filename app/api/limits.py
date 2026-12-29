from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable


class RateLimitError(RuntimeError):
    """Raised when a client exceeds per-IP request rate or concurrent job caps."""

    def __init__(self, code: str, message: str, *, retry_after_s: int = 10) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after_s = max(1, int(retry_after_s))


class IPRateLimiter:
    """Thread-safe sliding-window per-IP rate limiter plus per-IP/global concurrency caps."""

    def __init__(
        self,
        *,
        max_requests_per_window: int = 10,
        window_seconds: float = 60.0,
        max_concurrent_per_ip: int = 2,
        max_concurrent_global: int = 8,
        clock_fn: Callable[[], float] = time.monotonic,
        max_tracked_ips: int = 4096,
    ) -> None:
        self._max_requests = max(1, max_requests_per_window)
        self._window_seconds = max(1.0, window_seconds)
        self._max_concurrent_per_ip = max(1, max_concurrent_per_ip)
        self._max_concurrent_global = max(1, max_concurrent_global)
        self._clock = clock_fn
        self._max_tracked_ips = max(8, max_tracked_ips)
        self._lock = threading.Lock()
        self._timestamps_by_ip: dict[str, deque[float]] = {}
        self._active_by_ip: dict[str, int] = {}
        self._active_global: int = 0

    @property
    def active_global(self) -> int:
        with self._lock:
            return self._active_global

    def active_for_ip(self, ip: str) -> int:
        with self._lock:
            return self._active_by_ip.get(ip, 0)

    def _prune_stale_ips_locked(self, cutoff: float) -> None:
        stale_keys = [
            key
            for key, dq in self._timestamps_by_ip.items()
            if self._active_by_ip.get(key, 0) == 0 and (not dq or dq[-1] <= cutoff)
        ]
        for key in stale_keys:
            self._timestamps_by_ip.pop(key, None)

    def acquire_job_slot(self, ip: str) -> None:
        """Validate per-IP RPM and active-job caps and reserve one active slot."""
        now = self._clock()
        with self._lock:
            cutoff = now - self._window_seconds
            if len(self._timestamps_by_ip) > self._max_tracked_ips:
                self._prune_stale_ips_locked(cutoff)
            bucket = self._timestamps_by_ip.setdefault(ip, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self._max_requests:
                retry_after = int(max(1.0, self._window_seconds - (now - bucket[0])) + 0.999)
                raise RateLimitError(
                    "rate_limited",
                    f"Per-IP rate limit exceeded ({self._max_requests} requests per "
                    f"{int(self._window_seconds)}s).",
                    retry_after_s=retry_after,
                )

            ip_active = self._active_by_ip.get(ip, 0)
            if ip_active >= self._max_concurrent_per_ip:
                raise RateLimitError(
                    "ip_concurrency_limit",
                    f"Too many concurrent jobs for this IP (max {self._max_concurrent_per_ip}).",
                    retry_after_s=5,
                )

            if self._active_global >= self._max_concurrent_global:
                raise RateLimitError(
                    "server_concurrency_limit",
                    f"Server concurrent job limit reached (max {self._max_concurrent_global}).",
                    retry_after_s=5,
                )

            bucket.append(now)
            self._active_by_ip[ip] = ip_active + 1
            self._active_global += 1

    def release_job_slot(self, ip: str) -> None:
        """Release a previously reserved job slot when a job finishes or fails."""
        with self._lock:
            cur = self._active_by_ip.get(ip, 0)
            if cur <= 1:
                self._active_by_ip.pop(ip, None)
            else:
                self._active_by_ip[ip] = cur - 1
            self._active_global = max(0, self._active_global - 1)
