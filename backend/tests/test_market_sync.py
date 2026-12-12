"""Tests for pluggable MarketDataRouter, suspended/09:25 filtering, dynamic K-line synthesis, and QFQ rebase."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from qpanel.adapters.providers.router import MarketDataRouter
from qpanel.adapters.providers.tdx_eltdx import TdxEltdxFeed, make_pinyin_abbr
from qpanel.adapters.providers.translator import CanonicalMarketTranslator
from qpanel.core.cache import MemoryCacheBackend
from qpanel.core.clock import MarketClock
from qpanel.core.events import EventBus
from qpanel.db.models import TradingCalendar
from qpanel.db.session import build_async_engine, build_session_factory, init_schema
from qpanel.domain.models import (
    AdjustMode,
    AssetType,
    DividendRecord,
    KlineBarData,
    Market,
    QuoteTick,
    SecurityMeta,
    Timeframe,
)
from qpanel.ports.market_data import (
    TdxCanonicalBar,
    TdxCanonicalCapitalChange,
    TdxCanonicalQuote,
    TdxCanonicalSecurity,
)
from qpanel.services.sync_service import SyncService


class FakeMarketProvider:
    name = "fake_tdx"

    def __init__(self) -> None:
        self.factor_hash = "hash_v1"
        self.quotes: dict[str, QuoteTick] = {}
        self.klines: dict[tuple[str, Timeframe, AdjustMode], Sequence[KlineBarData]] = {}
        self.dividends: dict[str, Sequence[DividendRecord]] = {}

    async def fetch_security_catalog(self) -> Sequence[SecurityMeta]:
        return [
            SecurityMeta("SH.600519", Market.SH, "600519", "贵州茅台", AssetType.STOCK, make_pinyin_abbr("贵州茅台")),
            SecurityMeta("SH.000300", Market.SH, "000300", "沪深300", AssetType.INDEX, make_pinyin_abbr("沪深300")),
        ]

    async def fetch_quotes(self, security_uids: Sequence[str]) -> dict[str, QuoteTick]:
        return {uid: self.quotes[uid] for uid in security_uids if uid in self.quotes}

    async def fetch_klines(
        self,
        security_uids: Sequence[str],
        *,
        timeframe: Timeframe,
        adjust_mode: AdjustMode,
        count: int,
    ) -> dict[str, Sequence[KlineBarData]]:
        out: dict[str, Sequence[KlineBarData]] = {}
        for uid in security_uids:
            bars = self.klines.get((uid, timeframe, adjust_mode), ())
            out[uid] = bars[-count:]
        return out

    async def fetch_dividends(self, security_uid: str) -> tuple[str, Sequence[DividendRecord]]:
        return self.factor_hash, self.dividends.get(security_uid, ())

    async def is_trading_day(self, market: Market, cal_date: date) -> bool | None:
        return cal_date.weekday() < 5

    async def aclose(self) -> None:
        pass


def _sample_bars(uid: str, tf: Timeframe, adj: AdjustMode, end_day: date, n: int = 35, price_offset: Decimal = Decimal("0")) -> list[KlineBarData]:
    step_days = 1 if tf == Timeframe.DAY else (7 if tf == Timeframe.WEEK else 31)
    bars: list[KlineBarData] = []
    for i in range(n):
        d = end_day - timedelta(days=step_days * (n - 1 - i))
        c = Decimal("1500.00") + Decimal(i) + price_offset
        bars.append(
            KlineBarData(
                security_uid=uid,
                timeframe=tf,
                adjust_mode=adj,
                bar_date=d,
                open=c - Decimal("2"),
                high=c + Decimal("5"),
                low=c - Decimal("5"),
                close=c,
                volume=Decimal("10000"),
                amount=Decimal("15000000"),
            )
        )
    return bars


async def test_intraday_synthesis_suspended_filter_and_atomic_qfq_rebase() -> None:
    engine = build_async_engine("sqlite+aiosqlite:///:memory:")
    await init_schema(engine)
    sf = build_session_factory(engine)
    cache = MemoryCacheBackend()
    events = EventBus()
    # 2026-12-01 Tuesday 10:30 Asia/Shanghai == 02:30 UTC
    clock = MarketClock(lambda: datetime(2026, 12, 1, 2, 30, 0, tzinfo=UTC))

    fake = FakeMarketProvider()
    router = MarketDataRouter()
    router.register_provider([Market.SH, Market.SZ, Market.BJ], fake)
    sync = SyncService(sf, router, cache, clock, events)

    await sync.sync_security_catalog()
    hits = await sync.search_securities("gzmt")
    assert len(hits) == 1 and hits[0]["security_uid"] == "SH.600519"

    # Populate yesterday's bars (up to 2026-11-30)
    yesterday = date(2026, 11, 30)
    for tf in (Timeframe.DAY, Timeframe.WEEK, Timeframe.MONTH):
        for adj in (AdjustMode.QFQ, AdjustMode.NONE):
            fake.klines[("SH.600519", tf, adj)] = _sample_bars("SH.600519", tf, adj, yesterday)
    fake.dividends["SH.600519"] = [DividendRecord("SH.600519", date(2026, 6, 20), Decimal("30.876"))]

    assert await sync.sync_single_security_full("SH.600519") is True

    # 1. Suspended quote (volume=0) MUST NOT append a fake bar for 2026-12-01
    fake.quotes["SH.600519"] = QuoteTick(
        security_uid="SH.600519",
        trade_date=date(2026, 12, 1),
        open=Decimal("1534"),
        high=Decimal("1534"),
        low=Decimal("1534"),
        price=Decimal("1534"),
        prev_close=Decimal("1534"),
        volume=Decimal("0"),
        amount=Decimal("0"),
        observed_at=clock.now_utc(),
    )
    await sync.sync_intraday_quotes(["SH.600519"])
    bars_suspended = await sync.load_bars_with_intraday(
        "SH.600519", timeframe=Timeframe.DAY, adjust_mode=AdjustMode.QFQ
    )
    assert bars_suspended[-1].bar_date == yesterday
    assert bars_suspended[-1].is_intraday_dynamic is False

    # 2. Active quote (volume > 0, 10:30 SH time) synthesizes live 1d bar and merges into 1w bar
    fake.quotes["SH.600519"] = QuoteTick(
        security_uid="SH.600519",
        trade_date=date(2026, 12, 1),
        open=Decimal("1535"),
        high=Decimal("1560"),
        low=Decimal("1530"),
        price=Decimal("1555"),
        prev_close=Decimal("1534"),
        volume=Decimal("25000"),
        amount=Decimal("38000000"),
        observed_at=clock.now_utc(),
    )
    await sync.sync_intraday_quotes(["SH.600519"])
    bars_live = await sync.load_bars_with_intraday(
        "SH.600519", timeframe=Timeframe.DAY, adjust_mode=AdjustMode.QFQ
    )
    assert bars_live[-1].bar_date == date(2026, 12, 1)
    assert bars_live[-1].close == Decimal("1555")
    assert bars_live[-1].is_intraday_dynamic is True

    week_live = await sync.load_bars_with_intraday(
        "SH.600519", timeframe=Timeframe.WEEK, adjust_mode=AdjustMode.QFQ
    )
    # 2026-11-30 (Mon) and 2026-12-01 (Tue) are in the same ISO week -> merged into single dynamic weekly bar!
    assert len(week_live) == 35
    assert week_live[-1].close == Decimal("1555")
    assert week_live[-1].is_intraday_dynamic is True

    # 3. TTM Dividend Yield check
    div_info = await sync.get_ttm_dividend_info("SH.600519", Decimal("1543.80"))
    assert abs(div_info["ttm_yield_pct"] - 2.0) < 0.01

    # 4. Destructive QFQ rebase guard: if factor_hash changes but upstream returns regressed date, abort rebase!
    fake.factor_hash = "hash_v2_ex_dividend"
    fake.klines[("SH.600519", Timeframe.DAY, AdjustMode.QFQ)] = _sample_bars(
        "SH.600519", Timeframe.DAY, AdjustMode.QFQ, date(2026, 11, 20), price_offset=Decimal("-20")
    )
    assert await sync.sync_single_security_full("SH.600519") is False

    # Valid QFQ rebase succeeds atomically
    fake.klines[("SH.600519", Timeframe.DAY, AdjustMode.QFQ)] = _sample_bars(
        "SH.600519", Timeframe.DAY, AdjustMode.QFQ, date(2026, 12, 1), price_offset=Decimal("-20")
    )
    assert await sync.sync_single_security_full("SH.600519") is True

    await engine.dispose()


class DummyRawTdxFeed:
    name = "dummy_raw_feed"

    async def fetch_raw_catalog(self) -> Sequence[TdxCanonicalSecurity]:
        return [
            TdxCanonicalSecurity("sh", "600519", "贵州茅台"),
            TdxCanonicalSecurity("bj", "920001", "北证样例"),
            TdxCanonicalSecurity("sh", "510300", "沪深300ETF"),
        ]

    async def fetch_raw_quotes(self, tdx_full_codes: Sequence[str]) -> Sequence[TdxCanonicalQuote]:
        out: list[TdxCanonicalQuote] = []
        for sym in tdx_full_codes:
            if sym == "sh600519":
                out.append(
                    TdxCanonicalQuote(
                        exchange="sh",
                        code="600519",
                        open_price=1510.0,
                        high_price=1530.0,
                        low_price=1505.0,
                        last_price=1525.5,
                        pre_close_price=1500.0,
                        total_hand=12345.0,
                        amount=188000000.0,
                    )
                )
        return out

    async def fetch_raw_klines(
        self,
        tdx_full_codes: Sequence[str],
        *,
        period: str,
        adjust: str,
        count: int,
    ) -> dict[str, Sequence[TdxCanonicalBar]]:
        _ = (period, adjust)
        out: dict[str, Sequence[TdxCanonicalBar]] = {}
        for sym in tdx_full_codes:
            if sym == "sz000002":
                # Poisoned negative close bar on one symbol must be isolated without breaking SH.600519
                out[sym] = [
                    TdxCanonicalBar("sz", "000002", date(2026, 11, 28), 10.0, 11.0, 9.0, -5.0, 100.0)
                ]
            else:
                out[sym] = [
                    TdxCanonicalBar(
                        exchange=sym[:2],
                        code=sym[2:],
                        bar_date=date(2026, 11, 28),
                        open_price=1500.0,
                        high_price=1520.0,
                        low_price=1495.0,
                        close_price=1515.0,
                        volume_lots=9800.0,
                        amount=148000000.0,
                    )
                ][-count:]
        return out

    async def fetch_raw_capital_changes(
        self, tdx_full_code: str
    ) -> Sequence[TdxCanonicalCapitalChange]:
        return [
            TdxCanonicalCapitalChange(
                exchange=tdx_full_code[:2],
                code=tdx_full_code[2:],
                event_date=date(2026, 6, 20),
                category=1,
                c1_cash_per_10=308.76,
            )
        ]

    async def check_raw_trading_day(self, exchange: str, cal_date: date) -> bool | None:
        _ = exchange
        return cal_date.weekday() < 5

    async def aclose(self) -> None:
        pass


async def test_canonical_market_translator_and_eltdx_quote_snapshot_fields() -> None:
    clock = MarketClock(lambda: datetime(2026, 12, 1, 2, 30, 0, tzinfo=UTC))
    translator = CanonicalMarketTranslator(DummyRawTdxFeed(), clock=clock)

    catalog = await translator.fetch_security_catalog()
    by_uid = {item.security_uid: item for item in catalog}
    assert by_uid["SH.600519"].asset_type == AssetType.STOCK
    assert by_uid["BJ.920001"].market == Market.BJ
    assert by_uid["SH.510300"].asset_type == AssetType.ETF
    # Core indices are automatically injected by translator
    assert by_uid["SH.000300"].asset_type == AssetType.INDEX

    quotes = await translator.fetch_quotes(["SH.600519"])
    q = quotes["SH.600519"]
    assert q.trade_date == date(2026, 12, 1)
    assert q.open == Decimal("1510.0000")
    assert q.prev_close == Decimal("1500.0000")
    assert q.volume == Decimal("12345.0000")

    # Poison-pill isolation: SZ.000002 has poisoned bar, SH.600519 still succeeds
    klines = await translator.fetch_klines(
        ["SH.600519", "SZ.000002"],
        timeframe=Timeframe.DAY,
        adjust_mode=AdjustMode.QFQ,
        count=10,
    )
    assert len(klines["SH.600519"]) == 1
    assert "SZ.000002" not in klines

    f_hash, divs = await translator.fetch_dividends("SH.600519")
    assert len(f_hash) == 64
    # 308.76 per 10 shares -> 30.8760 per share
    assert divs[0].cash_per_share == Decimal("30.8760")

    # Verify TdxEltdxFeed maps real eltdx QuoteSnapshot attributes accurately
    from eltdx.models import QuoteSnapshot

    class StubQuotesApi:
        def get_snapshots(self, symbols: list[str]) -> list[QuoteSnapshot]:
            _ = symbols
            return [
                QuoteSnapshot(
                    exchange="sh",
                    market_id=1,
                    code="600519",
                    active1=100,
                    last_price=1520.0,
                    pre_close_price=1500.0,
                    open_price=1505.0,
                    high_price=1528.0,
                    low_price=1501.0,
                    time_raw=103000,
                    unknown_after_time_raw=0,
                    total_hand=20500,
                    current_hand=12,
                    amount=312000000.0,
                    amount_raw=0,
                    inside_dish=10000,
                    outer_disc=10500,
                    unknown_after_outer_raw=0,
                    open_amount_raw=0,
                    open_amount_yuan=0.0,
                    buy_levels=(),
                    sell_levels=(),
                    tail_raw=b"",
                )
            ]

    class StubTdxClient:
        def __init__(self) -> None:
            self.quotes = StubQuotesApi()

    feed = TdxEltdxFeed(client_factory=StubTdxClient)
    raw_quotes = await feed.fetch_raw_quotes(["sh600519"])
    assert len(raw_quotes) == 1
    assert raw_quotes[0].open_price == 1505.0
    assert raw_quotes[0].pre_close_price == 1500.0
    assert raw_quotes[0].total_hand == 20500
    await feed.aclose()


async def test_weekly_monthly_dedup_full_rebase_and_holiday_guard() -> None:
    engine = build_async_engine("sqlite+aiosqlite:///:memory:")
    await init_schema(engine)
    sf = build_session_factory(engine)
    cache = MemoryCacheBackend()
    events = EventBus()
    clock = MarketClock(lambda: datetime(2026, 12, 2, 2, 30, 0, tzinfo=UTC))

    fake = FakeMarketProvider()
    router = MarketDataRouter()
    router.register_provider([Market.SH, Market.SZ, Market.BJ], fake)
    sync = SyncService(sf, router, cache, clock, events)
    await sync.sync_security_catalog()

    # 1. Seed 450 daily bars + partial weekly/monthly bar on Monday 2026-11-30
    day1 = date(2026, 11, 30)
    day2 = date(2026, 12, 1)  # Same ISO week as 2026-11-30, new month (Dec)
    day3 = date(2026, 12, 2)  # Same ISO week AND same month (Dec) as 2026-12-01
    for adj in (AdjustMode.QFQ, AdjustMode.NONE):
        fake.klines[("SH.600519", Timeframe.DAY, adj)] = _sample_bars("SH.600519", Timeframe.DAY, adj, day1, n=450)
        fake.klines[("SH.600519", Timeframe.WEEK, adj)] = [
            KlineBarData("SH.600519", Timeframe.WEEK, adj, day1, Decimal("1500"), Decimal("1510"), Decimal("1490"), Decimal("1505"), Decimal("10000"))
        ]
        fake.klines[("SH.600519", Timeframe.MONTH, adj)] = [
            KlineBarData("SH.600519", Timeframe.MONTH, adj, day2, Decimal("1505"), Decimal("1520"), Decimal("1500"), Decimal("1515"), Decimal("12000"))
        ]
    await sync.sync_single_security_full("SH.600519")

    # Next day EOD updates same-week bar (2026-12-02) and same-month bar (2026-12-02)
    for adj in (AdjustMode.QFQ, AdjustMode.NONE):
        fake.klines[("SH.600519", Timeframe.DAY, adj)] = _sample_bars("SH.600519", Timeframe.DAY, adj, day3, n=452)
        fake.klines[("SH.600519", Timeframe.WEEK, adj)] = [
            KlineBarData("SH.600519", Timeframe.WEEK, adj, day3, Decimal("1500"), Decimal("1530"), Decimal("1490"), Decimal("1528"), Decimal("28000"))
        ]
        fake.klines[("SH.600519", Timeframe.MONTH, adj)] = [
            KlineBarData("SH.600519", Timeframe.MONTH, adj, day3, Decimal("1505"), Decimal("1530"), Decimal("1500"), Decimal("1528"), Decimal("20000"))
        ]
    await sync.sync_eod_batch(["SH.600519"])

    w_bars = await sync.load_bars_with_intraday("SH.600519", timeframe=Timeframe.WEEK, adjust_mode=AdjustMode.QFQ)
    m_bars = await sync.load_bars_with_intraday("SH.600519", timeframe=Timeframe.MONTH, adjust_mode=AdjustMode.QFQ)
    # Same-week 2026-11-30 bar was replaced by 2026-12-02 (no duplicate ISO week!)
    assert [b.bar_date for b in w_bars] == [day3]
    # Same-month 2026-12-01 bar was replaced by 2026-12-02 (no duplicate December bar!)
    assert [b.bar_date for b in m_bars] == [day3]

    # 2. QFQ factor hash change during sync_eod_batch MUST preserve full >=450 bar history!
    fake.factor_hash = "hash_v2_rebase_full"
    fake.klines[("SH.600519", Timeframe.DAY, AdjustMode.QFQ)] = _sample_bars(
        "SH.600519", Timeframe.DAY, AdjustMode.QFQ, day3, n=452, price_offset=Decimal("-15")
    )
    synced_count = await sync.sync_eod_batch(["SH.600519"])
    assert synced_count == 1
    rebased_day_bars = await sync.load_bars_with_intraday(
        "SH.600519", timeframe=Timeframe.DAY, adjust_mode=AdjustMode.QFQ, limit=500
    )
    assert len(rebased_day_bars) == 452
    assert rebased_day_bars[-1].close == Decimal("1500.00") + Decimal(451) - Decimal("15")

    # 3. Holiday in TradingCalendar blocks fake intraday quote synthesis
    async with sf() as session:
        session.add(
            TradingCalendar(
                market=Market.SH.value,
                cal_date=day3,
                is_open=False,
                source="ADMIN_OVERRIDE",
            )
        )
        await session.commit()

    fake.quotes["SH.600519"] = QuoteTick(
        security_uid="SH.600519",
        trade_date=day3,
        open=Decimal("1530"),
        high=Decimal("1550"),
        low=Decimal("1525"),
        price=Decimal("1545"),
        prev_close=Decimal("1528"),
        volume=Decimal("18000"),
        amount=Decimal("27000000"),
        observed_at=clock.now_utc(),
    )
    synced_holiday = await sync.sync_intraday_quotes(["SH.600519"])
    assert synced_holiday == {}

    await engine.dispose()
