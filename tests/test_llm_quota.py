import logging
from datetime import date

import pytest

from app.db.llm_store import InMemoryLLMStore
from app.llm.exceptions import QuotaExceeded
from app.llm.quota import DailyQuotaGuard, RPMLimiter


def test_daily_quota_warns_at_80_percent_and_blocks_at_limit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryLLMStore()
    guard = DailyQuotaGuard(store, daily_limit=5, date_fn=lambda: date(2026, 3, 1))

    with caplog.at_level(logging.WARNING):
        for expected in (1, 2, 3):
            assert guard.check_and_consume() == expected
        assert not caplog.records

        assert guard.check_and_consume() == 4
        assert any("4/5" in rec.message for rec in caplog.records)
        assert guard.remaining_today() == 1

        assert guard.check_and_consume() == 5
        assert guard.remaining_today() == 0

    with pytest.raises(QuotaExceeded, match=r"5/5"):
        guard.check_and_consume()


def test_daily_quota_resets_on_new_utc_day() -> None:
    store = InMemoryLLMStore()
    current_day = [date(2026, 3, 1)]
    guard = DailyQuotaGuard(store, daily_limit=1, date_fn=lambda: current_day[0])

    assert guard.check_and_consume() == 1
    with pytest.raises(QuotaExceeded):
        guard.check_and_consume()

    current_day[0] = date(2026, 3, 2)
    assert guard.remaining_today() == 1
    assert guard.check_and_consume() == 1


def test_rpm_limiter_sleeps_when_window_full() -> None:
    now = [100.0]
    slept: list[float] = []

    def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    limiter = RPMLimiter(
        rpm_limit=2,
        window_seconds=60.0,
        clock_fn=lambda: now[0],
        sleep_fn=fake_sleep,
    )

    limiter.acquire()
    now[0] = 110.0
    limiter.acquire()
    now[0] = 120.0
    limiter.acquire()

    assert slept == [40.0]
