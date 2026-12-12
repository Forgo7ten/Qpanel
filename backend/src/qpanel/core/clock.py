"""Exchange timezone-aware clock discipline (`MarketClock`) and JSON numeric sanitizer."""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from qpanel.domain.models import Market

MARKET_TIMEZONES: dict[Market, ZoneInfo] = {
    Market.SH: ZoneInfo("Asia/Shanghai"),
    Market.SZ: ZoneInfo("Asia/Shanghai"),
    Market.BJ: ZoneInfo("Asia/Shanghai"),
    Market.HK: ZoneInfo("Asia/Hong_Kong"),
    Market.US: ZoneInfo("America/New_York"),
}

CN_MORNING_START = time(9, 25, 0)
CN_MORNING_END = time(11, 30, 59)
CN_AFTERNOON_START = time(13, 0, 0)
CN_AFTERNOON_END = time(15, 5, 59)
CN_EOD_READY_TIME = time(15, 20, 0)
CN_EVENING_REVIEW_TIME = time(20, 0, 0)


class MarketClock:
    """Centralized market-aware clock preventing naive local timezone bugs on UTC servers."""

    def __init__(self, utc_now_fn: Callable[[], datetime] | None = None) -> None:
        self._utc_now_fn = utc_now_fn or (lambda: datetime.now(UTC))

    def now_utc(self) -> datetime:
        dt = self._utc_now_fn()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)

    def market_now(self, market: Market = Market.SH) -> datetime:
        tz = MARKET_TIMEZONES[market]
        return self.now_utc().astimezone(tz)

    def market_today(self, market: Market = Market.SH) -> date:
        return self.market_now(market).date()

    def is_cn_intraday_window(self, now_utc: datetime | None = None) -> bool:
        """Return True only within 09:25:00-11:30:59 or 13:00:00-15:05:59 Asia/Shanghai Mon-Fri.

        Strictly blocks 09:15-09:24 pre-market cancelable call auction noise.
        """
        dt = (now_utc or self.now_utc()).astimezone(MARKET_TIMEZONES[Market.SH])
        if dt.weekday() >= 5:
            return False
        current_time = dt.time()
        return (CN_MORNING_START <= current_time <= CN_MORNING_END) or (
            CN_AFTERNOON_START <= current_time <= CN_AFTERNOON_END
        )

    def is_cn_after_close(self, now_utc: datetime | None = None) -> bool:
        dt = (now_utc or self.now_utc()).astimezone(MARKET_TIMEZONES[Market.SH])
        if dt.weekday() >= 5:
            return False
        return dt.time() >= CN_EOD_READY_TIME

    def is_cn_evening_review(self, now_utc: datetime | None = None) -> bool:
        dt = (now_utc or self.now_utc()).astimezone(MARKET_TIMEZONES[Market.SH])
        if dt.weekday() >= 5:
            return False
        return dt.time() >= CN_EVENING_REVIEW_TIME


FLOAT_EPSILON = 1e-8


def finite_or_none(value: float | int | Decimal | None, digits: int | None = 4) -> float | None:
    """Convert non-finite NaN / ±Inf values into None so JSON serialization never crashes."""
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric):
        return None
    return round(numeric, digits) if digits is not None else numeric


def sanitize_json_payload(payload: Any) -> Any:
    """Recursively sanitize nested dicts/lists/tuples for strict RFC 8259 JSON compliance."""
    if payload is None or isinstance(payload, (str, bool, int)):
        return payload
    if isinstance(payload, (float, Decimal)):
        return finite_or_none(payload, digits=None)
    if isinstance(payload, (date, datetime)):
        return payload.isoformat()
    if isinstance(payload, dict):
        return {str(k): sanitize_json_payload(v) for k, v in payload.items()}
    if isinstance(payload, (list, tuple)):
        return [sanitize_json_payload(item) for item in payload]
    return payload
