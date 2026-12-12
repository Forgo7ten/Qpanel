"""Tests for high-frequency (3~5s) intraday watchlist polling, shard isolation, caching, and zero-write alert scans."""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import event, select

from qpanel.adapters.providers.router import MarketDataRouter
from qpanel.adapters.providers.tdx_eltdx import TdxEltdxFeed
from qpanel.core.cache import MemoryCacheBackend
from qpanel.core.clock import MarketClock
from qpanel.core.config import QPanelSettings
from qpanel.core.container import AppContainer
from qpanel.core.events import EventBus
from qpanel.db.models import Security, SystemSetting
from qpanel.db.session import build_async_engine, build_session_factory, init_schema
from qpanel.domain.models import (
    AdjustMode,
    AssetType,
    KlineBarData,
    Market,
    QuotesSyncedEvent,
    QuoteTick,
    SecurityMeta,
    Timeframe,
)
from qpanel.main import create_app
from qpanel.ports.market_data import ProviderUnavailableError
from qpanel.services.auth_service import (
    SETTING_SYNC_INTERVAL,
    AuthService,
)
from qpanel.services.sync_service import SyncService


class CountingMarketProvider:
    """Test provider recording exact quote and K-line batch requests."""

    name = "counting_tdx"

    def __init__(self) -> None:
        self.factor_hash = "hash_hf_v1"
        self.fail_quotes = False
        self.quotes: dict[str, QuoteTick] = {}
        self.klines: dict[tuple[str, Timeframe, AdjustMode], Sequence[KlineBarData]] = {}
        self.quote_calls: list[tuple[str, ...]] = []
        self.kline_calls: list[tuple[Timeframe, AdjustMode, tuple[str, ...]]] = []

    async def fetch_security_catalog(self) -> Sequence[SecurityMeta]:
        return [
            SecurityMeta("SH.600519", Market.SH, "600519", "贵州茅台", AssetType.STOCK, "gzmt"),
            SecurityMeta("SZ.000858", Market.SZ, "000858", "五粮液", AssetType.STOCK, "wly"),
        ]

    async def fetch_quotes(self, security_uids: Sequence[str]) -> dict[str, QuoteTick]:
        self.quote_calls.append(tuple(security_uids))
        if self.fail_quotes:
            raise ProviderUnavailableError("simulated upstream outage")
        return {u: self.quotes[u] for u in security_uids if u in self.quotes}

    async def fetch_klines(
        self,
        security_uids: Sequence[str],
        *,
        timeframe: Timeframe,
        adjust_mode: AdjustMode,
        count: int,
    ) -> dict[str, Sequence[KlineBarData]]:
        self.kline_calls.append((timeframe, adjust_mode, tuple(security_uids)))
        out: dict[str, Sequence[KlineBarData]] = {}
        for uid in security_uids:
            bars = self.klines.get((uid, timeframe, adjust_mode), ())
            out[uid] = bars[-count:]
        return out

    async def fetch_dividends(self, security_uid: str) -> tuple[str, Sequence[Any]]:
        _ = security_uid
        return self.factor_hash, ()

    async def is_trading_day(self, market: Market, cal_date: date) -> bool | None:
        _ = market
        return cal_date.weekday() < 5

    async def aclose(self) -> None:
        pass


def _make_daily_bars(uid: str, end_day: date, n: int = 135, close_val: str = "100.00") -> list[KlineBarData]:
    c = Decimal(close_val)
    out: list[KlineBarData] = []
    for idx in range(n):
        d = end_day - timedelta(days=(n - 1 - idx))
        out.append(
            KlineBarData(
                security_uid=uid,
                timeframe=Timeframe.DAY,
                adjust_mode=AdjustMode.QFQ,
                bar_date=d,
                open=c,
                high=c + Decimal("1"),
                low=c - Decimal("1"),
                close=c,
                volume=Decimal("10000"),
                amount=Decimal("1000000"),
            )
        )
    return out


async def test_defaults_3s_admin_bounds_and_settings_cache_invalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("QPANEL_INTRADAY_SYNC_INTERVAL_SEC", raising=False)
    monkeypatch.delenv("QPANEL_MANUAL_REFRESH_COOLDOWN_SEC", raising=False)
    # 1. Verify defaults: 3s intraday polling interval & 3s manual refresh cooldown
    default_cfg = QPanelSettings(
        _env_file=None, app_env="test", database_url="sqlite+aiosqlite:///:memory:"
    )
    assert default_cfg.intraday_sync_interval_sec == 3
    assert default_cfg.manual_refresh_cooldown_sec == 3

    engine1 = build_async_engine("sqlite+aiosqlite:///:memory:")
    await init_schema(engine1)
    sf1 = build_session_factory(engine1)
    clock = MarketClock(lambda: datetime(2026, 12, 1, 2, 0, 0, tzinfo=UTC))

    auth1 = AuthService(sf1, default_cfg, clock)
    sys1 = await auth1.get_system_settings()
    assert sys1["intraday_sync_interval_sec"] == 3

    # Admin can configure custom intervals (e.g. 5s, 180s, or 3s) and values below 3s clamp to 3s,
    # while update_system_settings immediately invalidates the 5s in-memory settings cache.
    admin1, _ = await auth1.register_user(
        username="admin", email="admin@qpanel.dev", password="StrongPassword99!"
    )
    updated_5s = await auth1.update_system_settings(actor=admin1, intraday_sync_interval_sec=5)
    assert updated_5s["intraday_sync_interval_sec"] == 5
    assert (await auth1.get_system_settings())["intraday_sync_interval_sec"] == 5

    clamped_low = await auth1.update_system_settings(actor=admin1, intraday_sync_interval_sec=1)
    assert clamped_low["intraday_sync_interval_sec"] == 3
    assert (await auth1.get_system_settings())["intraday_sync_interval_sec"] == 3

    # Persisted custom admin interval (e.g. `45`) is loaded cleanly across fresh AuthService instances
    async with sf1() as session:
        row = await session.get(SystemSetting, SETTING_SYNC_INTERVAL)
        assert row is not None
        row.value_json = 45
        await session.commit()
    auth1_restarted = AuthService(sf1, default_cfg, clock)
    assert (await auth1_restarted.get_system_settings())["intraday_sync_interval_sec"] == 45
    await engine1.dispose()


async def test_tdx_eltdx_multi_shard_concurrency_and_bad_symbol_isolation() -> None:
    from eltdx.exceptions import ProtocolError

    created_clients = 0
    closed_clients = 0
    call_lock = threading.Lock()
    snapshot_calls: list[tuple[str, ...]] = []

    class FakeQuotesApi:
        def get_snapshots(self, symbols: list[str]) -> list[Any]:
            with call_lock:
                snapshot_calls.append(tuple(symbols))
            # Simulate concurrency across shards
            time.sleep(0.01)
            if "bj830999" in symbols:
                # Raise ProtocolError WITHOUT code in message to exercise binary-split isolation
                raise ProtocolError("malformed snapshot payload in batch")
            if "sz000999" in symbols:
                # Raise ProtocolError WITH code in message to exercise direct extraction fast-path
                raise ProtocolError("invalid symbol sz000999 in snapshot response")
            return [
                SimpleNamespace(
                    exchange=sym[:2],
                    code=sym[2:],
                    last_price=12.5,
                    pre_close_price=12.0,
                    open_price=12.1,
                    high_price=12.8,
                    low_price=12.0,
                    total_hand=1500,
                    amount=1875000.0,
                )
                for sym in symbols
            ]

    class FakePoolClient:
        def __init__(self) -> None:
            nonlocal created_clients
            created_clients += 1
            self.quotes = FakeQuotesApi()
            self.transport = SimpleNamespace(diagnostics=SimpleNamespace(state="RUNNING"))

        def close(self) -> None:
            nonlocal closed_clients
            closed_clients += 1

    feed = TdxEltdxFeed(client_factory=FakePoolClient, max_workers=4, bad_code_ttl_sec=3600.0)
    try:
        # Build 185 symbols across 3 shards (80 + 80 + 25), embedding two bad codes in different shards
        healthy_codes = [f"sh{600000 + i:06d}" for i in range(183)]
        batch = healthy_codes[:35] + ["bj830999"] + healthy_codes[35:110] + ["sz000999"] + healthy_codes[110:]

        quotes1 = await feed.fetch_raw_quotes(batch)
        # Connection pool MUST NOT be destroyed/recreated on symbol-level ProtocolError!
        assert created_clients == 1
        assert closed_clients == 0
        # All 183 healthy symbols are returned in the very same cycle
        assert len(quotes1) == 183

        # Second cycle hits `_bad_quote_codes` negative cache -> exactly 3 clean shard calls (80 + 80 + 23), 0 retries
        snapshot_calls.clear()
        quotes2 = await feed.fetch_raw_quotes(batch)
        assert len(quotes2) == 183
        assert len(snapshot_calls) == 3
        flattened_second = {c for call in snapshot_calls for c in call}
        assert "bj830999" not in flattened_second
        assert "sz000999" not in flattened_second
        assert created_clients == 1
        assert closed_clients == 0
    finally:
        await feed.aclose()


async def test_tdx_eltdx_resets_pool_only_on_dead_diagnostics_or_3_consecutive_timeouts() -> None:
    from eltdx.exceptions import ResponseTimeoutError

    created = 0
    closed = 0
    pool_state = ["RUNNING"]

    class TimeoutQuotesApi:
        def get_snapshots(self, symbols: list[str]) -> list[Any]:
            _ = symbols
            raise ResponseTimeoutError("upstream socket timeout")

    class StubClient:
        def __init__(self) -> None:
            nonlocal created
            created += 1
            self.quotes = TimeoutQuotesApi()

        @property
        def transport(self) -> Any:
            return SimpleNamespace(diagnostics=SimpleNamespace(state=pool_state[0]))

        def close(self) -> None:
            nonlocal closed
            closed += 1

    feed = TdxEltdxFeed(client_factory=StubClient, max_workers=2)
    try:
        # 1st & 2nd transient timeouts while pool is RUNNING -> keep client alive
        for _ in range(2):
            with pytest.raises(ProviderUnavailableError):
                await feed.fetch_raw_quotes(["sh600519"])
        assert created == 1
        assert closed == 0

        # 3rd consecutive timeout -> resets client pool
        with pytest.raises(ProviderUnavailableError):
            await feed.fetch_raw_quotes(["sh600519"])
        assert closed == 1

        # When diagnostics.state is FAILED, resets immediately on 1st failure
        pool_state[0] = "FAILED"
        with pytest.raises(ProviderUnavailableError):
            await feed.fetch_raw_quotes(["sh600519"])
        assert created == 2
        assert closed == 2
    finally:
        await feed.aclose()


async def test_strict_watch_items_pool_orphan_single_rule_exclusion_and_empty_short_circuit() -> None:
    provider = CountingMarketProvider()
    yesterday = date(2026, 11, 30)
    today = date(2026, 12, 1)
    for uid in ("SH.000001", "SH.000688", "SH.000300", "SH.600519"):
        for tf in (Timeframe.DAY, Timeframe.WEEK, Timeframe.MONTH):
            for adj in (AdjustMode.QFQ, AdjustMode.NONE):
                provider.klines[(uid, tf, adj)] = _make_daily_bars(uid, yesterday, close_val="100.00")
        provider.quotes[uid] = QuoteTick(
            security_uid=uid,
            trade_date=today,
            open=Decimal("101.00"),
            high=Decimal("105.00"),
            low=Decimal("100.50"),
            price=Decimal("104.00"),
            prev_close=Decimal("100.00"),
            volume=Decimal("25000"),
            amount=Decimal("2600000"),
            observed_at=datetime(2026, 12, 1, 2, 10, 0, tzinfo=UTC),
        )

    clock = MarketClock(lambda: datetime(2026, 12, 1, 2, 10, 0, tzinfo=UTC))  # 10:10 SH
    settings = QPanelSettings(
        app_env="test",
        database_url="sqlite+aiosqlite:///:memory:",
        enable_redis=False,
        enable_akshare_aux=False,
    )
    container = AppContainer(settings, clock=clock, cn_provider=provider)
    app = create_app(container)
    await container.startup()

    sse_events: list[QuotesSyncedEvent] = []

    async def _on_synced(ev: QuotesSyncedEvent) -> None:
        sse_events.append(ev)

    container.events.subscribe(QuotesSyncedEvent, _on_synced)

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await client.post(
                "/api/v1/auth/register",
                json={"username": "trader", "email": "t@qpanel.dev", "password": "StrongPassword99!"},
            )
            # Admin PATCH to 3s works; 2s rejected by 422 validation
            r_3s = await client.patch(
                "/api/v1/admin/settings", json={"intraday_sync_interval_sec": 3}
            )
            assert r_3s.status_code == 200
            assert r_3s.json()["data"]["intraday_sync_interval_sec"] == 3
            r_2s = await client.patch(
                "/api/v1/admin/settings", json={"intraday_sync_interval_sec": 2}
            )
            assert r_2s.status_code == 422

            await client.get("/api/v1/workspace/bootstrap")
            await client.post(
                "/api/v1/workspace/items", json={"security_uid": "SH.600519", "group_ids": []}
            )

            # Create an enabled SINGLE alert rule on SH.600519
            r_rule = await client.post(
                "/api/v1/alerts/rules",
                json={
                    "name": "茅台目标价",
                    "scope_type": "SINGLE",
                    "security_uid": "SH.600519",
                    "template_key": "PRICE_REACH_UP",
                    "template_params": {"target_price": 103.0},
                    "timeframe": "1d",
                    "adjust_mode": "none",
                    "trigger_stage": "INTRADAY",
                    "rearm_mode": "DAILY",
                    "channel_ids": [],
                },
            )
            assert r_rule.status_code == 200

            # Remove SH.600519 from watchlist (leaving the enabled SINGLE rule behind as an orphan)
            await client.delete("/api/v1/workspace/items/SH.600519")
            monitored_after_remove = await container.alert_service.get_all_monitored_security_uids()
            assert "SH.600519" not in monitored_after_remove

            provider.quote_calls.clear()
            res_without_mt = await container.scheduler.run_intraday_cycle(force=True)
            assert res_without_mt["alerts"] == 0
            polled_uids = {u for call in provider.quote_calls for u in call}
            assert "SH.600519" not in polled_uids

            # Remove remaining default benchmark items -> empty tracking pool short-circuits completely!
            for seeded_uid in list(monitored_after_remove):
                await client.delete(f"/api/v1/workspace/items/{seeded_uid}")
            assert await container.alert_service.get_all_monitored_security_uids() == set()

            provider.quote_calls.clear()
            sse_events.clear()
            empty_res = await container.scheduler.run_intraday_cycle(force=True)
            assert empty_res == {"quotes": 0, "alerts": 0}
            assert provider.quote_calls == []
            assert sse_events == []
    finally:
        await container.shutdown()


async def test_targeted_1m_fenshi_ttl_cache_zero_redundant_alert_state_writes_and_cache_dedup() -> None:
    provider = CountingMarketProvider()
    yesterday = date(2026, 11, 30)
    today = date(2026, 12, 1)

    uids = ("SH.000001", "SH.000688", "SH.000300", "SH.600519")
    for uid in uids:
        for tf in (Timeframe.DAY, Timeframe.WEEK, Timeframe.MONTH):
            for adj in (AdjustMode.QFQ, AdjustMode.NONE):
                provider.klines[(uid, tf, adj)] = _make_daily_bars(uid, yesterday, close_val="100.00")
        provider.quotes[uid] = QuoteTick(
            security_uid=uid,
            trade_date=today,
            open=Decimal("99.50"),
            high=Decimal("99.90"),
            low=Decimal("99.10"),
            price=Decimal("99.60"),  # Below 105.0 -> condition stays False in steady state
            prev_close=Decimal("100.00"),
            volume=Decimal("12000"),
            amount=Decimal("1195200"),
            observed_at=datetime(2026, 12, 1, 2, 15, 0, tzinfo=UTC),
        )

    # Populate 30 1-minute bars ONLY for SH.600519 (price stays calmly below trigger threshold)
    min_bars = [
        KlineBarData(
            security_uid="SH.600519",
            timeframe=Timeframe.MIN1,
            adjust_mode=AdjustMode.NONE,
            bar_date=today,
            open=Decimal("99.60"),
            high=Decimal("99.70"),
            low=Decimal("99.50"),
            close=Decimal("99.60"),
            volume=Decimal("400"),
            avg_price=Decimal("99.60"),
            bar_label=f"2026-12-01 09:{31 + i:02d}",
        )
        for i in range(25)
    ]
    provider.klines[("SH.600519", Timeframe.MIN1, AdjustMode.NONE)] = min_bars

    clock = MarketClock(lambda: datetime(2026, 12, 1, 2, 15, 0, tzinfo=UTC))  # 10:15 SH
    cache = MemoryCacheBackend()
    settings = QPanelSettings(
        app_env="test",
        database_url="sqlite+aiosqlite:///:memory:",
        enable_redis=False,
        enable_akshare_aux=False,
    )
    container = AppContainer(settings, clock=clock, cache=cache, cn_provider=provider)
    app = create_app(container)
    await container.startup()

    synced_events: list[QuotesSyncedEvent] = []

    async def _record_ev(ev: QuotesSyncedEvent) -> None:
        synced_events.append(ev)

    container.events.subscribe(QuotesSyncedEvent, _record_ev)

    sql_statements: list[str] = []

    def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany) -> None:  # type: ignore[no-untyped-def]
        _ = (conn, cursor, parameters, context, executemany)
        sql_statements.append(statement.strip().upper())

    event.listen(container.engine.sync_engine, "before_cursor_execute", _before_cursor_execute)

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await client.post(
                "/api/v1/auth/register",
                json={"username": "perfuser", "email": "p@qpanel.dev", "password": "StrongPassword99!"},
            )
            await client.get("/api/v1/workspace/bootstrap")
            await client.post(
                "/api/v1/workspace/items", json={"security_uid": "SH.600519", "group_ids": []}
            )

            # Create ALL_WATCHED (1d) across 4 watched symbols + SINGLE (1m) ONLY on SH.600519
            r_all_1d = await client.post(
                "/api/v1/alerts/rules",
                json={
                    "name": "全池日线突破105",
                    "scope_type": "ALL_WATCHED",
                    "template_key": "PRICE_REACH_UP",
                    "template_params": {"target_price": 105.0},
                    "timeframe": "1d",
                    "adjust_mode": "qfq",
                    "trigger_stage": "INTRADAY",
                    "rearm_mode": "EDGE",
                    "channel_ids": [],
                },
            )
            assert r_all_1d.status_code == 200

            r_single_1m = await client.post(
                "/api/v1/alerts/rules",
                json={
                    "name": "茅台分时冲高",
                    "scope_type": "SINGLE",
                    "security_uid": "SH.600519",
                    "template_key": "CUSTOM_FORMULA",
                    "condition_expr": "C >= 108.0",
                    "timeframe": "1m",
                    "adjust_mode": "none",
                    "trigger_stage": "INTRADAY",
                    "rearm_mode": "EDGE",
                    "channel_ids": [],
                },
            )
            assert r_single_1m.status_code == 200

            provider.kline_calls.clear()
            synced_events.clear()

            # Cycle 1: establishes baseline AlertStates, fetches 1m fenshi ONLY for ["SH.600519"]
            await container.scheduler.run_intraday_cycle(force=False)
            min1_calls_c1 = [
                uids_called
                for tf, _adj, uids_called in provider.kline_calls
                if tf == Timeframe.MIN1
            ]
            assert min1_calls_c1 == [("SH.600519",)]
            assert len(synced_events) == 1

            # Cycle 2 (identical quotes, within 10s 1m TTL, steady-state False alerts):
            # - 0 QuotesSyncedEvent broadcast (unchanged quote fingerprints)
            # - 0 upstream 1m fenshi calls (hits 10s short-TTL cache)
            # - 0 kline_bars SQL queries (hits `data_version` RAM cache)
            # - 0 alert_states INSERT/UPDATE writes!
            provider.kline_calls.clear()
            synced_events.clear()
            sql_statements.clear()

            await container.scheduler.run_intraday_cycle(force=False)
            assert synced_events == []
            assert [c for c in provider.kline_calls if c[0] == Timeframe.MIN1] == []
            alert_state_writes = [
                s
                for s in sql_statements
                if s.startswith(("INSERT", "UPDATE")) and "ALERT_STATES" in s
            ]
            kline_bar_reads = [s for s in sql_statements if "KLINE_BARS" in s]
            assert alert_state_writes == []
            assert kline_bar_reads == []

            # Verify IndicatorService fixed-key cell cache overwrites in place instead of growing keys on volume ticks
            await client.get("/api/v1/workspace/table?adjust=qfq")
            ind_keys_before = {k for k in cache._store if k.startswith("ind:")}
            assert len(ind_keys_before) > 0

            provider.quotes["SH.600519"] = QuoteTick(
                security_uid="SH.600519",
                trade_date=today,
                open=Decimal("99.50"),
                high=Decimal("100.20"),
                low=Decimal("99.10"),
                price=Decimal("100.10"),
                prev_close=Decimal("100.00"),
                volume=Decimal("15800"),
                amount=Decimal("1581580"),
                observed_at=datetime(2026, 12, 1, 2, 15, 5, tzinfo=UTC),
            )
            await container.scheduler.run_intraday_cycle(force=False)
            await client.get("/api/v1/workspace/table?adjust=qfq")
            ind_keys_after = {k for k in cache._store if k.startswith("ind:")}
            assert ind_keys_after == ind_keys_before
    finally:
        event.remove(container.engine.sync_engine, "before_cursor_execute", _before_cursor_execute)
        await container.shutdown()


async def test_persisted_bars_cache_invalidates_on_data_version_bump() -> None:
    engine = build_async_engine("sqlite+aiosqlite:///:memory:")
    await init_schema(engine)
    sf = build_session_factory(engine)
    cache = MemoryCacheBackend()
    events = EventBus()
    today = date(2026, 12, 1)
    clock = MarketClock(lambda: datetime(2026, 12, 1, 7, 25, 0, tzinfo=UTC))  # 15:25 post-close

    provider = CountingMarketProvider()
    for tf in (Timeframe.DAY, Timeframe.WEEK, Timeframe.MONTH):
        for adj in (AdjustMode.QFQ, AdjustMode.NONE):
            provider.klines[("SH.600519", tf, adj)] = _make_daily_bars(
                "SH.600519", date(2026, 11, 30), n=40, close_val="100.00"
            )
    router = MarketDataRouter()
    router.register_provider([Market.SH, Market.SZ, Market.BJ], provider)
    sync = SyncService(sf, router, cache, clock, events)

    await sync.get_or_register_security("SH.600519")
    await sync.sync_single_security_full("SH.600519")

    b1 = await sync.load_bars_batch_with_intraday(
        ["SH.600519"], [(Timeframe.DAY, AdjustMode.QFQ)], include_intraday=False
    )
    assert b1[("SH.600519", Timeframe.DAY, AdjustMode.QFQ)][-1].close == Decimal("100.00")

    # Archive today's EOD bar at 112.00 -> increments Security.data_version -> cache auto-invalidates!
    for tf in (Timeframe.DAY, Timeframe.WEEK, Timeframe.MONTH):
        for adj in (AdjustMode.QFQ, AdjustMode.NONE):
            provider.klines[("SH.600519", tf, adj)] = _make_daily_bars(
                "SH.600519", today, n=41, close_val="112.00"
            )
    await sync.sync_eod_batch(["SH.600519"])

    async with sf() as session:
        sec = await session.scalar(select(Security).where(Security.security_uid == "SH.600519"))
        assert sec is not None and sec.data_version >= 2

    b2 = await sync.load_bars_batch_with_intraday(
        ["SH.600519"], [(Timeframe.DAY, AdjustMode.QFQ)], include_intraday=False
    )
    assert b2[("SH.600519", Timeframe.DAY, AdjustMode.QFQ)][-1].bar_date == today
    assert b2[("SH.600519", Timeframe.DAY, AdjustMode.QFQ)][-1].close == Decimal("112.00")
    await engine.dispose()


async def test_scheduler_pre_open_alignment_and_exponential_backoff_recovery() -> None:
    provider = CountingMarketProvider()
    today = date(2026, 12, 1)
    now_box = [datetime(2026, 12, 1, 1, 24, 53, tzinfo=UTC)]  # 09:24:53 Asia/Shanghai (7s before 09:25:00)
    clock = MarketClock(lambda: now_box[0])
    settings = QPanelSettings(
        app_env="test",
        database_url="sqlite+aiosqlite:///:memory:",
        enable_redis=False,
        enable_akshare_aux=False,
        intraday_sync_interval_sec=5,
    )
    container = AppContainer(settings, clock=clock, cn_provider=provider)
    await container.startup()

    try:
        # 1. Pre-open alignment: 7s before 09:25:00 -> aligns sleep to ~7.0s instead of 15.0s;
        #    at 21:00:00 -> uses 15.0s low-power sleep
        sleep_pre_morning = container.scheduler._compute_non_trading_sleep_sec(
            clock.market_now(Market.SH), is_open_day=True
        )
        assert abs(sleep_pre_morning - 7.0) < 0.05

        lunch_dt = datetime(2026, 12, 1, 4, 59, 51, tzinfo=UTC)  # 12:59:51 SH (9s before 13:00:00)
        sleep_pre_afternoon = container.scheduler._compute_non_trading_sleep_sec(
            lunch_dt.astimezone(clock.market_now(Market.SH).tzinfo), is_open_day=True
        )
        assert abs(sleep_pre_afternoon - 9.0) < 0.05

        night_dt = datetime(2026, 12, 1, 13, 0, 0, tzinfo=UTC)  # 21:00:00 SH
        assert (
            container.scheduler._compute_non_trading_sleep_sec(
                night_dt.astimezone(clock.market_now(Market.SH).tzinfo), is_open_day=True
            )
            == 15.0
        )

        # 2. Seed a watched item during intraday window (10:00 SH) and test exponential backoff & recovery
        now_box[0] = datetime(2026, 12, 1, 2, 0, 0, tzinfo=UTC)
        user, _ = await container.auth_service.register_user(
            username="sched_admin", email="s@qpanel.dev", password="StrongPassword99!"
        )
        await container.watchlist_service.ensure_user_workspace_initialized(user.id)

        provider.fail_quotes = True
        expected_backoffs = [10.0, 20.0, 40.0, 60.0, 60.0]
        for idx, exp_b in enumerate(expected_backoffs, start=1):
            res = await container.scheduler.run_intraday_cycle(force=False)
            assert res == {"quotes": 0, "alerts": 0}
            assert container.scheduler.consecutive_failures == idx
            assert container.scheduler.backoff_delay_sec == exp_b

        # Upstream recovers -> backoff immediately resets to 0.0!
        provider.fail_quotes = False
        provider.quotes["SH.000001"] = QuoteTick(
            security_uid="SH.000001",
            trade_date=today,
            open=Decimal("3300"),
            high=Decimal("3320"),
            low=Decimal("3295"),
            price=Decimal("3315"),
            prev_close=Decimal("3300"),
            volume=Decimal("100000"),
            amount=Decimal("120000000"),
            observed_at=clock.now_utc(),
        )
        rec = await container.scheduler.run_intraday_cycle(force=False)
        assert rec["quotes"] == 1
        assert container.scheduler.consecutive_failures == 0
        assert container.scheduler.backoff_delay_sec == 0.0
    finally:
        await container.shutdown()
