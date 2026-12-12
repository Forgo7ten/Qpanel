"""Explicit pluggable contracts (`Ports`) and Tongdaxin-standard intermediate canonical formats."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Protocol

from qpanel.domain.models import (
    AdjustMode,
    DividendRecord,
    KlineBarData,
    Market,
    QuoteTick,
    SecurityMeta,
    Timeframe,
)


class ProviderError(RuntimeError):
    """Base error raised by market data adapters."""


class ProviderUnavailableError(ProviderError):
    """Upstream market data endpoint is unreachable or timed out."""


class InvalidProviderDataError(ProviderError):
    """Upstream returned malformed or conflicting data for a symbol."""


# --- Tongdaxin-Standard Intermediate Canonical Schema ---
# Any upstream feed (eltdx, mootdx, C++ gateway, EastMoney, or broker SDK) only needs to emit
# these 4 canonical records using Tongdaxin units:
#   - exchange: lowercase "sh" | "sz" | "bj" | "hk" | "us"
#   - price: currency unit (CNY/HKD/USD)
#   - volume / total_hand / volume_lots: board lots (手, 100 shares for A-share)
#   - corporate action c1..c4: per 10 shares (每 10 股派现/送转/配股)


@dataclass(frozen=True, slots=True)
class TdxCanonicalSecurity:
    exchange: str  # "sh" | "sz" | "bj" | "hk" | "us"
    code: str  # "600519"
    name: str
    category: str = ""  # "a_share" | "etf" | "index" (empty -> inferred from market/code)
    price_decimals: int | None = None  # native TDX `decimal` tick precision (e.g. 2 or 3)


@dataclass(frozen=True, slots=True)
class TdxCanonicalQuote:
    exchange: str
    code: str
    last_price: float | Decimal | str
    pre_close_price: float | Decimal | str | None
    open_price: float | Decimal | str
    high_price: float | Decimal | str
    low_price: float | Decimal | str
    total_hand: int | float | Decimal | str
    amount: float | Decimal | str | None = None
    trade_date: date | None = None
    observed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class TdxCanonicalBar:
    exchange: str
    code: str
    bar_date: date
    open_price: float | Decimal | str
    high_price: float | Decimal | str
    low_price: float | Decimal | str
    close_price: float | Decimal | str
    volume_lots: int | float | Decimal | str
    amount: float | Decimal | str | None = None


@dataclass(frozen=True, slots=True)
class TdxCanonicalMinutePoint:
    exchange: str
    code: str
    time_label: str
    price: float | Decimal | str
    avg_price: float | Decimal | str
    volume_lots: int | float | Decimal | str = 0
    trade_date: date | None = None


@dataclass(frozen=True, slots=True)
class TdxCanonicalCapitalChange:
    exchange: str
    code: str
    event_date: date | None
    category: int  # TDX category: 1 = 除权除息 (cash dividend / bonus / rights)
    c1_cash_per_10: float | Decimal | str = 0  # 每 10 股税前派现(元)
    c2_pei_price: float | Decimal | str = 0  # 配股价
    c3_song_per_10: float | Decimal | str = 0  # 每 10 股送转股数
    c4_pei_per_10: float | Decimal | str = 0  # 每 10 股配股数


class RawMarketFeedPort(Protocol):
    """Low-level upstream feed emitting Tongdaxin-standard intermediate records."""

    name: str

    async def fetch_raw_catalog(self) -> Sequence[TdxCanonicalSecurity]: ...

    async def fetch_raw_quotes(
        self, tdx_full_codes: Sequence[str]
    ) -> Sequence[TdxCanonicalQuote]: ...

    async def fetch_raw_klines(
        self,
        tdx_full_codes: Sequence[str],
        *,
        period: str,  # "day" | "week" | "month"
        adjust: str,  # "qfq" | "none"
        count: int,
    ) -> dict[str, Sequence[TdxCanonicalBar]]: ...

    async def fetch_raw_today_minutes(
        self, tdx_full_codes: Sequence[str]
    ) -> dict[str, Sequence[TdxCanonicalMinutePoint]]: ...

    async def fetch_raw_capital_changes(
        self, tdx_full_code: str
    ) -> Sequence[TdxCanonicalCapitalChange]: ...

    async def check_raw_trading_day(self, exchange: str, cal_date: date) -> bool | None: ...

    async def aclose(self) -> None: ...


class MarketDataProvider(Protocol):
    """Domain-facing market data port (implemented by CanonicalMarketTranslator over any RawMarketFeedPort)."""

    name: str

    async def fetch_security_catalog(self) -> Sequence[SecurityMeta]: ...

    async def fetch_quotes(self, security_uids: Sequence[str]) -> dict[str, QuoteTick]: ...

    async def fetch_klines(
        self,
        security_uids: Sequence[str],
        *,
        timeframe: Timeframe,
        adjust_mode: AdjustMode,
        count: int,
    ) -> dict[str, Sequence[KlineBarData]]: ...

    async def fetch_dividends(self, security_uid: str) -> tuple[str, Sequence[DividendRecord]]: ...

    async def is_trading_day(self, market: Market, cal_date: date) -> bool | None: ...

    async def aclose(self) -> None: ...


class AuxiliaryDataProvider(Protocol):
    """Strictly optional, silent-fallback port for static annual holidays & ETF full names."""

    async def fetch_etf_full_names(self) -> dict[str, str]: ...

    async def fetch_annual_open_dates(self, year: int) -> set[date] | None: ...
