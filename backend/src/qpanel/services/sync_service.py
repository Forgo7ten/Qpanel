"""Market data synchronization, batch preloading, intraday dynamic bar synthesis, and atomic QFQ rebase."""

from __future__ import annotations

import asyncio
import logging
import time as time_mod
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from qpanel.adapters.providers.router import MarketDataRouter
from qpanel.adapters.providers.translator import (
    CORE_CN_INDICES,
    make_pinyin_abbr,
    normalize_fenshi_hhmm,
)
from qpanel.core.cache import CacheBackend
from qpanel.core.clock import (
    CN_EOD_READY_TIME,
    CN_MORNING_START,
    MARKET_TIMEZONES,
    MarketClock,
)
from qpanel.core.events import EventBus
from qpanel.db.models import DividendEvent, KlineBar, Security, TradingCalendar
from qpanel.domain.models import (
    AdjustMode,
    AssetType,
    BarsArchivedEvent,
    DividendRecord,
    KlineBarData,
    Market,
    QfqRebasedEvent,
    QuotesSyncedEvent,
    QuoteTick,
    SecurityMeta,
    Timeframe,
    infer_cn_asset_type,
    parse_security_uid,
)

logger = logging.getLogger(__name__)

CALENDAR_SOURCE_PRIORITY: dict[str, int] = {
    "ADMIN_OVERRIDE": 3,
    "TDX_ACTUAL": 2,
    "AKSHARE_SYNC": 1,
}

# Built-in baseline seed so first-boot search works immediately even before full catalog sync completes
DEFAULT_SEED_SECURITIES: tuple[tuple[Market, str, str, AssetType], ...] = (
    *((mkt, code, name, AssetType.INDEX) for mkt, code, name in CORE_CN_INDICES),
    (Market.SH, "600519", "贵州茅台", AssetType.STOCK),
    (Market.SH, "601318", "中国平安", AssetType.STOCK),
    (Market.SH, "600036", "招商银行", AssetType.STOCK),
    (Market.SH, "600900", "长江电力", AssetType.STOCK),
    (Market.SH, "601088", "中国神华", AssetType.STOCK),
    (Market.SH, "601899", "紫金矿业", AssetType.STOCK),
    (Market.SZ, "000858", "五粮液", AssetType.STOCK),
    (Market.SZ, "000333", "美的集团", AssetType.STOCK),
    (Market.SZ, "300750", "宁德时代", AssetType.STOCK),
    (Market.SZ, "002594", "比亚迪", AssetType.STOCK),
    (Market.SH, "510300", "沪深300ETF", AssetType.ETF),
    (Market.SH, "510880", "红利ETF", AssetType.ETF),
    (Market.SH, "512890", "红利低波ETF", AssetType.ETF),
    (Market.SZ, "159915", "创业板ETF", AssetType.ETF),
)


def _period_bucket(d: date, timeframe: Timeframe) -> tuple[int, int] | date:
    if timeframe == Timeframe.DAY:
        return d
    if timeframe == Timeframe.WEEK:
        iso = d.isocalendar()
        return (iso[0], iso[1])
    return (d.year, d.month)


def _same_trading_period(d1: date, d2: date, timeframe: Timeframe) -> bool:
    return _period_bucket(d1, timeframe) == _period_bucket(d2, timeframe)


def _quant4(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.0001"))


class SyncService:
    """Coordinates market data synchronization, dynamic intraday K-line synthesis, and QFQ rebasing."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        router: MarketDataRouter,
        cache: CacheBackend,
        clock: MarketClock,
        events: EventBus,
    ) -> None:
        self._session_factory = session_factory
        self._router = router
        self._cache = cache
        self._clock = clock
        self._events = events
        self._last_intraday_sync_at: datetime | None = None
        self._sync_degraded_message: str = ""
        self._symbol_locks: dict[str, asyncio.Lock] = {}
        self._calendar_memo: dict[date, tuple[float, bool]] = {}
        self._minutes_memo: dict[str, tuple[float, list[KlineBarData]]] = {}
        self._last_sync_all_failed: bool = False
        self._quote_fingerprints: dict[
            str, tuple[date, Decimal, Decimal, Decimal, Decimal, Decimal, Decimal | None]
        ] = {}
        self._persisted_bars_cache: OrderedDict[
            tuple[int, Timeframe, AdjustMode], tuple[int, int, tuple[KlineBarData, ...]]
        ] = OrderedDict()

    def _get_symbol_lock(self, uid: str) -> asyncio.Lock:
        lock = self._symbol_locks.get(uid)
        if lock is None:
            lock = asyncio.Lock()
            self._symbol_locks[uid] = lock
        return lock

    @property
    def last_sync_all_failed(self) -> bool:
        return self._last_sync_all_failed

    @staticmethod
    def _quote_fingerprint(
        q: QuoteTick,
    ) -> tuple[date, Decimal, Decimal, Decimal, Decimal, Decimal, Decimal | None]:
        return (q.trade_date, q.price, q.open, q.high, q.low, q.volume, q.amount)

    def _store_persisted_bars_cache(
        self,
        key: tuple[int, Timeframe, AdjustMode],
        data_version: int,
        fetched_limit: int,
        bars: tuple[KlineBarData, ...],
    ) -> None:
        self._persisted_bars_cache[key] = (data_version, fetched_limit, bars)
        self._persisted_bars_cache.move_to_end(key)
        while len(self._persisted_bars_cache) > 2400:
            self._persisted_bars_cache.popitem(last=False)

    @property
    def sync_status(self) -> dict[str, Any]:
        return {
            "in_intraday_window": self._clock.is_cn_intraday_window(),
            "last_sync_at": self._last_intraday_sync_at.isoformat() if self._last_intraday_sync_at else None,
            "degraded_message": self._sync_degraded_message,
        }

    async def is_cn_trading_day(self, cal_date: date | None = None) -> bool:
        """Resolve CN trading day status honoring ADMIN_OVERRIDE > TDX_ACTUAL > AKSHARE_SYNC."""
        target = cal_date or self._clock.market_today(Market.SH)
        if target.weekday() >= 5:
            # Allow explicit ADMIN_OVERRIDE even on weekend if ever configured, otherwise check fast cache
            pass
        now_mono = time_mod.monotonic()
        cached = self._calendar_memo.get(target)
        if cached is not None and now_mono < cached[0]:
            return cached[1]

        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(TradingCalendar).where(
                        TradingCalendar.cal_date == target,
                        TradingCalendar.market.in_(("CN", "SH")),
                    )
                )
            ).all()

        if rows:
            best = max(rows, key=lambda r: CALENDAR_SOURCE_PRIORITY.get(r.source, 0))
            res = bool(best.is_open)
            self._calendar_memo[target] = (now_mono + 600.0, res)
            return res

        if target.weekday() >= 5:
            self._calendar_memo[target] = (now_mono + 600.0, False)
            return False

        # Fallback to Mon-Fri open when no holiday row overrides it
        self._calendar_memo[target] = (now_mono + 300.0, True)
        return True

    async def ensure_seed_catalog(self) -> None:
        """Seed baseline securities when database is completely empty."""
        async with self._session_factory() as session:
            count = int((await session.scalar(select(func.count()).select_from(Security))) or 0)
            if count > 0:
                return
            now = self._clock.now_utc()
            for mkt, code, name, asset_type in DEFAULT_SEED_SECURITIES:
                uid = f"{mkt.value}.{code}"
                session.add(
                    Security(
                        security_uid=uid,
                        market=mkt.value,
                        code=code,
                        name=name,
                        pinyin_abbr=make_pinyin_abbr(name),
                        asset_type=asset_type.value,
                        is_active=True,
                        updated_at=now,
                    )
                )
            await session.commit()

    async def sync_security_catalog(self) -> int:
        """Synchronize full security master catalog with anti-shrinkage protection (>10% drop rejected)."""
        items = await self._router.fetch_all_catalogs()
        if not items:
            return 0

        now = self._clock.now_utc()
        core_uids = {f"{m.value}.{c}" for m, c, _ in CORE_CN_INDICES}
        async with self._session_factory() as session:
            existing_rows = (await session.scalars(select(Security))).all()
            existing_by_uid = {r.security_uid: r for r in existing_rows}
            active_count = sum(1 for r in existing_rows if r.is_active)

            if active_count >= 500 and len(items) < active_count * 0.9:
                logger.warning(
                    "Rejected suspicious catalog shrinkage: existing=%d incoming=%d",
                    active_count,
                    len(items),
                )
                return 0

            incoming_uids: set[str] = set()
            for meta in items:
                incoming_uids.add(meta.security_uid)
                row = existing_by_uid.get(meta.security_uid)
                abbr = meta.pinyin_abbr or make_pinyin_abbr(meta.name)
                if row is None:
                    session.add(
                        Security(
                            security_uid=meta.security_uid,
                            market=meta.market.value,
                            code=meta.code,
                            name=meta.name,
                            pinyin_abbr=abbr,
                            asset_type=meta.asset_type.value,
                            is_active=True,
                            updated_at=now,
                        )
                    )
                else:
                    row.name = meta.name
                    row.pinyin_abbr = abbr
                    row.asset_type = meta.asset_type.value
                    row.is_active = True
                    row.updated_at = now

            if len(items) >= 500:
                for uid, row in existing_by_uid.items():
                    if uid not in incoming_uids and uid not in core_uids and row.is_active:
                        row.is_active = False
                        row.updated_at = now

            await session.commit()
            return len(items)

    async def search_securities(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        q = (query or "").strip()
        async with self._session_factory() as session:
            stmt = select(Security).where(Security.is_active.is_(True))
            if q:
                q_upper = q.upper()
                q_lower = q.lower()
                stmt = stmt.where(
                    or_(
                        Security.code.startswith(q_upper),
                        Security.security_uid.startswith(q_upper),
                        Security.pinyin_abbr.startswith(q_lower),
                        Security.name.contains(q),
                    )
                )
            stmt = stmt.order_by(Security.code.asc()).limit(min(50, max(1, limit)))
            rows = (await session.scalars(stmt)).all()
            return [
                {
                    "id": r.id,
                    "security_uid": r.security_uid,
                    "market": r.market,
                    "code": r.code,
                    "name": r.name,
                    "pinyin_abbr": r.pinyin_abbr,
                    "asset_type": r.asset_type,
                }
                for r in rows
            ]

    async def get_or_register_security(self, raw_uid: str) -> SecurityMeta:
        market, code, uid = parse_security_uid(raw_uid)
        async with self._get_symbol_lock(uid):
            async with self._session_factory() as session:
                row = await session.scalar(select(Security).where(Security.security_uid == uid))
                if row is None:
                    asset_type = (
                        infer_cn_asset_type(market, code)
                        if market in (Market.SH, Market.SZ, Market.BJ)
                        else AssetType.STOCK
                    )
                    row = Security(
                        security_uid=uid,
                        market=market.value,
                        code=code,
                        name=uid,
                        pinyin_abbr=code.lower(),
                        asset_type=asset_type.value,
                        is_active=True,
                        updated_at=self._clock.now_utc(),
                    )
                    session.add(row)
                    await session.commit()
                    await session.refresh(row)
                return SecurityMeta(
                    security_uid=row.security_uid,
                    market=Market(row.market),
                    code=row.code,
                    name=row.name,
                    asset_type=AssetType(row.asset_type),
                    pinyin_abbr=row.pinyin_abbr,
                    is_active=row.is_active,
                )

    async def bootstrap_security_if_empty(self, security_uid: str, lookback: int = 800) -> bool:
        """Ensure historical 1d/1w/1M (qfq & none) K-lines and dividends are loaded for a newly added security."""
        _, _, uid = parse_security_uid(security_uid)
        async with self._session_factory() as session:
            sec = await session.scalar(select(Security).where(Security.security_uid == uid))
            if sec is None:
                return False
            existing_1d = int(
                (
                    await session.scalar(
                        select(func.count())
                        .select_from(KlineBar)
                        .where(
                            KlineBar.security_id == sec.id,
                            KlineBar.timeframe == Timeframe.DAY.value,
                            KlineBar.adjust_mode == AdjustMode.QFQ.value,
                        )
                    )
                )
                or 0
            )
            if existing_1d >= 30:
                return True

        return await self.sync_single_security_full(uid, lookback_day=lookback)

    async def sync_intraday_quotes(
        self, security_uids: Sequence[str], *, force: bool = False
    ) -> dict[str, QuoteTick]:
        """Batch fetch real-time snapshots and cache them, guarding against holidays & pre-09:25 auction noise."""
        if not security_uids:
            return {}
        today_sh = self._clock.market_today(Market.SH)
        now_sh = self._clock.market_now(Market.SH)
        is_open_day = await self.is_cn_trading_day(today_sh)

        if not force and (not is_open_day or not self._clock.is_cn_intraday_window()):
            return {}

        # Never cache pre-09:25 cancelable call auction prices or fabricate holiday intraday quotes
        if not is_open_day or now_sh.time() < CN_MORNING_START:
            return {}

        uids = list(dict.fromkeys(security_uids))
        try:
            all_quotes = await self._router.fetch_quotes(uids)
            had_error = False
        except Exception as exc:
            all_quotes = {}
            had_error = True
            logger.warning("Intraday quote batch sync degraded: %s", exc)

        if had_error and not all_quotes:
            self._last_sync_all_failed = True
            self._sync_degraded_message = "行情源连接重试中，当前展示最近缓存数据"
            return {}

        self._last_sync_all_failed = False
        self._sync_degraded_message = "部分标的快照重试中" if had_error else ""
        now_utc = self._clock.now_utc()
        self._last_intraday_sync_at = now_utc

        if len(self._quote_fingerprints) > 4096:
            self._quote_fingerprints = {
                k: v for k, v in self._quote_fingerprints.items() if v[0] == today_sh
            }

        changed_uids: list[str] = []
        changed_payloads: dict[str, Any] = {}
        for uid, quote in all_quotes.items():
            fp = self._quote_fingerprint(quote)
            if force or self._quote_fingerprints.get(uid) != fp:
                self._quote_fingerprints[uid] = fp
                changed_uids.append(uid)
                changed_payloads[f"quote:{uid}"] = self._serialize_quote(quote)

        if changed_payloads:
            await self._cache.set_json_many(changed_payloads, ttl_sec=60 * 60 * 18)

        if not changed_uids and not force:
            return all_quotes

        if all_quotes:
            broadcast_uids = tuple(changed_uids) if changed_uids else tuple(all_quotes.keys())
            await self._events.publish(
                QuotesSyncedEvent(
                    security_uids=broadcast_uids,
                    observed_at=now_utc,
                )
            )
        return all_quotes

    async def get_cached_quote(self, security_uid: str) -> QuoteTick | None:
        raw = await self._cache.get_json(f"quote:{security_uid}")
        if not isinstance(raw, dict):
            return None
        return self._deserialize_quote(raw)

    async def get_cached_quotes_batch(self, security_uids: Sequence[str]) -> dict[str, QuoteTick | None]:
        if not security_uids:
            return {}
        unique_uids = list(dict.fromkeys(security_uids))
        key_to_uid = {f"quote:{uid}": uid for uid in unique_uids}
        raw_map = await self._cache.get_json_many(list(key_to_uid.keys()))
        out: dict[str, QuoteTick | None] = {uid: None for uid in unique_uids}
        for ckey, uid in key_to_uid.items():
            raw = raw_map.get(ckey)
            if isinstance(raw, dict):
                out[uid] = self._deserialize_quote(raw)
        return out

    def _merge_intraday_into_bars(
        self,
        uid: str,
        bars: list[KlineBarData],
        quote: QuoteTick | None,
        *,
        timeframe: Timeframe,
        adjust_mode: AdjustMode,
        now_sh: datetime,
        is_quote_day_open: bool,
        last_1d_qfq_close: Decimal | None = None,
        last_1d_qfq_date: date | None = None,
        is_adjacent_trading_day: bool = False,
        last_1d_none_close: Decimal | None = None,
    ) -> list[KlineBarData]:
        if quote is None or quote.is_suspended or not is_quote_day_open:
            return bars

        sh_tz = MARKET_TIMEZONES[Market.SH]
        sh_obs = quote.observed_at.astimezone(sh_tz)
        if quote.trade_date == sh_obs.date() and sh_obs.time() < CN_MORNING_START:
            return bars

        working = list(bars)
        if not working:
            working.append(
                KlineBarData(
                    security_uid=uid,
                    timeframe=timeframe,
                    adjust_mode=adjust_mode,
                    bar_date=quote.trade_date,
                    open=quote.open,
                    high=quote.high,
                    low=quote.low,
                    close=quote.price,
                    volume=quote.volume,
                    amount=quote.amount,
                    is_intraday_dynamic=True,
                )
            )
            return working

        last_bar = working[-1]
        if quote.trade_date < last_bar.bar_date:
            return working

        # Ex-dividend intraday alignment: if viewing QFQ on an ex-dividend day before EOD rebase runs,
        # align historical QFQ bars proportionally using `quote.prev_close / last_qfq_1d_close`
        ref_qfq_close = last_1d_qfq_close if last_1d_qfq_close is not None else (
            last_bar.close if timeframe == Timeframe.DAY else None
        )
        ref_qfq_date = last_1d_qfq_date if last_1d_qfq_date is not None else (
            last_bar.bar_date if timeframe == Timeframe.DAY else None
        )
        if (
            adjust_mode == AdjustMode.QFQ
            and is_adjacent_trading_day
            and quote.prev_close is not None
            and quote.prev_close > 0
            and ref_qfq_close is not None
            and ref_qfq_close > 0
            and last_1d_none_close is not None
            and abs(ref_qfq_close - last_1d_none_close) <= Decimal("0.005")
            and ref_qfq_date is not None
            and quote.trade_date > ref_qfq_date
            and abs(quote.prev_close - ref_qfq_close) > Decimal("0.005")
        ):
            ratio = quote.prev_close / ref_qfq_close
            working = [
                KlineBarData(
                    security_uid=b.security_uid,
                    timeframe=b.timeframe,
                    adjust_mode=b.adjust_mode,
                    bar_date=b.bar_date,
                    open=_quant4(b.open * ratio),
                    high=_quant4(b.high * ratio),
                    low=_quant4(b.low * ratio),
                    close=_quant4(b.close * ratio),
                    volume=b.volume,
                    amount=b.amount,
                    is_intraday_dynamic=b.is_intraday_dynamic,
                )
                for b in working
            ]
            last_bar = working[-1]

        before_eod_cutoff = now_sh.date() == quote.trade_date and now_sh.time() < CN_EOD_READY_TIME

        if timeframe == Timeframe.DAY:
            if quote.trade_date > last_bar.bar_date:
                working.append(
                    KlineBarData(
                        security_uid=uid,
                        timeframe=timeframe,
                        adjust_mode=adjust_mode,
                        bar_date=quote.trade_date,
                        open=quote.open,
                        high=quote.high,
                        low=quote.low,
                        close=quote.price,
                        volume=quote.volume,
                        amount=quote.amount,
                        is_intraday_dynamic=True,
                    )
                )
            elif quote.trade_date == last_bar.bar_date and before_eod_cutoff:
                working[-1] = KlineBarData(
                    security_uid=uid,
                    timeframe=timeframe,
                    adjust_mode=adjust_mode,
                    bar_date=quote.trade_date,
                    open=quote.open,
                    high=quote.high,
                    low=quote.low,
                    close=quote.price,
                    volume=quote.volume,
                    amount=quote.amount,
                    is_intraday_dynamic=True,
                )
        else:
            if _same_trading_period(last_bar.bar_date, quote.trade_date, timeframe):
                if quote.trade_date > last_bar.bar_date:
                    working[-1] = KlineBarData(
                        security_uid=uid,
                        timeframe=timeframe,
                        adjust_mode=adjust_mode,
                        bar_date=quote.trade_date,
                        open=last_bar.open,
                        high=max(last_bar.high, quote.high),
                        low=min(last_bar.low, quote.low),
                        close=quote.price,
                        volume=last_bar.volume + quote.volume,
                        amount=(last_bar.amount or Decimal("0")) + (quote.amount or Decimal("0")),
                        is_intraday_dynamic=True,
                    )
                elif quote.trade_date == last_bar.bar_date and before_eod_cutoff:
                    working[-1] = KlineBarData(
                        security_uid=uid,
                        timeframe=timeframe,
                        adjust_mode=adjust_mode,
                        bar_date=quote.trade_date,
                        open=last_bar.open,
                        high=max(last_bar.high, quote.high),
                        low=min(last_bar.low, quote.low),
                        close=quote.price,
                        volume=max(last_bar.volume, quote.volume),
                        amount=max(last_bar.amount or Decimal("0"), quote.amount or Decimal("0"))
                        if (last_bar.amount is not None or quote.amount is not None)
                        else None,
                        is_intraday_dynamic=True,
                    )
            elif quote.trade_date > last_bar.bar_date:
                working.append(
                    KlineBarData(
                        security_uid=uid,
                        timeframe=timeframe,
                        adjust_mode=adjust_mode,
                        bar_date=quote.trade_date,
                        open=quote.open,
                        high=quote.high,
                        low=quote.low,
                        close=quote.price,
                        volume=quote.volume,
                        amount=quote.amount,
                        is_intraday_dynamic=True,
                    )
                )

        return working

    async def load_persisted_bars(
        self,
        security_uid: str,
        *,
        timeframe: Timeframe,
        adjust_mode: AdjustMode,
        limit: int = 400,
    ) -> list[KlineBarData]:
        """Load strictly persisted official bars from database (never appends intraday dynamic snapshots)."""
        _, _, uid = parse_security_uid(security_uid)
        async with self._session_factory() as session:
            sec = await session.scalar(select(Security).where(Security.security_uid == uid))
            if sec is None:
                return []
            rows = (
                await session.scalars(
                    select(KlineBar)
                    .where(
                        KlineBar.security_id == sec.id,
                        KlineBar.timeframe == timeframe.value,
                        KlineBar.adjust_mode == adjust_mode.value,
                    )
                    .order_by(KlineBar.bar_date.desc())
                    .limit(limit)
                )
            ).all()

        return [
            KlineBarData(
                security_uid=uid,
                timeframe=timeframe,
                adjust_mode=adjust_mode,
                bar_date=r.bar_date,
                open=r.open,
                high=r.high,
                low=r.low,
                close=r.close,
                volume=r.volume,
                amount=r.amount,
                is_intraday_dynamic=False,
            )
            for r in reversed(rows)
        ]

    async def load_today_minutes_batch(
        self,
        security_uids: Sequence[str],
        *,
        limit: int = 240,
        use_cache: bool = True,
    ) -> dict[str, list[KlineBarData]]:
        """Load today's 1-minute fenshi series with adaptive short-TTL memo (10s/15s/20s by batch size)."""
        unique_uids = [parse_security_uid(u)[2] for u in dict.fromkeys(security_uids)]
        if not unique_uids:
            return {}
        batch_size = len(unique_uids)
        ttl_sec = 10.0 if batch_size <= 20 else (15.0 if batch_size <= 80 else 20.0)
        now_mono = time_mod.monotonic()
        out: dict[str, list[KlineBarData]] = {}
        missing: list[str] = []
        if use_cache:
            for u in unique_uids:
                cached = self._minutes_memo.get(u)
                if cached is not None and (now_mono - cached[0]) <= ttl_sec:
                    out[u] = cached[1][-limit:]
                else:
                    missing.append(u)
        else:
            missing = list(unique_uids)

        if missing:
            try:
                fetched = await self._router.fetch_klines(
                    missing,
                    timeframe=Timeframe.MIN1,
                    adjust_mode=AdjustMode.NONE,
                    count=max(240, limit),
                )
            except Exception as exc:
                logger.warning("Intraday 1m fenshi fetch failed: %s", exc)
                fetched = {}
            ts = time_mod.monotonic()
            if len(self._minutes_memo) > 2048:
                self._minutes_memo = {
                    k: v for k, v in self._minutes_memo.items() if (ts - v[0]) <= 60.0
                }
            for u in missing:
                pts = list(fetched.get(u, ()))
                if pts:
                    self._minutes_memo[u] = (ts, pts)
                out[u] = pts[-limit:]
        return out

    async def resolve_latest_open_trading_day(self, before_or_on: date) -> date:
        """Locate the most recent open CN trading day on or before `before_or_on` (lookback up to 15 days)."""
        cand = before_or_on
        for _ in range(16):
            if await self.is_cn_trading_day(cand):
                return cand
            cand -= timedelta(days=1)
        while cand.weekday() >= 5:
            cand -= timedelta(days=1)
        return cand

    async def calibrate_fenshi_session(
        self,
        bars: Sequence[KlineBarData],
        *,
        unadjusted_1d_bars: Sequence[KlineBarData] = (),
        qfq_1d_bars: Sequence[KlineBarData] = (),
        dividend_events: Sequence[DividendRecord] = (),
        quote: QuoteTick | None = None,
    ) -> tuple[list[KlineBarData], date | None, str | None, Decimal | None]:
        """Calibrate single-day 1m fenshi bars (`session_date`, `session_status`, `bar_label`, `prev_close`) via Shanghai MarketClock."""
        if not bars:
            return [], None, None, None

        now_sh = self._clock.market_now(Market.SH)
        today_sh = now_sh.date()
        now_hhmm = now_sh.strftime("%H:%M")
        is_today_open = await self.is_cn_trading_day(today_sh)

        official_1d = sorted(
            (b for b in unadjusted_1d_bars if not b.is_intraday_dynamic and b.close > 0),
            key=lambda b: b.bar_date,
        )
        official_qfq_1d = sorted(
            (b for b in qfq_1d_bars if not b.is_intraday_dynamic and b.close > 0),
            key=lambda b: b.bar_date,
        )
        none_by_dt = {b.bar_date: b for b in official_1d}
        qfq_by_dt = {b.bar_date: b for b in official_qfq_1d}
        div_by_ex = {d.ex_date: d.cash_per_share for d in dividend_events if d.cash_per_share > 0}

        def _prev_official_close(before_dt: date) -> Decimal | None:
            # 1. If official EOD bars up to `before_dt` exist and QFQ matches NONE on `before_dt`,
            #    the prior QFQ close equals the exact exchange ex-rights / ex-dividend baseline!
            curr_none = none_by_dt.get(before_dt)
            curr_qfq = qfq_by_dt.get(before_dt)
            if (
                curr_none is not None
                and curr_qfq is not None
                and abs(curr_qfq.close - curr_none.close) <= Decimal("0.005")
            ):
                for qb in reversed(official_qfq_1d):
                    if qb.bar_date < before_dt:
                        return qb.close

            # 2. Otherwise use latest unadjusted close prior to `before_dt`, deducting any cash dividend ex-dated on `before_dt`
            raw_prev: Decimal | None = None
            for b in reversed(official_1d):
                if b.bar_date < before_dt:
                    raw_prev = b.close
                    break
            if raw_prev is not None and before_dt in div_by_ex:
                adjusted = raw_prev - div_by_ex[before_dt]
                if adjusted > 0:
                    return _quant4(adjusted)
            return raw_prev

        def _latest_official_date_on_or_before(max_dt: date) -> date | None:
            for b in reversed(official_1d):
                if b.bar_date <= max_dt:
                    return b.bar_date
            return None

        hhmms = [normalize_fenshi_hhmm(b.bar_label, idx) for idx, b in enumerate(bars)]
        last_hhmm = hhmms[-1]

        session_date: date
        session_status: str
        prev_close: Decimal | None

        if is_today_open and "09:30" <= now_hhmm < "15:00":
            is_susp = bool(quote is not None and quote.is_suspended)
            is_stale_packet = now_hhmm < "14:57" and len(bars) >= 235 and last_hhmm == "15:00"
            if is_susp or is_stale_packet:
                prev_open = await self.resolve_latest_open_trading_day(today_sh - timedelta(days=1))
                session_date = (
                    (_latest_official_date_on_or_before(prev_open) or prev_open)
                    if is_susp
                    else prev_open
                )
                session_status = "suspended" if is_susp else "closed"
                prev_close = _prev_official_close(session_date)
            else:
                session_date = today_sh
                session_status = "live"
                if (
                    quote is not None
                    and quote.trade_date == today_sh
                    and quote.prev_close is not None
                    and quote.prev_close > 0
                ):
                    prev_close = quote.prev_close
                else:
                    prev_close = _prev_official_close(today_sh)
        elif is_today_open and now_hhmm >= "15:00":
            if quote is not None and quote.is_suspended:
                prev_open = await self.resolve_latest_open_trading_day(today_sh - timedelta(days=1))
                session_date = _latest_official_date_on_or_before(prev_open) or prev_open
                session_status = "suspended"
                prev_close = _prev_official_close(session_date)
            else:
                session_date = today_sh
                session_status = "closed"
                if (
                    quote is not None
                    and quote.trade_date == today_sh
                    and quote.prev_close is not None
                    and quote.prev_close > 0
                ):
                    prev_close = quote.prev_close
                else:
                    prev_close = _prev_official_close(session_date)
        elif is_today_open:
            # Pre-open (00:00 <= HH:MM < 09:30): align to previous open trading day, never use today's auction pre_close
            prev_open = await self.resolve_latest_open_trading_day(today_sh - timedelta(days=1))
            session_date = (
                (_latest_official_date_on_or_before(prev_open) or prev_open)
                if (quote is not None and quote.is_suspended)
                else prev_open
            )
            session_status = "pre_open"
            prev_close = _prev_official_close(session_date)
        else:
            # Weekends and official holidays
            latest_open = await self.resolve_latest_open_trading_day(today_sh - timedelta(days=1))
            is_susp = bool(quote is not None and quote.is_suspended)
            session_date = (
                (_latest_official_date_on_or_before(latest_open) or latest_open)
                if is_susp
                else latest_open
            )
            session_status = "suspended" if is_susp else "closed"
            prev_close = _prev_official_close(session_date)

        calibrated = [
            KlineBarData(
                security_uid=b.security_uid,
                timeframe=Timeframe.MIN1,
                adjust_mode=AdjustMode.NONE,
                bar_date=session_date,
                open=b.open,
                high=b.high,
                low=b.low,
                close=b.close,
                volume=b.volume,
                amount=b.amount,
                is_intraday_dynamic=b.is_intraday_dynamic,
                avg_price=b.avg_price,
                bar_label=f"{session_date.isoformat()} {hhmm}",
            )
            for b, hhmm in zip(bars, hhmms, strict=True)
        ]
        return calibrated, session_date, session_status, prev_close

    async def load_bars_with_intraday(
        self,
        security_uid: str,
        *,
        timeframe: Timeframe,
        adjust_mode: AdjustMode,
        limit: int = 400,
    ) -> list[KlineBarData]:
        """Load persisted bars and dynamically synthesize/merge live unfinished bar when active & non-suspended."""
        _, _, uid = parse_security_uid(security_uid)
        if timeframe == Timeframe.MIN1:
            return (await self.load_today_minutes_batch([uid], limit=max(240, limit))).get(uid, [])
        bars = await self.load_persisted_bars(
            uid, timeframe=timeframe, adjust_mode=adjust_mode, limit=limit
        )
        quote = await self.get_cached_quote(uid)
        if quote is None or quote.is_suspended:
            return bars

        is_open = await self.is_cn_trading_day(quote.trade_date)
        last_1d_qfq_close: Decimal | None = None
        last_1d_qfq_date: date | None = None
        last_1d_none_close: Decimal | None = None
        is_adj_day = False
        if adjust_mode == AdjustMode.QFQ:
            if timeframe == Timeframe.DAY and bars:
                last_1d_qfq_close = bars[-1].close
                last_1d_qfq_date = bars[-1].bar_date
            elif timeframe != Timeframe.DAY:
                ref_1d = await self.load_persisted_bars(
                    uid, timeframe=Timeframe.DAY, adjust_mode=AdjustMode.QFQ, limit=1
                )
                if ref_1d:
                    last_1d_qfq_close = ref_1d[-1].close
                    last_1d_qfq_date = ref_1d[-1].bar_date
            ref_none = await self.load_persisted_bars(
                uid, timeframe=Timeframe.DAY, adjust_mode=AdjustMode.NONE, limit=1
            )
            if ref_none and ref_none[-1].bar_date == last_1d_qfq_date:
                last_1d_none_close = ref_none[-1].close
            if last_1d_qfq_date is not None and 0 < (quote.trade_date - last_1d_qfq_date).days <= 15:
                gap_days = (quote.trade_date - last_1d_qfq_date).days
                is_adj_day = True
                for k in range(1, gap_days):
                    if await self.is_cn_trading_day(last_1d_qfq_date + timedelta(days=k)):
                        is_adj_day = False
                        break

        merged = self._merge_intraday_into_bars(
            uid,
            bars,
            quote,
            timeframe=timeframe,
            adjust_mode=adjust_mode,
            now_sh=self._clock.market_now(Market.SH),
            is_quote_day_open=is_open,
            last_1d_qfq_close=last_1d_qfq_close,
            last_1d_qfq_date=last_1d_qfq_date,
            is_adjacent_trading_day=is_adj_day,
            last_1d_none_close=last_1d_none_close,
        )
        return merged[-limit:]

    async def load_bars_batch_with_intraday(
        self,
        security_uids: Sequence[str],
        specs: Iterable[tuple[Timeframe, AdjustMode]],
        *,
        limit: int = 500,
        include_intraday: bool = True,
    ) -> dict[tuple[str, Timeframe, AdjustMode], list[KlineBarData]]:
        """Batch preload multi-timeframe K-lines across many securities in ONE single SQL query (eliminates N+1)."""
        unique_uids = [parse_security_uid(u)[2] for u in dict.fromkeys(security_uids)]
        spec_set = set(specs)
        if not unique_uids or not spec_set:
            return {}

        min1_specs = {(tf, adj) for tf, adj in spec_set if tf == Timeframe.MIN1}
        db_spec_set = {(tf, adj) for tf, adj in spec_set if tf != Timeframe.MIN1}

        result: dict[tuple[str, Timeframe, AdjustMode], list[KlineBarData]] = {}
        if min1_specs:
            if include_intraday:
                min_map = await self.load_today_minutes_batch(unique_uids, limit=max(240, limit))
                for u in unique_uids:
                    pts = min_map.get(u, [])
                    for tf, adj in min1_specs:
                        result[(u, tf, adj)] = pts[-limit:]
            else:
                for u in unique_uids:
                    for tf, adj in min1_specs:
                        result[(u, tf, adj)] = []

        if not db_spec_set:
            return result

        # Always include 1d QFQ & 1d NONE latest bars if any QFQ spec is requested for safe ex-dividend alignment
        needs_qfq_ref = any(adj == AdjustMode.QFQ for _tf, adj in db_spec_set)
        query_specs = set(db_spec_set)
        if needs_qfq_ref:
            query_specs.add((Timeframe.DAY, AdjustMode.QFQ))
            query_specs.add((Timeframe.DAY, AdjustMode.NONE))

        async with self._session_factory() as session:
            sec_meta_rows = (
                await session.execute(
                    select(Security.id, Security.security_uid, Security.data_version).where(
                        Security.security_uid.in_(unique_uids)
                    )
                )
            ).all()
            if not sec_meta_rows:
                return result

            uid_by_id: dict[int, str] = {}
            ver_by_id: dict[int, int] = {}
            for sid, suid, dver in sec_meta_rows:
                uid_by_id[int(sid)] = str(suid)
                ver_by_id[int(sid)] = int(dver)

            persisted: dict[tuple[str, Timeframe, AdjustMode], list[KlineBarData]] = {
                (u, tf, adj): [] for u in unique_uids for tf, adj in query_specs
            }
            missing_pairs: list[tuple[int, Timeframe, AdjustMode]] = []
            for sid, suid in uid_by_id.items():
                cur_ver = ver_by_id[sid]
                for tf, adj in query_specs:
                    ckey = (sid, tf, adj)
                    cached_entry = self._persisted_bars_cache.get(ckey)
                    if cached_entry is not None:
                        c_ver, c_limit, c_bars = cached_entry
                        if c_ver == cur_ver and (c_limit >= limit or len(c_bars) < c_limit):
                            self._persisted_bars_cache.move_to_end(ckey)
                            persisted[(suid, tf, adj)] = list(c_bars[-limit:])
                            continue
                    missing_pairs.append(ckey)

            if missing_pairs:
                fetch_limit = max(limit, 520)
                missing_sec_ids = list({sid for sid, _tf, _adj in missing_pairs})
                missing_spec_tuples = list({(tf.value, adj.value) for _sid, tf, adj in missing_pairs})

                rn = (
                    func.row_number()
                    .over(
                        partition_by=(KlineBar.security_id, KlineBar.timeframe, KlineBar.adjust_mode),
                        order_by=KlineBar.bar_date.desc(),
                    )
                    .label("rn")
                )
                subq = (
                    select(
                        KlineBar.security_id,
                        KlineBar.timeframe,
                        KlineBar.adjust_mode,
                        KlineBar.bar_date,
                        KlineBar.open,
                        KlineBar.high,
                        KlineBar.low,
                        KlineBar.close,
                        KlineBar.volume,
                        KlineBar.amount,
                        rn,
                    )
                    .where(
                        KlineBar.security_id.in_(missing_sec_ids),
                        tuple_(KlineBar.timeframe, KlineBar.adjust_mode).in_(missing_spec_tuples),
                    )
                    .subquery()
                )
                bar_rows = (
                    await session.execute(
                        select(subq)
                        .where(subq.c.rn <= fetch_limit)
                        .order_by(
                            subq.c.security_id.asc(),
                            subq.c.timeframe.asc(),
                            subq.c.adjust_mode.asc(),
                            subq.c.bar_date.asc(),
                        )
                    )
                ).all()

                fetched_by_key: dict[tuple[int, Timeframe, AdjustMode], list[KlineBarData]] = {
                    pair: [] for pair in missing_pairs
                }
                for r in bar_rows:
                    sid = int(r.security_id)
                    tf = Timeframe(r.timeframe)
                    adj = AdjustMode(r.adjust_mode)
                    pair = (sid, tf, adj)
                    if pair not in fetched_by_key:
                        continue
                    u = uid_by_id[sid]
                    fetched_by_key[pair].append(
                        KlineBarData(
                            security_uid=u,
                            timeframe=tf,
                            adjust_mode=adj,
                            bar_date=r.bar_date,
                            open=r.open,
                            high=r.high,
                            low=r.low,
                            close=r.close,
                            volume=r.volume,
                            amount=r.amount,
                            is_intraday_dynamic=False,
                        )
                    )

                for (sid, tf, adj), b_list in fetched_by_key.items():
                    suid = uid_by_id[sid]
                    self._store_persisted_bars_cache(
                        (sid, tf, adj), ver_by_id[sid], fetch_limit, tuple(b_list)
                    )
                    persisted[(suid, tf, adj)] = list(b_list[-limit:])

        if not include_intraday:
            for u in unique_uids:
                for tf, adj in db_spec_set:
                    result[(u, tf, adj)] = persisted.get((u, tf, adj), [])[-limit:]
            return result

        quotes = await self.get_cached_quotes_batch(unique_uids)
        open_days: dict[date, bool] = {}
        for q in quotes.values():
            if q is not None and q.trade_date not in open_days:
                open_days[q.trade_date] = await self.is_cn_trading_day(q.trade_date)

        now_sh = self._clock.market_now(Market.SH)
        adj_day_memo: dict[tuple[date, date], bool] = {}
        for u in unique_uids:
            q = quotes.get(u)
            q_open = open_days.get(q.trade_date, False) if q is not None else False
            qfq_1d_bars = persisted.get((u, Timeframe.DAY, AdjustMode.QFQ), [])
            none_1d_bars = persisted.get((u, Timeframe.DAY, AdjustMode.NONE), [])
            ref_close = qfq_1d_bars[-1].close if qfq_1d_bars else None
            ref_date = qfq_1d_bars[-1].bar_date if qfq_1d_bars else None
            ref_none_close = (
                none_1d_bars[-1].close
                if (none_1d_bars and none_1d_bars[-1].bar_date == ref_date)
                else None
            )
            is_adj_day = False
            if q is not None and ref_date is not None and 0 < (q.trade_date - ref_date).days <= 15:
                pair = (ref_date, q.trade_date)
                if pair not in adj_day_memo:
                    ok = True
                    for k in range(1, (q.trade_date - ref_date).days):
                        if await self.is_cn_trading_day(ref_date + timedelta(days=k)):
                            ok = False
                            break
                    adj_day_memo[pair] = ok
                is_adj_day = adj_day_memo[pair]
            for tf, adj in db_spec_set:
                base_bars = persisted.get((u, tf, adj), [])
                merged = self._merge_intraday_into_bars(
                    u,
                    base_bars,
                    q,
                    timeframe=tf,
                    adjust_mode=adj,
                    now_sh=now_sh,
                    is_quote_day_open=q_open,
                    last_1d_qfq_close=ref_close,
                    last_1d_qfq_date=ref_date,
                    is_adjacent_trading_day=is_adj_day,
                    last_1d_none_close=ref_none_close,
                )
                result[(u, tf, adj)] = merged[-limit:]
        return result

    async def get_dividends_batch(
        self, security_uids: Sequence[str]
    ) -> dict[str, list[DividendRecord]]:
        """Load dividend history for multiple securities in ONE single SQL query."""
        unique_uids = [parse_security_uid(u)[2] for u in dict.fromkeys(security_uids)]
        if not unique_uids:
            return {}
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(Security.security_uid, DividendEvent)
                    .join(DividendEvent, DividendEvent.security_id == Security.id)
                    .where(Security.security_uid.in_(unique_uids))
                    .order_by(DividendEvent.ex_date.desc())
                )
            ).all()
        grouped: dict[str, list[DividendRecord]] = {u: [] for u in unique_uids}
        for uid, ev in rows:
            grouped[uid].append(
                DividendRecord(security_uid=uid, ex_date=ev.ex_date, cash_per_share=ev.cash_per_share)
            )
        return grouped

    def format_ttm_dividend_info(
        self,
        events: Sequence[DividendRecord],
        reference_price: Decimal | None,
        *,
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        today = as_of_date or self._clock.market_today(Market.SH)
        cutoff = today - timedelta(days=365)
        ttm_cash = sum(
            (r.cash_per_share for r in events if cutoff < r.ex_date <= today),
            Decimal("0"),
        )
        yield_pct: float | None = None
        if reference_price is not None and reference_price > 0:
            yield_pct = float((ttm_cash / reference_price) * Decimal("100"))
        return {
            "ttm_cash": float(ttm_cash),
            "ttm_yield_pct": yield_pct,
            "events": [
                {"ex_date": r.ex_date.isoformat(), "cash_per_share": float(r.cash_per_share)}
                for r in events[:30]
            ],
        }

    async def get_ttm_dividend_info(
        self, security_uid: str, reference_price: Decimal | None
    ) -> dict[str, Any]:
        """Calculate TTM Dividend Yield based strictly on unadjusted real price and past 365d cash dividends."""
        _, _, uid = parse_security_uid(security_uid)
        batch = await self.get_dividends_batch([uid])
        return self.format_ttm_dividend_info(batch.get(uid, ()), reference_price)

    async def sync_single_security_full(
        self, security_uid: str, *, lookback_day: int = 800, force_qfq_rebase: bool = False
    ) -> bool:
        """Full single-security sync & atomic QFQ rebase check for one security."""
        _, _, uid = parse_security_uid(security_uid)
        async with self._get_symbol_lock(uid):
            try:
                factor_hash, dividends = await self._router.fetch_dividends(uid)
            except Exception as exc:
                logger.warning("Dividend fetch failed for %s: %s", uid, exc)
                factor_hash, dividends = "", ()

            async with self._session_factory() as session:
                sec = await session.scalar(select(Security).where(Security.security_uid == uid))
                if sec is None:
                    return False
                prev_hash = sec.qfq_factor_hash
                sec_id = sec.id
                cnt_rows = (
                    await session.execute(
                        select(KlineBar.timeframe, func.count())
                        .where(
                            KlineBar.security_id == sec_id,
                            KlineBar.adjust_mode == AdjustMode.QFQ.value,
                        )
                        .group_by(KlineBar.timeframe)
                    )
                ).all()
                existing_counts = {tf_str: int(cnt) for tf_str, cnt in cnt_rows}

            existing_1d = existing_counts.get(Timeframe.DAY.value, 0)
            existing_1w = existing_counts.get(Timeframe.WEEK.value, 0)
            existing_1m = existing_counts.get(Timeframe.MONTH.value, 0)

            needs_qfq_rebase = force_qfq_rebase or bool(
                factor_hash
                and (
                    (prev_hash and prev_hash != factor_hash)
                    or (not prev_hash and existing_1d > 0)
                )
            )

            if needs_qfq_rebase or existing_1d < 30:
                counts = {
                    Timeframe.DAY: max(800, existing_1d, lookback_day),
                    Timeframe.WEEK: max(520, existing_1w),
                    Timeframe.MONTH: max(180, existing_1m),
                }
            else:
                counts = {
                    Timeframe.DAY: lookback_day,
                    Timeframe.WEEK: min(280, max(24, lookback_day // 3)),
                    Timeframe.MONTH: min(140, max(12, lookback_day // 10)),
                }

            fetched: dict[tuple[Timeframe, AdjustMode], Sequence[KlineBarData]] = {}
            try:
                for tf, cnt in counts.items():
                    for adj in (AdjustMode.QFQ, AdjustMode.NONE):
                        res = await self._router.fetch_klines(
                            [uid], timeframe=tf, adjust_mode=adj, count=cnt
                        )
                        fetched[(tf, adj)] = res.get(uid, ())
            except Exception as exc:
                logger.warning("K-line sync failed for %s: %s", uid, exc)
                return False

            new_qfq_1d = fetched.get((Timeframe.DAY, AdjustMode.QFQ), ())
            if not new_qfq_1d:
                return False
            if needs_qfq_rebase and (
                (existing_1w > 0 and not fetched.get((Timeframe.WEEK, AdjustMode.QFQ)))
                or (existing_1m > 0 and not fetched.get((Timeframe.MONTH, AdjustMode.QFQ)))
            ):
                logger.warning("Aborted QFQ rebase for %s due to empty weekly/monthly QFQ response", uid)
                return False

            async with self._session_factory() as session:
                sec = await session.get(Security, sec_id)
                if sec is None:
                    return False

                if needs_qfq_rebase:
                    old_max_date = await session.scalar(
                        select(func.max(KlineBar.bar_date)).where(
                            KlineBar.security_id == sec_id,
                            KlineBar.timeframe == Timeframe.DAY.value,
                            KlineBar.adjust_mode == AdjustMode.QFQ.value,
                        )
                    )
                    if old_max_date is not None and new_qfq_1d[-1].bar_date < old_max_date:
                        logger.warning(
                            "Aborted destructive QFQ rebase for %s: new max %s < existing %s",
                            uid,
                            new_qfq_1d[-1].bar_date,
                            old_max_date,
                        )
                        return False

                    await session.execute(
                        delete(KlineBar).where(
                            KlineBar.security_id == sec_id,
                            KlineBar.adjust_mode == AdjustMode.QFQ.value,
                        )
                    )
                    await session.flush()

                for (tf, adj), bar_list in fetched.items():
                    await self._upsert_bars(session, sec_id, tf, adj, bar_list)

                await self._upsert_dividends(session, sec_id, dividends, authoritative=bool(factor_hash))
                if factor_hash:
                    sec.qfq_factor_hash = factor_hash
                sec.data_version += 1
                sec.updated_at = self._clock.now_utc()
                await session.commit()

            await self._cache.delete_prefix(f"ind:{uid}:")
            # Clear stale intraday quote cache once official EOD bar for >= quote.trade_date is persisted
            cached_q = await self.get_cached_quote(uid)
            if cached_q is not None and new_qfq_1d[-1].bar_date >= cached_q.trade_date and self._clock.is_cn_after_close():
                await self._cache.delete_prefix(f"quote:{uid}")
                self._quote_fingerprints.pop(uid, None)

            if needs_qfq_rebase:
                await self._events.publish(QfqRebasedEvent(security_uid=uid, new_factor_hash=factor_hash))
            return True

    async def sync_eod_batch(self, security_uids: Sequence[str]) -> int:
        """Fast batch incremental EOD archive (falls back to full rebase only when corporate action hash changes)."""
        unique_uids = [parse_security_uid(u)[2] for u in dict.fromkeys(security_uids)]
        if not unique_uids:
            return 0

        async with self._session_factory() as session:
            sec_rows = (
                await session.scalars(select(Security).where(Security.security_uid.in_(unique_uids)))
            ).all()
            sec_by_uid = {s.security_uid: s for s in sec_rows}
            sec_ids = [s.id for s in sec_rows]
            cnt_rows = (
                await session.execute(
                    select(KlineBar.security_id, func.count())
                    .where(
                        KlineBar.security_id.in_(sec_ids),
                        KlineBar.timeframe == Timeframe.DAY.value,
                        KlineBar.adjust_mode == AdjustMode.QFQ.value,
                    )
                    .group_by(KlineBar.security_id)
                )
            ).all() if sec_ids else ()
            cnt_by_id = {sid: int(c) for sid, c in cnt_rows}

        full_sync_uids: list[str] = []
        incremental_uids: list[str] = []
        div_results: dict[str, tuple[str, Sequence[DividendRecord]]] = {}

        for uid in unique_uids:
            sec = sec_by_uid.get(uid)
            if sec is None:
                continue
            try:
                f_hash, divs = await self._router.fetch_dividends(uid)
                div_results[uid] = (f_hash, divs)
            except Exception:
                f_hash, divs = "", ()
                div_results[uid] = ("", ())

            existing_1d = cnt_by_id.get(sec.id, 0)
            needs_full = existing_1d < 30 or bool(
                f_hash and ((sec.qfq_factor_hash and sec.qfq_factor_hash != f_hash) or not sec.qfq_factor_hash)
            )
            if needs_full:
                full_sync_uids.append(uid)
            else:
                incremental_uids.append(uid)

        today_sh = self._clock.market_today(Market.SH)
        after_close = self._clock.is_cn_after_close()
        succeeded: list[str] = []
        for uid in full_sync_uids:
            if await self.sync_single_security_full(uid, lookback_day=800):
                cached_q = await self.get_cached_quote(uid)
                if after_close and cached_q is not None and not cached_q.is_suspended and cached_q.trade_date == today_sh:
                    latest_1d = await self.load_persisted_bars(
                        uid, timeframe=Timeframe.DAY, adjust_mode=AdjustMode.QFQ, limit=1
                    )
                    if latest_1d and latest_1d[-1].bar_date >= today_sh:
                        succeeded.append(uid)
                else:
                    succeeded.append(uid)

        # Batch incremental fetch (chunks of 40 symbols x 12 recent bars) -> ~85%+ fewer TCP round-trips
        inc_counts = {Timeframe.DAY: 15, Timeframe.WEEK: 8, Timeframe.MONTH: 6}
        for idx in range(0, len(incremental_uids), 40):
            chunk = incremental_uids[idx : idx + 40]
            batch_bars: dict[tuple[Timeframe, AdjustMode], dict[str, Sequence[KlineBarData]]] = {}
            chunk_failed = False
            try:
                for tf, cnt in inc_counts.items():
                    for adj in (AdjustMode.QFQ, AdjustMode.NONE):
                        batch_bars[(tf, adj)] = await self._router.fetch_klines(
                            chunk, timeframe=tf, adjust_mode=adj, count=cnt
                        )
            except Exception:
                chunk_failed = True

            if chunk_failed:
                for uid in chunk:
                    if await self.sync_single_security_full(uid, lookback_day=30):
                        succeeded.append(uid)
                continue

            for uid in chunk:
                qfq_1d = batch_bars[(Timeframe.DAY, AdjustMode.QFQ)].get(uid, ())
                if not qfq_1d:
                    continue
                sec_info = sec_by_uid[uid]
                f_hash, divs = div_results.get(uid, ("", ()))
                qfq_drift_detected = False
                async with self._get_symbol_lock(uid):
                    async with self._session_factory() as session:
                        sec_row = await session.get(Security, sec_info.id)
                        if sec_row is None:
                            continue
                        hist_dates = [b.bar_date for b in qfq_1d if b.bar_date < today_sh]
                        if hist_dates:
                            db_hist = (
                                await session.execute(
                                    select(KlineBar.bar_date, KlineBar.close).where(
                                        KlineBar.security_id == sec_row.id,
                                        KlineBar.timeframe == Timeframe.DAY.value,
                                        KlineBar.adjust_mode == AdjustMode.QFQ.value,
                                        KlineBar.bar_date.in_(hist_dates),
                                    )
                                )
                            ).all()
                            db_close_by_dt = {dt: Decimal(str(cl)) for dt, cl in db_hist}
                            for b in qfq_1d:
                                old_c = db_close_by_dt.get(b.bar_date)
                                if old_c is not None and abs(old_c - b.close) > Decimal("0.001"):
                                    qfq_drift_detected = True
                                    break
                        if not qfq_drift_detected:
                            for tf in inc_counts:
                                for adj in (AdjustMode.QFQ, AdjustMode.NONE):
                                    blist = batch_bars[(tf, adj)].get(uid, ())
                                    await self._upsert_bars(session, sec_row.id, tf, adj, blist)
                            await self._upsert_dividends(
                                session, sec_row.id, divs, authoritative=bool(f_hash)
                            )
                            if f_hash:
                                sec_row.qfq_factor_hash = f_hash
                            sec_row.data_version += 1
                            sec_row.updated_at = self._clock.now_utc()
                            await session.commit()

                if qfq_drift_detected:
                    if await self.sync_single_security_full(uid, lookback_day=800, force_qfq_rebase=True):
                        succeeded.append(uid)
                    continue

                await self._cache.delete_prefix(f"ind:{uid}:")
                cached_q = await self.get_cached_quote(uid)
                has_today_active_quote = (
                    cached_q is not None
                    and not cached_q.is_suspended
                    and cached_q.trade_date == today_sh
                )
                if (
                    cached_q is not None
                    and qfq_1d[-1].bar_date >= cached_q.trade_date
                    and after_close
                ):
                    await self._cache.delete_prefix(f"quote:{uid}")
                    self._quote_fingerprints.pop(uid, None)
                if (not after_close) or (not has_today_active_quote) or qfq_1d[-1].bar_date >= today_sh:
                    succeeded.append(uid)

        if succeeded:
            await self._events.publish(
                BarsArchivedEvent(
                    security_uids=tuple(succeeded),
                    trade_date=self._clock.market_today(Market.SH),
                )
            )
        return len(succeeded)

    async def sync_annual_calendar(self, year: int | None = None) -> int:
        target_year = year or self._clock.market_today(Market.SH).year
        open_dates = await self._router.fetch_annual_open_dates(target_year)
        if not open_dates:
            return 0
        now = self._clock.now_utc()
        written = 0
        async with self._session_factory() as session:
            existing = {
                r.cal_date: r
                for r in (
                    await session.scalars(
                        select(TradingCalendar).where(TradingCalendar.market == "CN")
                    )
                ).all()
            }
            cur = date(target_year, 1, 1)
            end = date(target_year, 12, 31)
            while cur <= end:
                is_open = cur in open_dates
                row = existing.get(cur)
                if row is None:
                    session.add(
                        TradingCalendar(
                            market="CN",
                            cal_date=cur,
                            is_open=is_open,
                            source="AKSHARE_SYNC",
                            updated_at=now,
                        )
                    )
                    written += 1
                elif row.source == "AKSHARE_SYNC":
                    row.is_open = is_open
                    row.updated_at = now
                cur += timedelta(days=1)
            await session.commit()
        self._calendar_memo.clear()
        return written

    @staticmethod
    async def _upsert_bars(
        session: AsyncSession,
        security_id: int,
        timeframe: Timeframe,
        adjust_mode: AdjustMode,
        bars: Sequence[KlineBarData],
    ) -> None:
        if not bars:
            return

        # Collapse incoming bars per period bucket so only the latest bar_date in each week/month survives
        if timeframe == Timeframe.DAY:
            dedup_bars = list({b.bar_date: b for b in sorted(bars, key=lambda x: x.bar_date)}.values())
            query_since = dedup_bars[0].bar_date
        else:
            by_bucket: dict[tuple[int, int] | date, KlineBarData] = {}
            for b in sorted(bars, key=lambda x: x.bar_date):
                by_bucket[_period_bucket(b.bar_date, timeframe)] = b
            dedup_bars = list(by_bucket.values())
            lookback_pad = timedelta(days=10 if timeframe == Timeframe.WEEK else 35)
            query_since = dedup_bars[0].bar_date - lookback_pad

        existing_rows = (
            await session.scalars(
                select(KlineBar).where(
                    KlineBar.security_id == security_id,
                    KlineBar.timeframe == timeframe.value,
                    KlineBar.adjust_mode == adjust_mode.value,
                    KlineBar.bar_date >= query_since,
                )
            )
        ).all()

        # For weekly/monthly bars, delete any older partial-period DB rows superseded by a newer bar_date in the same ISO week / month
        if timeframe != Timeframe.DAY:
            incoming_by_bucket = {_period_bucket(b.bar_date, timeframe): b.bar_date for b in dedup_bars}
            deleted_any = False
            kept_rows: list[KlineBar] = []
            for r in existing_rows:
                target_dt = incoming_by_bucket.get(_period_bucket(r.bar_date, timeframe))
                if target_dt is not None and r.bar_date != target_dt:
                    await session.delete(r)
                    deleted_any = True
                else:
                    kept_rows.append(r)
            if deleted_any:
                await session.flush()
            existing_rows = kept_rows

        by_date = {r.bar_date: r for r in existing_rows}
        for b in dedup_bars:
            row = by_date.get(b.bar_date)
            if row is None:
                session.add(
                    KlineBar(
                        security_id=security_id,
                        timeframe=timeframe.value,
                        adjust_mode=adjust_mode.value,
                        bar_date=b.bar_date,
                        open=b.open,
                        high=b.high,
                        low=b.low,
                        close=b.close,
                        volume=b.volume,
                        amount=b.amount,
                    )
                )
            else:
                row.open = b.open
                row.high = b.high
                row.low = b.low
                row.close = b.close
                row.volume = b.volume
                row.amount = b.amount

    @staticmethod
    async def _upsert_dividends(
        session: AsyncSession,
        security_id: int,
        dividends: Sequence[DividendRecord],
        *,
        authoritative: bool = False,
    ) -> None:
        if not dividends and not authoritative:
            return
        existing = {
            r.ex_date: r
            for r in (
                await session.scalars(
                    select(DividendEvent).where(DividendEvent.security_id == security_id)
                )
            ).all()
        }
        incoming_dates = {d.ex_date for d in dividends}
        if authoritative:
            for ex_dt, old_row in list(existing.items()):
                if ex_dt not in incoming_dates:
                    await session.delete(old_row)
                    existing.pop(ex_dt, None)

        for div in dividends:
            row = existing.get(div.ex_date)
            if row is None:
                session.add(
                    DividendEvent(
                        security_id=security_id,
                        ex_date=div.ex_date,
                        cash_per_share=div.cash_per_share,
                    )
                )
            else:
                row.cash_per_share = div.cash_per_share

    @staticmethod
    def _serialize_quote(q: QuoteTick) -> dict[str, Any]:
        return {
            "security_uid": q.security_uid,
            "trade_date": q.trade_date.isoformat(),
            "open": str(q.open),
            "high": str(q.high),
            "low": str(q.low),
            "price": str(q.price),
            "prev_close": str(q.prev_close) if q.prev_close is not None else None,
            "volume": str(q.volume),
            "amount": str(q.amount) if q.amount is not None else None,
            "observed_at": q.observed_at.isoformat(),
        }

    @staticmethod
    def _deserialize_quote(data: dict[str, Any]) -> QuoteTick:
        return QuoteTick(
            security_uid=data["security_uid"],
            trade_date=date.fromisoformat(data["trade_date"]),
            open=Decimal(data["open"]),
            high=Decimal(data["high"]),
            low=Decimal(data["low"]),
            price=Decimal(data["price"]),
            prev_close=Decimal(data["prev_close"]) if data.get("prev_close") is not None else None,
            volume=Decimal(data["volume"]),
            amount=Decimal(data["amount"]) if data.get("amount") is not None else None,
            observed_at=datetime.fromisoformat(data["observed_at"]),
        )
