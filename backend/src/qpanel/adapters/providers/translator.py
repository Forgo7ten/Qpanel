"""Intermediate translation provider converting Tongdaxin-standard canonical records into QPanel domain models."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Final

from pypinyin import Style, pinyin

from qpanel.core.clock import MarketClock
from qpanel.domain.models import (
    AdjustMode,
    AssetType,
    DividendRecord,
    KlineBarData,
    Market,
    QuoteTick,
    SecurityMeta,
    Timeframe,
    infer_cn_asset_type,
    parse_security_uid,
)
from qpanel.ports.market_data import (
    InvalidProviderDataError,
    RawMarketFeedPort,
)

TIMEFRAME_TO_TDX_PERIOD: Final[dict[Timeframe, str]] = {
    Timeframe.DAY: "day",
    Timeframe.WEEK: "week",
    Timeframe.MONTH: "month",
}

MARKET_TO_EXCHANGE_PREFIX: Final[dict[Market, str]] = {
    Market.SH: "sh",
    Market.SZ: "sz",
    Market.BJ: "bj",
    Market.HK: "hk",
    Market.US: "us",
}

TDX_CATEGORY_TO_ASSET_TYPE: Final[dict[str, AssetType]] = {
    "a_share": AssetType.STOCK,
    "stock": AssetType.STOCK,
    "etf": AssetType.ETF,
    "index": AssetType.INDEX,
}

CORE_CN_INDICES: Final[tuple[tuple[Market, str, str], ...]] = (
    (Market.SH, "000001", "上证指数"),
    (Market.SH, "000300", "沪深300"),
    (Market.SH, "000016", "上证50"),
    (Market.SH, "000905", "中证500"),
    (Market.SH, "000852", "中证1000"),
    (Market.SH, "000688", "科创50"),
    (Market.SZ, "399001", "深证成指"),
    (Market.SZ, "399006", "创业板指"),
    (Market.BJ, "899050", "北证50"),
)


def make_pinyin_abbr(name: str) -> str:
    """Generate lowercase pinyin first-letter initials (e.g. '贵州茅台' -> 'gzmt')."""
    letters: list[str] = []
    for item in pinyin(name, style=Style.FIRST_LETTER, errors="default"):
        if item and item[0]:
            cleaned = "".join(ch for ch in item[0].lower() if ch.isalnum())
            letters.append(cleaned)
    return "".join(letters)[:32]


def to_tdx_full_code(security_uid: str, supported_markets: set[Market] | None = None) -> str:
    """Convert domain `SH.600519` into Tongdaxin canonical wire symbol `sh600519`."""
    market, code, _ = parse_security_uid(security_uid)
    if supported_markets is not None and market not in supported_markets:
        raise InvalidProviderDataError(f"Provider does not support market {market.value}")
    prefix = MARKET_TO_EXCHANGE_PREFIX.get(market)
    if prefix is None:
        raise InvalidProviderDataError(f"Unsupported market {market.value}")
    return f"{prefix}{code.lower()}"


def _to_dec(val: object, default: Decimal = Decimal("0")) -> Decimal:
    if val is None or val == "":
        return default
    raw = Decimal(str(val))
    if not raw.is_finite():
        raise ValueError("Non-finite numeric value")
    return raw.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def normalize_fenshi_hhmm(raw_label: object, fallback_idx: int = 0) -> str:
    """Extract clean `HH:MM` time string from raw fenshi label or derive from 0-based session slot."""
    text = str(raw_label or "").strip()
    if text:
        for token in reversed(text.replace("T", " ").split()):
            parts = token.split(":")
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                hh, mm = int(parts[0]), int(parts[1])
                if 0 <= hh <= 23 and 0 <= mm <= 59:
                    return f"{hh:02d}:{mm:02d}"
    idx = max(0, fallback_idx)
    if idx < 120:
        total_min = 9 * 60 + 31 + idx
    elif idx < 240:
        total_min = 13 * 60 + 1 + (idx - 120)
    else:
        total_min = 15 * 60
    return f"{total_min // 60:02d}:{total_min % 60:02d}"


class CanonicalMarketTranslator:
    """Unified intermediate translation layer (`RawMarketFeedPort` -> `MarketDataProvider`).

    Centralizes symbol mapping, Decimal precision normalization, TDX lot/dividend unit conversion,
    corporate-action SHA-256 hashing, MarketClock alignment, and per-symbol error isolation.
    To add or swap a market data source, implement `RawMarketFeedPort` and wrap it with this class.
    """

    def __init__(
        self,
        feed: RawMarketFeedPort,
        *,
        clock: MarketClock | None = None,
        supported_markets: Sequence[Market] = (Market.SH, Market.SZ, Market.BJ),
        include_cn_core_indices: bool = True,
    ) -> None:
        self._feed = feed
        self._clock = clock or MarketClock()
        self._supported = set(supported_markets)
        self._include_cn_indices = include_cn_core_indices
        self.name = f"translated:{feed.name}"

    @property
    def feed(self) -> RawMarketFeedPort:
        return self._feed

    async def fetch_security_catalog(self) -> Sequence[SecurityMeta]:
        raw_items = await self._feed.fetch_raw_catalog()
        seen: dict[str, SecurityMeta] = {}
        for item in raw_items:
            try:
                exch = item.exchange.strip().upper()
                mkt = Market(exch)
                if mkt not in self._supported:
                    continue
                _, code, uid = parse_security_uid(f"{mkt.value}.{item.code.strip().upper()}")
                name = item.name.strip()
                if not name:
                    continue
                cat_key = item.category.strip().lower()
                asset_type = TDX_CATEGORY_TO_ASSET_TYPE.get(cat_key)
                if asset_type is None:
                    if cat_key:
                        continue
                    asset_type = infer_cn_asset_type(mkt, code)
                seen[uid] = SecurityMeta(
                    security_uid=uid,
                    market=mkt,
                    code=code,
                    name=name,
                    asset_type=asset_type,
                    pinyin_abbr=make_pinyin_abbr(name),
                )
            except Exception:
                continue

        if self._include_cn_indices:
            for mkt_enum, code, name in CORE_CN_INDICES:
                if mkt_enum not in self._supported:
                    continue
                uid = f"{mkt_enum.value}.{code}"
                if uid not in seen:
                    seen[uid] = SecurityMeta(
                        security_uid=uid,
                        market=mkt_enum,
                        code=code,
                        name=name,
                        asset_type=AssetType.INDEX,
                        pinyin_abbr=make_pinyin_abbr(name),
                    )
        return list(seen.values())

    async def fetch_quotes(self, security_uids: Sequence[str]) -> dict[str, QuoteTick]:
        if not security_uids:
            return {}
        uid_by_tdx: dict[str, str] = {}
        for raw_uid in dict.fromkeys(security_uids):
            try:
                _, _, canonical_uid = parse_security_uid(raw_uid)
                tdx_key = to_tdx_full_code(canonical_uid, self._supported)
                uid_by_tdx[tdx_key] = canonical_uid
            except Exception:
                continue
        if not uid_by_tdx:
            return {}

        raw_quotes = await self._feed.fetch_raw_quotes(list(uid_by_tdx.keys()))
        now_utc = self._clock.now_utc()
        results: dict[str, QuoteTick] = {}

        for rq in raw_quotes:
            try:
                exch = rq.exchange.strip().lower()
                raw_code = rq.code.strip().lower()
                full_key = raw_code if raw_code.startswith(("sh", "sz", "bj", "hk", "us")) else f"{exch}{raw_code}"
                matched_uid = uid_by_tdx.get(full_key)
                if matched_uid is None:
                    _, _, cand = parse_security_uid(full_key)
                    if cand in uid_by_tdx.values():
                        matched_uid = cand
                if matched_uid is None:
                    continue

                mkt, _, _ = parse_security_uid(matched_uid)
                trade_dt = rq.trade_date or self._clock.market_today(mkt)
                obs_dt = rq.observed_at or now_utc

                price = _to_dec(rq.last_price)
                open_p = _to_dec(rq.open_price, price)
                high_p = _to_dec(rq.high_price, price)
                low_p = _to_dec(rq.low_price, price)
                prev_close = _to_dec(rq.pre_close_price) if rq.pre_close_price is not None else None
                if prev_close is not None and prev_close <= 0:
                    prev_close = None
                vol = _to_dec(rq.total_hand)
                amt = _to_dec(rq.amount) if rq.amount is not None else None

                if price > 0:
                    high_final = max(high_p, price, open_p if open_p > 0 else price)
                    low_candidates = [v for v in (low_p, price, open_p) if v > 0]
                    low_final = min(low_candidates) if low_candidates else price
                    open_final = open_p if open_p > 0 else price
                else:
                    high_final = Decimal("0")
                    low_final = Decimal("0")
                    open_final = Decimal("0")

                results[matched_uid] = QuoteTick(
                    security_uid=matched_uid,
                    trade_date=trade_dt,
                    open=open_final,
                    high=high_final,
                    low=low_final,
                    price=price,
                    prev_close=prev_close,
                    volume=vol,
                    amount=amt,
                    observed_at=obs_dt,
                )
            except Exception:
                continue
        return results

    async def fetch_klines(
        self,
        security_uids: Sequence[str],
        *,
        timeframe: Timeframe,
        adjust_mode: AdjustMode,
        count: int,
    ) -> dict[str, Sequence[KlineBarData]]:
        if not security_uids or count <= 0:
            return {}
        uid_by_tdx: dict[str, str] = {}
        for raw_uid in dict.fromkeys(security_uids):
            try:
                _, _, canonical_uid = parse_security_uid(raw_uid)
                uid_by_tdx[to_tdx_full_code(canonical_uid, self._supported)] = canonical_uid
            except Exception:
                continue
        if not uid_by_tdx:
            return {}

        if timeframe == Timeframe.MIN1:
            fetch_fn = getattr(self._feed, "fetch_raw_today_minutes", None)
            if fetch_fn is None:
                return {}
            raw_min_map = await fetch_fn(list(uid_by_tdx.keys()))
            norm_min = {k.strip().lower(): v for k, v in raw_min_map.items()}
            now_sh = self._clock.market_now(Market.SH)
            today_sh = now_sh.date()
            now_hhmm = now_sh.strftime("%H:%M")
            max_valid_hhmm = (now_sh.replace(second=0, microsecond=0)).strftime("%H:%M")
            # Allow +3 minutes clock tolerance when judging whether dateless 0x0537 points belong to today
            tol_minutes = now_sh.hour * 60 + now_sh.minute + 3
            tol_hhmm = f"{min(23, tol_minutes // 60):02d}:{tol_minutes % 60:02d}"
            from datetime import timedelta

            prev_day = today_sh - timedelta(days=1)
            while prev_day.weekday() >= 5:
                prev_day -= timedelta(days=1)

            min_final: dict[str, Sequence[KlineBarData]] = {}
            for tdx_code, uid in uid_by_tdx.items():
                pts = norm_min.get(tdx_code) or norm_min.get(tdx_code[2:])
                if not pts:
                    continue
                last_lbl = normalize_fenshi_hhmm(pts[-1].time_label, len(pts) - 1)
                inferred_dt = today_sh
                if pts[-1].trade_date is None:
                    if today_sh.weekday() >= 5 or now_hhmm < "09:30":
                        inferred_dt = prev_day
                    elif now_hhmm < "15:00" and last_lbl > max(max_valid_hhmm, tol_hhmm):
                        # Pre-open / early session still receiving yesterday's 15:00 dateless fenshi packet
                        inferred_dt = prev_day
                built_pts: list[KlineBarData] = []
                for pt_idx, pt in enumerate(pts):
                    try:
                        p_dec = _to_dec(pt.price)
                        if p_dec <= 0:
                            continue
                        avg_raw = _to_dec(pt.avg_price) if pt.avg_price is not None else Decimal("0")
                        avg_dec = avg_raw if avg_raw > 0 else None
                        b_dt = pt.trade_date or inferred_dt
                        vol_dec = _to_dec(pt.volume_lots)
                        hhmm = normalize_fenshi_hhmm(pt.time_label, pt_idx)
                        built_pts.append(
                            KlineBarData(
                                security_uid=uid,
                                timeframe=Timeframe.MIN1,
                                adjust_mode=AdjustMode.NONE,
                                bar_date=b_dt,
                                open=p_dec,
                                high=p_dec,
                                low=p_dec,
                                close=p_dec,
                                volume=max(Decimal(0), vol_dec),
                                amount=None,
                                is_intraday_dynamic=True,
                                avg_price=avg_dec,
                                bar_label=f"{b_dt.isoformat()} {hhmm}",
                            )
                        )
                    except Exception:
                        continue
                if built_pts:
                    min_final[uid] = tuple(built_pts[-count:])
            return min_final

        raw_map = await self._feed.fetch_raw_klines(
            list(uid_by_tdx.keys()),
            period=TIMEFRAME_TO_TDX_PERIOD[timeframe],
            adjust=adjust_mode.value,
            count=count,
        )
        normalized_raw = {k.strip().lower(): v for k, v in raw_map.items()}
        final: dict[str, Sequence[KlineBarData]] = {}

        for tdx_code, uid in uid_by_tdx.items():
            raw_bars = normalized_raw.get(tdx_code)
            if raw_bars is None:
                raw_bars = normalized_raw.get(tdx_code[2:])
            if not raw_bars:
                continue

            by_date: dict[date, KlineBarData] = {}
            has_invalid_bar = False
            for rb in raw_bars:
                try:
                    rec = KlineBarData(
                        security_uid=uid,
                        timeframe=timeframe,
                        adjust_mode=adjust_mode,
                        bar_date=rb.bar_date,
                        open=_to_dec(rb.open_price),
                        high=_to_dec(rb.high_price),
                        low=_to_dec(rb.low_price),
                        close=_to_dec(rb.close_price),
                        volume=_to_dec(rb.volume_lots),
                        amount=_to_dec(rb.amount) if rb.amount is not None else None,
                    )
                    envelope_bad = (
                        rec.high < rec.low
                        or rec.open < rec.low
                        or rec.open > rec.high
                        or rec.close < rec.low
                        or rec.close > rec.high
                    )
                    if envelope_bad or (
                        adjust_mode == AdjustMode.NONE and (rec.close <= 0 or rec.low <= 0)
                    ):
                        has_invalid_bar = True
                        break
                    by_date[rec.bar_date] = rec
                except Exception:
                    has_invalid_bar = True
                    break

            if not has_invalid_bar and by_date:
                ordered = sorted(by_date.values(), key=lambda item: item.bar_date)
                if ordered[-1].close > 0:
                    final[uid] = tuple(ordered[-count:])
        return final

    async def fetch_dividends(self, security_uid: str) -> tuple[str, Sequence[DividendRecord]]:
        _, _, canonical_uid = parse_security_uid(security_uid)
        tdx_code = to_tdx_full_code(canonical_uid, self._supported)
        raw_changes = await self._feed.fetch_raw_capital_changes(tdx_code)

        normalized_for_hash: list[dict[str, str]] = []
        totals_by_date: defaultdict[date, Decimal] = defaultdict(lambda: Decimal("0"))

        for rec in raw_changes:
            try:
                cat_int = int(rec.category)
                # Only corporate-action categories (1=dividend/rights, 11..14=split/merge) carry price adjustment factors;
                # share-count rows (2..10) store raw float32 bitfields that can exceed 1e24 or be NaN
                if cat_int not in (1, 11, 12, 13, 14):
                    continue
                c1 = _to_dec(rec.c1_cash_per_10)
                c2 = _to_dec(rec.c2_pei_price)
                c3 = _to_dec(rec.c3_song_per_10)
                c4 = _to_dec(rec.c4_pei_per_10)
            except Exception:
                continue
            normalized_for_hash.append(
                {
                    "cat": str(cat_int),
                    "date": rec.event_date.isoformat() if isinstance(rec.event_date, date) else "",
                    "c1": str(c1.normalize()),
                    "c2": str(c2.normalize()),
                    "c3": str(c3.normalize()),
                    "c4": str(c4.normalize()),
                }
            )
            if cat_int == 1 and isinstance(rec.event_date, date):
                # TDX canonical c1 is pre-tax cash dividend per 10 shares -> convert to per-share
                cash_per_share = c1 / Decimal("10")
                if cash_per_share > 0:
                    totals_by_date[rec.event_date] += cash_per_share

        normalized_for_hash.sort(key=lambda x: (x["date"], x["cat"], x["c1"], x["c2"], x["c3"], x["c4"]))
        factor_hash = hashlib.sha256(
            json.dumps(normalized_for_hash, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        dividends = tuple(
            DividendRecord(security_uid=canonical_uid, ex_date=d, cash_per_share=amt)
            for d, amt in sorted(totals_by_date.items())
        )
        return factor_hash, dividends

    async def is_trading_day(self, market: Market, cal_date: date) -> bool | None:
        if market not in self._supported:
            return None
        prefix = MARKET_TO_EXCHANGE_PREFIX.get(market)
        if prefix is None:
            return None
        return await self._feed.check_raw_trading_day(prefix, cal_date)

    async def aclose(self) -> None:
        await self._feed.aclose()
