import logging
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, date, datetime

from app.db.llm_store import LLMStore
from app.llm.exceptions import QuotaExceeded

logger = logging.getLogger(__name__)


def _utc_today() -> date:
    return datetime.now(UTC).date()


class DailyQuotaGuard:
    def __init__(
        self,
        store: LLMStore,
        *,
        daily_limit: int = 50,
        warn_ratio: float = 0.8,
        date_fn: Callable[[], date] = _utc_today,
    ) -> None:
        if daily_limit < 1:
            raise ValueError("daily_limit must be >= 1")
        self._store = store
        self.daily_limit = daily_limit
        self._warn_ratio = warn_ratio
        self._date_fn = date_fn

    def today(self) -> date:
        return self._date_fn()

    def used_today(self) -> int:
        return self._store.get_daily_count(self.today())

    def remaining_today(self) -> int:
        return max(0, self.daily_limit - self.used_today())

    def check_and_consume(self) -> int:
        day = self.today()
        current = self._store.get_daily_count(day)
        if current >= self.daily_limit:
            raise QuotaExceeded(
                f"Daily LLM quota exceeded ({current}/{self.daily_limit} requests on {day})."
            )
        updated = self._store.increment_daily_count(day, 1)
        if updated / self.daily_limit >= self._warn_ratio:
            logger.warning(
                "LLM daily quota warning: %d/%d requests used on %s",
                updated,
                self.daily_limit,
                day.isoformat(),
            )
        return updated


class RPMLimiter:
    def __init__(
        self,
        *,
        rpm_limit: int = 20,
        window_seconds: float = 60.0,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if rpm_limit < 1:
            raise ValueError("rpm_limit must be >= 1")
        self.rpm_limit = rpm_limit
        self._window = window_seconds
        self._clock = clock_fn
        self._sleep = sleep_fn
        self._timestamps: deque[float] = deque()

    def acquire(self) -> None:
        now = self._clock()
        self._prune(now)
        if len(self._timestamps) >= self.rpm_limit:
            wait = self._window - (now - self._timestamps[0])
            if wait > 0:
                self._sleep(wait)
            now = self._clock()
            self._prune(now)
        self._timestamps.append(now)

    def _prune(self, now: float) -> None:
        cutoff = now - self._window
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()
