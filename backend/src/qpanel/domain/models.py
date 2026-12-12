"""Pure immutable domain models, enums, symbol normalization, and domain events."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any


class Market(StrEnum):
    SH = "SH"
    SZ = "SZ"
    BJ = "BJ"
    HK = "HK"
    US = "US"


class AssetType(StrEnum):
    STOCK = "STOCK"
    ETF = "ETF"
    INDEX = "INDEX"


class Timeframe(StrEnum):
    MIN1 = "1m"
    DAY = "1d"
    WEEK = "1w"
    MONTH = "1M"


class AdjustMode(StrEnum):
    QFQ = "qfq"
    NONE = "none"


class ColumnAdjustPolicy(StrEnum):
    INHERIT = "INHERIT"
    QFQ = "qfq"
    NONE = "none"


class RegistrationMode(StrEnum):
    OPEN = "OPEN"
    INVITE_ONLY = "INVITE_ONLY"
    CLOSED = "CLOSED"


class UserRole(StrEnum):
    ADMIN = "ADMIN"
    USER = "USER"


class AlertScope(StrEnum):
    SINGLE = "SINGLE"
    GROUP = "GROUP"
    ALL_WATCHED = "ALL_WATCHED"


class TriggerStage(StrEnum):
    INTRADAY = "INTRADAY"
    CLOSE = "CLOSE"
    BOTH = "BOTH"


class RearmMode(StrEnum):
    EDGE = "EDGE"
    ONCE = "ONCE"
    DAILY = "DAILY"


class WebhookPreset(StrEnum):
    FEISHU_CARD = "FEISHU_CARD"
    FEISHU_TEXT = "FEISHU_TEXT"
    TELEGRAM = "TELEGRAM"
    PUSHPLUS = "PUSHPLUS"
    BARK = "BARK"
    MARKDOWN = "MARKDOWN"
    CUSTOM_JSON = "CUSTOM_JSON"


def infer_cn_market_from_code(code: str) -> Market:
    """Infer CN exchange from a 6-digit code when no explicit prefix is supplied."""
    cleaned = code.strip()
    if len(cleaned) != 6 or not cleaned.isdigit():
        raise ValueError(f"Cannot infer CN market from code: {code!r}")
    if cleaned.startswith(("4", "8", "92")):
        return Market.BJ
    if cleaned.startswith(("6", "5", "90")):
        return Market.SH
    if cleaned.startswith(("0", "1", "2", "3")):
        return Market.SZ
    raise ValueError(f"Unsupported 6-digit CN security code: {code!r}")


def infer_cn_asset_type(market: Market, code: str) -> AssetType:
    """Infer CN asset type (STOCK / ETF / INDEX) from normalized market and 6-digit code."""
    if (
        (market == Market.SH and code.startswith(("000", "880", "881", "999")))
        or (market == Market.SZ and code.startswith("399"))
        or (market == Market.BJ and code.startswith("899"))
    ):
        return AssetType.INDEX
    if (market == Market.SH and code.startswith(("50", "51", "52", "53", "56", "58"))) or (
        market == Market.SZ and code.startswith(("15", "16", "18"))
    ):
        return AssetType.ETF
    return AssetType.STOCK


def _decimal_places(val: Decimal | None) -> int:
    if val is None or val == 0:
        return 0
    s = format(val.normalize(), "f")
    if "." not in s:
        return 0
    frac = s.split(".", 1)[1].rstrip("0")
    return len(frac)


def infer_price_decimals(
    asset_type: AssetType | str = AssetType.STOCK,
    unadjusted_bars: Sequence[KlineBarData] = (),
    quote: QuoteTick | None = None,
) -> int:
    """Infer stable tick decimal places (2..4) from recent unadjusted OHLC bars, quote, and asset baseline."""
    max_dec = 3 if str(asset_type).upper() == "ETF" else 2
    for b in unadjusted_bars[-30:]:
        for p in (b.open, b.high, b.low, b.close):
            d = _decimal_places(p)
            if d > max_dec:
                max_dec = d
    if quote is not None and not quote.is_suspended:
        for p in (quote.open, quote.high, quote.low, quote.price, quote.prev_close):
            d = _decimal_places(p)
            if d > max_dec:
                max_dec = d
    return min(4, max(2, max_dec))


def _validate_market_code(market: Market, code: str, raw: str) -> str:
    cleaned = code.strip().upper()
    if market in (Market.SH, Market.SZ, Market.BJ):
        if len(cleaned) != 6 or not cleaned.isdigit():
            raise ValueError(f"CN security code must be 6 digits in {raw!r}")
        return cleaned
    if not cleaned or len(cleaned) > 16 or not all(ch.isalnum() or ch in ("-", "_") for ch in cleaned):
        raise ValueError(f"Invalid security code in {raw!r}")
    return cleaned


def parse_security_uid(raw: str) -> tuple[Market, str, str]:
    """Normalize 'SH.600519', 'sh600519', or '600519' into (Market, code, 'SH.600519')."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("Security identifier must not be empty")

    if "." in text:
        left, right = text.split(".", 1)
        market = Market(left.strip().upper())
        code = _validate_market_code(market, right, raw)
        return market, code, f"{market.value}.{code}"

    lowered = text.lower()
    for prefix, mkt in (("sh", Market.SH), ("sz", Market.SZ), ("bj", Market.BJ), ("hk", Market.HK), ("us", Market.US)):
        if lowered.startswith(prefix) and len(text) > len(prefix):
            rest = text[len(prefix) :].strip().upper()
            if mkt in (Market.SH, Market.SZ, Market.BJ):
                code = _validate_market_code(mkt, rest, raw)
                return mkt, code, f"{mkt.value}.{code}"
            if mkt in (Market.HK, Market.US) and rest:
                code = _validate_market_code(mkt, rest, raw)
                return mkt, code, f"{mkt.value}.{code}"

    market = infer_cn_market_from_code(text)
    code = text.upper()
    return market, code, f"{market.value}.{code}"


@dataclass(frozen=True, slots=True)
class SecurityMeta:
    security_uid: str
    market: Market
    code: str
    name: str
    asset_type: AssetType
    pinyin_abbr: str = ""
    is_active: bool = True


@dataclass(frozen=True, slots=True)
class QuoteTick:
    security_uid: str
    trade_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    price: Decimal
    prev_close: Decimal | None
    volume: Decimal
    amount: Decimal | None
    observed_at: datetime

    @property
    def is_suspended(self) -> bool:
        return self.volume <= 0 or self.price <= 0

    @property
    def change(self) -> Decimal | None:
        if self.prev_close is None or self.prev_close <= 0 or self.price <= 0:
            return None
        return self.price - self.prev_close

    @property
    def change_pct(self) -> Decimal | None:
        if self.prev_close is None or self.prev_close <= 0 or self.price <= 0:
            return None
        return ((self.price - self.prev_close) / self.prev_close) * Decimal("100")


@dataclass(frozen=True, slots=True)
class KlineBarData:
    security_uid: str
    timeframe: Timeframe
    adjust_mode: AdjustMode
    bar_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    amount: Decimal | None = None
    is_intraday_dynamic: bool = False
    avg_price: Decimal | None = None
    bar_label: str | None = None


@dataclass(frozen=True, slots=True)
class DividendRecord:
    security_uid: str
    ex_date: date
    cash_per_share: Decimal


# Domain Events for Seam-Ready Decoupling
@dataclass(frozen=True, slots=True)
class QuotesSyncedEvent:
    security_uids: tuple[str, ...]
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class BarsArchivedEvent:
    security_uids: tuple[str, ...]
    trade_date: date


@dataclass(frozen=True, slots=True)
class QfqRebasedEvent:
    security_uid: str
    new_factor_hash: str


@dataclass(frozen=True, slots=True)
class AlertTriggeredEvent:
    user_id: int
    stage: TriggerStage
    items: tuple[dict[str, Any], ...] = field(default_factory=tuple)
