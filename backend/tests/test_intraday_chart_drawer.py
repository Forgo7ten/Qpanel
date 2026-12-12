"""Tests for right-side drawer 1m intraday fenshi chart, AVGP precision/index leading line, and session calibration."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx

from qpanel.adapters.providers.translator import CanonicalMarketTranslator, normalize_fenshi_hhmm
from qpanel.core.clock import MarketClock
from qpanel.core.config import QPanelSettings
from qpanel.core.container import AppContainer
from qpanel.db.models import TradingCalendar
from qpanel.domain.models import (
    AdjustMode,
    KlineBarData,
    QuoteTick,
    Timeframe,
    TriggerStage,
)
from qpanel.main import create_app
from qpanel.ports.market_data import (
    TdxCanonicalBar,
    TdxCanonicalCapitalChange,
    TdxCanonicalMinutePoint,
    TdxCanonicalQuote,
    TdxCanonicalSecurity,
)
from tests.test_market_sync import FakeMarketProvider


def _build_1d_history(
    uid: str,
    adj: AdjustMode,
    dated_closes: Sequence[tuple[date, Decimal]],
) -> list[KlineBarData]:
    out: list[KlineBarData] = []
    for dt_val, c_val in dated_closes:
        out.append(
            KlineBarData(
                security_uid=uid,
                timeframe=Timeframe.DAY,
                adjust_mode=adj,
                bar_date=dt_val,
                open=c_val - Decimal("0.010"),
                high=c_val + Decimal("0.015"),
                low=c_val - Decimal("0.015"),
                close=c_val,
                volume=Decimal("50000"),
                amount=Decimal("73000000"),
            )
        )
    return out


def _build_fenshi_bars(
    uid: str,
    bar_dt: date,
    count: int,
    *,
    base_price: Decimal,
    step_price: Decimal,
    avg_offset: Decimal = Decimal("0"),
    override_avg_at: dict[int, Decimal | None] | None = None,
) -> list[KlineBarData]:
    bars: list[KlineBarData] = []
    overrides = override_avg_at or {}
    for idx in range(count):
        hhmm = normalize_fenshi_hhmm("", idx)
        p = base_price + step_price * Decimal(idx % 7)
        avg: Decimal | None = overrides.get(idx, p + avg_offset) if idx in overrides else (p + avg_offset)
        bars.append(
            KlineBarData(
                security_uid=uid,
                timeframe=Timeframe.MIN1,
                adjust_mode=AdjustMode.NONE,
                bar_date=bar_dt,
                open=p,
                high=p,
                low=p,
                close=p,
                volume=Decimal(100 + idx * 5),
                is_intraday_dynamic=True,
                avg_price=avg,
                bar_label=f"{bar_dt.isoformat()} {hhmm}",
            )
        )
    return bars


def _assert_no_nan_or_inf(obj: Any) -> None:
    if isinstance(obj, float):
        assert math.isfinite(obj), f"Found non-finite float in payload: {obj}"
    elif isinstance(obj, dict):
        for v in obj.values():
            _assert_no_nan_or_inf(v)
    elif isinstance(obj, list):
        for item in obj:
            _assert_no_nan_or_inf(item)


class _StubRawMinuteFeed:
    name = "stub_minute_feed"

    async def fetch_raw_catalog(self) -> Sequence[TdxCanonicalSecurity]:
        return ()

    async def fetch_raw_quotes(self, tdx_full_codes: Sequence[str]) -> Sequence[TdxCanonicalQuote]:
        _ = tdx_full_codes
        return ()

    async def fetch_raw_klines(
        self,
        tdx_full_codes: Sequence[str],
        *,
        period: str,
        adjust: str,
        count: int,
    ) -> dict[str, Sequence[TdxCanonicalBar]]:
        _ = (tdx_full_codes, period, adjust, count)
        return {}

    async def fetch_raw_today_minutes(
        self, tdx_full_codes: Sequence[str]
    ) -> dict[str, Sequence[TdxCanonicalMinutePoint]]:
        _ = tdx_full_codes
        return {
            "sh513530": [
                TdxCanonicalMinutePoint("sh", "513530", "9:31", "1.461", "1.4608", 1200),
                TdxCanonicalMinutePoint("sh", "513530", "2026-12-01 09:32", "1.463", "1.4617", 950),
                TdxCanonicalMinutePoint("sh", "513530", "09:33:00", "1.464", "0", 800),
                TdxCanonicalMinutePoint("sh", "513530", "#4", "1.465", "1.4629", 1100),
            ],
            "sh000001": [
                TdxCanonicalMinutePoint("sh", "000001", "09:31", "3305.20", "3368.45", 88000),
            ],
        }

    async def fetch_raw_capital_changes(
        self, tdx_full_code: str
    ) -> Sequence[TdxCanonicalCapitalChange]:
        _ = tdx_full_code
        return ()

    async def check_raw_trading_day(self, exchange: str, cal_date: date) -> bool | None:
        _ = (exchange, cal_date)
        return True

    async def aclose(self) -> None:
        pass


async def test_translator_normalizes_1m_hhmm_labels_and_preserves_avg_price() -> None:
    clock = MarketClock(lambda: datetime(2026, 12, 1, 2, 10, 0, tzinfo=UTC))  # 10:10 SH
    translator = CanonicalMarketTranslator(_StubRawMinuteFeed(), clock=clock)
    res = await translator.fetch_klines(
        ["SH.513530", "SH.000001"],
        timeframe=Timeframe.MIN1,
        adjust_mode=AdjustMode.NONE,
        count=240,
    )
    etf_bars = res["SH.513530"]
    assert [b.bar_label for b in etf_bars] == [
        "2026-12-01 09:31",
        "2026-12-01 09:32",
        "2026-12-01 09:33",
        "2026-12-01 09:34",
    ]
    assert etf_bars[0].avg_price == Decimal("1.4608")
    assert etf_bars[2].avg_price is None  # avg_price <= 0 kept bar alive with avg_price=None
    idx_bars = res["SH.000001"]
    assert idx_bars[0].bar_label == "2026-12-01 09:31"
    assert idx_bars[0].avg_price == Decimal("3368.4500")


async def test_intraday_1m_chart_etf_precision_index_leading_and_column_guard() -> None:
    fake_tdx = FakeMarketProvider()
    # Build 32 trading days ending on Wednesday 2026-12-02 and Thursday 2026-12-03
    base_days: list[tuple[date, Decimal]] = []
    d_cursor = date(2026, 10, 19)
    while d_cursor <= date(2026, 12, 1):
        if d_cursor.weekday() < 5:
            base_days.append((d_cursor, Decimal("1.435")))
        d_cursor = date.fromordinal(d_cursor.toordinal() + 1)
    base_days.append((date(2026, 12, 2), Decimal("1.442")))
    base_days.append((date(2026, 12, 3), Decimal("1.458")))

    etf_uid = "SH.513530"
    idx_uid = "SH.000001"
    for tf in (Timeframe.DAY, Timeframe.WEEK, Timeframe.MONTH):
        for adj in (AdjustMode.QFQ, AdjustMode.NONE):
            fake_tdx.klines[(etf_uid, tf, adj)] = _build_1d_history(etf_uid, adj, base_days)
            idx_days = [(dt_v, Decimal("3290.00") + Decimal(i)) for i, (dt_v, _) in enumerate(base_days)]
            fake_tdx.klines[(idx_uid, tf, adj)] = _build_1d_history(idx_uid, adj, idx_days)

    # Live trading session on Thursday 2026-12-03 vs Friday? Let's test live on Wednesday-next:
    # Step A: Live trading on Thursday 2026-12-03 10:35 Asia/Shanghai (02:35 UTC)
    # Wait: for live trading on 2026-12-03, persisted 1d history is up to 2026-12-02 (close 1.442)
    for tf in (Timeframe.DAY, Timeframe.WEEK, Timeframe.MONTH):
        for adj in (AdjustMode.QFQ, AdjustMode.NONE):
            fake_tdx.klines[(etf_uid, tf, adj)] = _build_1d_history(etf_uid, adj, base_days[:-1])

    fake_tdx.klines[(etf_uid, Timeframe.MIN1, AdjustMode.NONE)] = _build_fenshi_bars(
        etf_uid,
        date(2026, 12, 3),
        45,
        base_price=Decimal("1.461"),
        step_price=Decimal("0.001"),
        avg_offset=Decimal("0.0007"),  # 4-decimal AVGP e.g. 1.4617
    )
    # Index SH.000001: yellow leading line exceeds day's high (3385.50 > 3311.00, +2.4%),
    # while index 10 has a poisoned outlier (+45% -> 4800.00) and index 11 has 0 -> sanitized to None
    fake_tdx.klines[(idx_uid, Timeframe.MIN1, AdjustMode.NONE)] = _build_fenshi_bars(
        idx_uid,
        date(2026, 12, 3),
        30,
        base_price=Decimal("3305.00"),
        step_price=Decimal("1.00"),
        avg_offset=Decimal("75.25"),
        override_avg_at={
            10: Decimal("4800.00"),
            11: None,
        },
    )

    now_box = [datetime(2026, 12, 3, 2, 35, 0, tzinfo=UTC)]  # 2026-12-03 10:35 SH
    clock = MarketClock(lambda: now_box[0])
    settings = QPanelSettings(
        app_env="test",
        database_url="sqlite+aiosqlite:///:memory:",
        enable_redis=False,
        enable_akshare_aux=False,
    )
    container = AppContainer(settings, clock=clock, cn_provider=fake_tdx)
    app = create_app(container)
    await container.startup()

    try:
        fake_tdx.quotes[etf_uid] = QuoteTick(
            security_uid=etf_uid,
            trade_date=date(2026, 12, 3),
            open=Decimal("1.455"),
            high=Decimal("1.468"),
            low=Decimal("1.452"),
            price=Decimal("1.465"),
            prev_close=Decimal("1.440"),  # Ex-dividend adjusted prev_close takes priority when live!
            volume=Decimal("128000"),
            amount=Decimal("187000000"),
            observed_at=clock.now_utc(),
        )
        await container.sync_service.sync_intraday_quotes([etf_uid])

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            reg = await client.post(
                "/api/v1/auth/register",
                json={
                    "username": "drawer_tester",
                    "email": "drawer@qpanel.dev",
                    "password": "StrongPassword99!",
                },
            )
            assert reg.status_code == 200

            # 1. Live 1m chart for 3-decimal ETF SH.513530 passing adjust=qfq -> silently handled as none
            r_etf = await client.get(f"/api/v1/securities/{etf_uid}/chart?timeframe=1m&adjust=qfq")
            assert r_etf.status_code == 200
            d_etf = r_etf.json()["data"]
            _assert_no_nan_or_inf(d_etf)

            assert d_etf["price_decimals"] == 3
            assert d_etf["session_date"] == "2026-12-03"
            assert d_etf["session_status"] == "live"
            assert d_etf["prev_close"] == 1.44
            assert len(d_etf["bars"]) == 45
            assert d_etf["bars"][0]["date"] == "2026-12-03 09:31"
            assert d_etf["bars"][-1]["date"] == "2026-12-03 10:15"

            avgp_series = d_etf["overlays"]["AVGP"]
            assert len(avgp_series) == 45
            # Verify 4-decimal precision preserved (1.461 + 0.0007 == 1.4617, not quantized to 1.462)
            assert avgp_series[0] == 1.4617

            sub = d_etf["sub_indicators"]
            assert set(sub.keys()) == {"MACD", "KDJ", "RSI"}
            assert len(sub["MACD"]["dif"]) == 45
            assert sub["MACD"]["dif"][-1] is not None
            assert sub["KDJ"]["k"][-1] is not None
            assert sub["RSI"]["rsi14"][-1] is not None
            # Leading warmup values in RSI/KDJ are cleanly sanitized to None (JSON null)
            assert sub["RSI"]["rsi14"][0] is None
            assert sub["KDJ"]["k"][0] is None

            # Non-intraday 1d chart returns null for prev_close / session_date / session_status
            r_1d = await client.get(f"/api/v1/securities/{etf_uid}/chart?timeframe=1d&adjust=qfq")
            assert r_1d.status_code == 200
            d_1d = r_1d.json()["data"]
            assert d_1d["prev_close"] is None
            assert d_1d["session_date"] is None
            assert d_1d["session_status"] is None

            # 2. Index SH.000001 leading yellow line exceeding day high is preserved; >25% outlier is null
            r_idx = await client.get(f"/api/v1/securities/{idx_uid}/chart?timeframe=1m&adjust=none")
            assert r_idx.status_code == 200
            d_idx = r_idx.json()["data"]
            _assert_no_nan_or_inf(d_idx)
            max_bar_high = max(b["high"] for b in d_idx["bars"])
            idx_avgp = d_idx["overlays"]["AVGP"]
            assert idx_avgp[0] == 3380.25
            assert idx_avgp[0] > max_bar_high
            assert idx_avgp[10] is None  # +45% poisoned outlier sanitized to null
            assert idx_avgp[11] is None  # missing/zero avg_price sanitized to null

            # 3. Watchlist table add-column endpoint MUST still reject timeframe="1m" with HTTP 400
            r_col = await client.post(
                "/api/v1/workspace/columns",
                json={
                    "column_type": "BUILTIN",
                    "indicator_key": "MA",
                    "timeframe": "1m",
                    "params": {"period": 5},
                },
            )
            assert r_col.status_code == 400
            assert r_col.json()["error"]["code"] == "INVALID_TIMEFRAME"

            # 4. Holiday & Pre-Open 09:20 calibration + AlertService pre-09:30 safety lock check
            # Archive Thursday 2026-12-03 official 1d bar (close=1.458; previous 2026-12-02 close=1.442)
            for tf in (Timeframe.DAY, Timeframe.WEEK, Timeframe.MONTH):
                for adj in (AdjustMode.QFQ, AdjustMode.NONE):
                    fake_tdx.klines[(etf_uid, tf, adj)] = _build_1d_history(etf_uid, adj, base_days)
            assert await container.sync_service.sync_single_security_full(etf_uid) is True
            container.sync_service._minutes_memo.clear()
            container.sync_service._calendar_memo.clear()

            # Mark Friday 2026-12-04 as an official holiday in TradingCalendar
            async with container.session_factory() as session:
                session.add(
                    TradingCalendar(
                        market="CN",
                        cal_date=date(2026, 12, 4),
                        is_open=False,
                        source="ADMIN_OVERRIDE",
                    )
                )
                await session.commit()

            # Upstream TDX returns uncalibrated dateless/wrongly-dated 240-point full session from Thursday
            fake_tdx.klines[(etf_uid, Timeframe.MIN1, AdjustMode.NONE)] = _build_fenshi_bars(
                etf_uid,
                date(2026, 12, 4),
                240,
                base_price=Decimal("1.456"),
                step_price=Decimal("0.001"),
                avg_offset=Decimal("0.0005"),
            )

            # (a) Request on Friday 2026-12-04 11:00 SH (holiday) -> rolls back to 2026-12-03, prev_close=1.442
            now_box[0] = datetime(2026, 12, 4, 3, 0, 0, tzinfo=UTC)
            r_hol = await client.get(f"/api/v1/securities/{etf_uid}/chart?timeframe=1m&adjust=qfq")
            assert r_hol.status_code == 200
            d_hol = r_hol.json()["data"]
            assert d_hol["session_date"] == "2026-12-03"
            assert d_hol["session_status"] == "closed"
            assert d_hol["prev_close"] == 1.442
            assert d_hol["bars"][0]["date"] == "2026-12-03 09:31"
            assert d_hol["bars"][-1]["date"] == "2026-12-03 15:00"

            # (b) Request on Monday 2026-12-07 09:20 SH (trading day pre-open) -> rolls back across weekend + Friday holiday to 2026-12-03!
            container.sync_service._minutes_memo.clear()
            now_box[0] = datetime(2026, 12, 7, 1, 20, 0, tzinfo=UTC)  # 09:20 Asia/Shanghai
            # Even if a quote somehow existed in cache with Monday's prev_close=1.458, pre_open MUST use <2026-12-03 close (1.442)!
            await container.cache.set_json(
                f"quote:{etf_uid}",
                container.sync_service._serialize_quote(
                    QuoteTick(
                        security_uid=etf_uid,
                        trade_date=date(2026, 12, 7),
                        open=Decimal("1.460"),
                        high=Decimal("1.460"),
                        low=Decimal("1.460"),
                        price=Decimal("1.460"),
                        prev_close=Decimal("1.458"),
                        volume=Decimal("1000"),
                        amount=Decimal("146000"),
                        observed_at=clock.now_utc(),
                    )
                ),
            )
            r_pre = await client.get(f"/api/v1/securities/{etf_uid}/chart?timeframe=1m&adjust=qfq")
            assert r_pre.status_code == 200
            d_pre = r_pre.json()["data"]
            assert d_pre["session_date"] == "2026-12-03"
            assert d_pre["session_status"] == "pre_open"
            assert d_pre["prev_close"] == 1.442
            assert d_pre["bars"][0]["date"] == "2026-12-03 09:31"

            # Verify AlertService pre-09:30 lock is completely intact: 1m rule MUST NOT fire at 09:20!
            add_watch = await client.post(
                "/api/v1/workspace/items",
                json={"security_uid": etf_uid, "group_ids": []},
            )
            assert add_watch.status_code == 200
            rule_resp = await client.post(
                "/api/v1/alerts/rules",
                json={
                    "name": "盘前防误报校验",
                    "scope_type": "SINGLE",
                    "security_uid": etf_uid,
                    "template_key": "CUSTOM_FORMULA",
                    "condition_expr": "C > 0;",
                    "timeframe": "1m",
                    "trigger_stage": "INTRADAY",
                    "rearm_mode": "DAILY",
                    "channel_ids": [],
                },
            )
            assert rule_resp.status_code == 200
            fired = await container.alert_service.evaluate_stage(TriggerStage.INTRADAY)
            assert fired == 0

            # 5. Suspended stock & unrefreshed 240-bar stale packet during intraday (<14:57) and post-close (>=15:00)
            container.sync_service._minutes_memo.clear()
            now_box[0] = datetime(2026, 12, 7, 2, 10, 0, tzinfo=UTC)  # Monday 10:10 SH
            await container.cache.set_json(
                f"quote:{etf_uid}",
                container.sync_service._serialize_quote(
                    QuoteTick(
                        security_uid=etf_uid,
                        trade_date=date(2026, 12, 7),
                        open=Decimal("1.458"),
                        high=Decimal("1.458"),
                        low=Decimal("1.458"),
                        price=Decimal("1.458"),
                        prev_close=Decimal("1.458"),
                        volume=Decimal("0"),  # Suspended!
                        amount=Decimal("0"),
                        observed_at=clock.now_utc(),
                    )
                ),
            )
            r_susp = await client.get(f"/api/v1/securities/{etf_uid}/chart?timeframe=1m&adjust=none")
            assert r_susp.status_code == 200
            d_susp = r_susp.json()["data"]
            assert d_susp["session_date"] == "2026-12-03"
            assert d_susp["session_status"] == "suspended"
            assert d_susp["prev_close"] == 1.442

            # Post-close normal session on Monday 2026-12-07 15:10 SH
            container.sync_service._minutes_memo.clear()
            now_box[0] = datetime(2026, 12, 7, 7, 10, 0, tzinfo=UTC)  # 15:10 SH
            await container.cache.set_json(
                f"quote:{etf_uid}",
                container.sync_service._serialize_quote(
                    QuoteTick(
                        security_uid=etf_uid,
                        trade_date=date(2026, 12, 7),
                        open=Decimal("1.460"),
                        high=Decimal("1.472"),
                        low=Decimal("1.456"),
                        price=Decimal("1.469"),
                        prev_close=Decimal("1.458"),
                        volume=Decimal("180000"),
                        amount=Decimal("263000000"),
                        observed_at=clock.now_utc(),
                    )
                ),
            )
            r_close = await client.get(f"/api/v1/securities/{etf_uid}/chart?timeframe=1m&adjust=none")
            assert r_close.status_code == 200
            d_close = r_close.json()["data"]
            assert d_close["session_date"] == "2026-12-07"
            assert d_close["session_status"] == "closed"
            assert d_close["prev_close"] == 1.458

            # 6. Post-15:20 EOD archive clears quote cache on an ex-dividend day:
            #    QFQ close on 2026-12-03 is rebased to 1.438 (cash dividend 0.020 on 2026-12-07),
            #    so prev_close resolves to 1.438 instead of unadjusted 1.458!
            none_ex_days = [*base_days[:-1], (date(2026, 12, 3), Decimal("1.458")), (date(2026, 12, 7), Decimal("1.449"))]
            qfq_ex_days = [
                *((dt_v, val - Decimal("0.020")) for dt_v, val in base_days[:-1]),
                (date(2026, 12, 3), Decimal("1.438")),
                (date(2026, 12, 7), Decimal("1.449")),
            ]
            for tf in (Timeframe.DAY, Timeframe.WEEK, Timeframe.MONTH):
                fake_tdx.klines[(etf_uid, tf, AdjustMode.NONE)] = _build_1d_history(etf_uid, AdjustMode.NONE, none_ex_days)
                fake_tdx.klines[(etf_uid, tf, AdjustMode.QFQ)] = _build_1d_history(etf_uid, AdjustMode.QFQ, qfq_ex_days)
            fake_tdx.factor_hash = "hash_ex_div_1207"
            now_box[0] = datetime(2026, 12, 7, 7, 25, 0, tzinfo=UTC)  # 15:25 SH
            await container.sync_service.sync_eod_batch([etf_uid])
            await container.cache.delete_prefix(f"quote:{etf_uid}")
            container.sync_service._minutes_memo.clear()

            r_eod_ex = await client.get(f"/api/v1/securities/{etf_uid}/chart?timeframe=1m&adjust=none")
            assert r_eod_ex.status_code == 200
            d_eod_ex = r_eod_ex.json()["data"]
            assert d_eod_ex["session_date"] == "2026-12-07"
            assert d_eod_ex["session_status"] == "closed"
            assert d_eod_ex["prev_close"] == 1.438
    finally:
        await container.shutdown()
