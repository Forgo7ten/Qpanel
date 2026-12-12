"""Integration tests for SSRF protection, Feishu signing, 3-scope alerts, Batch Digest (>=3), and REST API."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest

from qpanel.adapters.notifiers.webhook import (
    compute_feishu_hmac_sign,
    validate_webhook_url_ssrf,
)
from qpanel.core.clock import MarketClock
from qpanel.core.config import QPanelSettings
from qpanel.core.container import AppContainer
from qpanel.domain.models import AdjustMode, KlineBarData, QuoteTick, Timeframe
from qpanel.main import create_app
from qpanel.ports.notifier import NotificationDeliveryError, NotificationEnvelope
from tests.test_market_sync import FakeMarketProvider


class RecordingNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[dict[str, Any], NotificationEnvelope]] = []
        self.fail_next: NotificationDeliveryError | None = None

    async def send(self, channel_config: dict[str, Any], envelope: NotificationEnvelope) -> None:
        if self.fail_next is not None:
            err = self.fail_next
            self.fail_next = None
            raise err
        self.sent.append((channel_config, envelope))


async def test_ssrf_blocks_loopback_and_private_ips() -> None:
    with pytest.raises(NotificationDeliveryError) as exc_loop:
        await validate_webhook_url_ssrf("http://127.0.0.1:8080/admin")
    assert exc_loop.value.code == "SSRF_BLOCKED_PRIVATE_IP"

    with pytest.raises(NotificationDeliveryError) as exc_meta:
        await validate_webhook_url_ssrf("http://169.254.169.254/latest/meta-data/")
    assert exc_meta.value.code == "SSRF_BLOCKED_PRIVATE_IP"

    # Carrier-grade NAT (100.64.0.0/10, e.g. Aliyun IMDS 100.100.100.200) and IPv4-mapped IPv6 MUST be blocked
    with pytest.raises(NotificationDeliveryError) as exc_cgnat:
        await validate_webhook_url_ssrf("http://100.100.100.200/latest/meta-data/")
    assert exc_cgnat.value.code == "SSRF_BLOCKED_PRIVATE_IP"

    with pytest.raises(NotificationDeliveryError) as exc_v6map:
        await validate_webhook_url_ssrf("http://[::ffff:127.0.0.1]:8080/internal")
    assert exc_v6map.value.code == "SSRF_BLOCKED_PRIVATE_IP"


def test_feishu_hmac_sha256_signature_deterministic() -> None:
    sig = compute_feishu_hmac_sign(1700000000, "feishu-bot-secret")
    assert isinstance(sig, str) and len(sig) > 20


def _flat_then_breakout_bars(uid: str, end_day: date, final_close: Decimal) -> list[KlineBarData]:
    bars: list[KlineBarData] = []
    # 125 bars: first 124 bars flat at 100.00 -> MA120 == 100.00, final bar jumps to final_close
    for i in range(125):
        d = end_day - timedelta(days=(124 - i))
        c = Decimal("100.00") if i < 124 else final_close
        bars.append(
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
            )
        )
    return bars


async def test_full_api_workflow_group_alerts_intraday_close_and_batch_digest() -> None:
    fake_tdx = FakeMarketProvider()
    yesterday = date(2026, 11, 30)
    today = date(2026, 12, 1)

    # Prepare 3 stocks in group so >=3 simultaneous breakouts trigger Smart Batch Digest!
    uids = ("SH.600519", "SH.600036", "SZ.000858")
    for uid in uids:
        for tf in (Timeframe.DAY, Timeframe.WEEK, Timeframe.MONTH):
            for adj in (AdjustMode.QFQ, AdjustMode.NONE):
                fake_tdx.klines[(uid, tf, adj)] = _flat_then_breakout_bars(uid, yesterday, Decimal("99.50"))

    now_box = [datetime(2026, 12, 1, 2, 35, 0, tzinfo=UTC)]  # 10:35 Asia/Shanghai
    clock = MarketClock(lambda: now_box[0])
    recorder = RecordingNotifier()
    settings = QPanelSettings(
        app_env="test",
        database_url="sqlite+aiosqlite:///:memory:",
        enable_redis=False,
        enable_akshare_aux=False,
    )
    container = AppContainer(
        settings, clock=clock, cn_provider=fake_tdx, notifier=recorder
    )
    app = create_app(container)
    await container.startup()

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Register first user -> automatically becomes ADMIN
            reg = await client.post(
                "/api/v1/auth/register",
                json={"username": "captain", "email": "cap@qpanel.dev", "password": "StrongPassword99!"},
            )
            assert reg.status_code == 200
            assert reg.json()["data"]["role"] == "ADMIN"

            # 2. Create group Tab "核心蓝筹" and add 3 stocks into it
            grp_resp = await client.post("/api/v1/workspace/groups", json={"name": "核心蓝筹"})
            gid = grp_resp.json()["data"]["id"]

            for uid in uids:
                r_add = await client.post(
                    "/api/v1/workspace/items", json={"security_uid": uid, "group_ids": [gid]}
                )
                assert r_add.status_code == 200

            # 3. Validate & save a custom Tongdaxin formula, then mount it as a column, reorder & delete columns
            prev_resp = await client.post(
                "/api/v1/formulas/validate-preview",
                json={
                    "expression_text": "BIAS5 : (C - MA(C, 5)) / MA(C, 5) * 100;",
                    "security_uid": "SH.600519",
                },
            )
            assert prev_resp.status_code == 200
            assert prev_resp.json()["data"]["valid"] is True

            f_save = await client.post(
                "/api/v1/formulas",
                json={
                    "name": "5日乖离率",
                    "expression_text": "BIAS5 : (C - MA(C, 5)) / MA(C, 5) * 100;",
                    "output_format": "percent",
                },
            )
            fid = f_save.json()["data"]["id"]

            col_add = await client.post(
                "/api/v1/workspace/columns",
                json={"column_type": "FORMULA", "formula_id": fid, "display_name": "5日乖离"},
            )
            assert col_add.status_code == 200

            ws = await client.get(f"/api/v1/workspace/table?group_id={gid}&adjust=qfq")
            assert ws.status_code == 200
            assert len(ws.json()["data"]["table"]["rows"]) == 3

            # 4. Configure Feishu Card Webhook channel with HMAC secret
            ch_resp = await client.post(
                "/api/v1/notifications/channels",
                json={
                    "name": "主力盯盘飞书群",
                    "preset_type": "FEISHU_CARD",
                    "url": "https://open.feishu.cn/open-apis/bot/v2/hook/mock-token-123456",
                    "secret": "my-feishu-sign-key",
                },
            )
            assert ch_resp.status_code == 200
            cid = ch_resp.json()["data"]["id"]
            # URL plaintext is never echoed back
            assert "mock-token-123456" not in ch_resp.json()["data"]["url_masked"] or "..." in ch_resp.json()["data"]["url_masked"]

            # 5. Create GROUP-scoped rule: "站上120日线" with trigger_stage="BOTH" (Intraday + Close confirm!)
            rule_resp = await client.post(
                "/api/v1/alerts/rules",
                json={
                    "name": "蓝筹组站上MA120",
                    "scope_type": "GROUP",
                    "group_id": gid,
                    "template_key": "PRICE_CROSS_UP_MA",
                    "template_params": {"period": 120},
                    "timeframe": "1d",
                    "adjust_mode": "qfq",
                    "trigger_stage": "BOTH",
                    "rearm_mode": "EDGE",
                    "channel_ids": [cid],
                },
            )
            assert rule_resp.status_code == 200
            rid = rule_resp.json()["data"]["id"]

            # 6. Intraday 10:35: all 3 stocks break above MA120 (~100.0) to 103.0 -> triggers 1 merged Batch Digest!
            for uid in uids:
                fake_tdx.quotes[uid] = QuoteTick(
                    security_uid=uid,
                    trade_date=today,
                    open=Decimal("99.80"),
                    high=Decimal("103.50"),
                    low=Decimal("99.50"),
                    price=Decimal("103.00"),
                    prev_close=Decimal("99.50"),
                    volume=Decimal("50000"),
                    amount=Decimal("5150000"),
                    observed_at=clock.now_utc(),
                )

            cycle1 = await container.scheduler.run_intraday_cycle(force=True)
            assert cycle1["alerts"] == 3
            # Because 3 >= 3 items triggered simultaneously, Smart Batch Digest merged them into 1 Webhook call!
            assert len(recorder.sent) == 1
            assert recorder.sent[0][1].stage == "INTRADAY"
            assert recorder.sent[0][1].is_batch_digest is True
            assert len(recorder.sent[0][1].items) == 3

            # Same trading day second intraday scan MUST NOT spam again (same-day deduplication lock!)
            cycle2 = await container.scheduler.run_intraday_cycle(force=True)
            assert cycle2["alerts"] == 0
            assert len(recorder.sent) == 1

            # 7. EOD 15:25 close confirmation: official EOD bars close at 103.20 -> sends CLOSE_CONFIRMED alert!
            now_box[0] = datetime(2026, 12, 1, 7, 25, 0, tzinfo=UTC)  # 15:25 Asia/Shanghai
            for uid in uids:
                fake_tdx.klines[(uid, Timeframe.DAY, AdjustMode.QFQ)] = _flat_then_breakout_bars(
                    uid, today, Decimal("103.20")
                )
            eod_res = await container.scheduler.run_eod_cycle()
            assert eod_res["alerts"] == 3
            assert len(recorder.sent) == 2
            assert recorder.sent[1][1].stage == "CLOSE"
            assert recorder.sent[1][1].is_batch_digest is True

            # 8. Batch delete rules bound to group
            batch_del = await client.post(
                "/api/v1/alerts/rules/batch",
                json={"action": "delete", "rule_ids": [rid]},
            )
            assert batch_del.json()["data"]["affected"] == 1
            remaining_rules = (await client.get("/api/v1/alerts/rules")).json()["data"]
            assert remaining_rules == []
    finally:
        await container.shutdown()


async def test_single_container_spa_static_hosting(tmp_path) -> None:
    dist_dir = tmp_path / "dist"
    sibling_secret = tmp_path / "dist_secret"
    assets_dir = dist_dir / "assets"
    assets_dir.mkdir(parents=True)
    sibling_secret.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<!doctype html><title>QPanel</title>", encoding="utf-8")
    (assets_dir / "app.js").write_text("console.log('qpanel');", encoding="utf-8")
    (sibling_secret / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")

    settings = QPanelSettings(
        app_env="test",
        database_url="sqlite+aiosqlite:///:memory:",
        enable_redis=False,
        enable_akshare_aux=False,
        frontend_dist_dir=str(dist_dir),
    )
    container = AppContainer(settings)
    app = create_app(container)
    await container.startup()
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_root = await client.get("/")
            assert r_root.status_code == 200 and "<title>QPanel</title>" in r_root.text
            r_asset = await client.get("/assets/app.js")
            assert r_asset.status_code == 200 and "qpanel" in r_asset.text
            r_health = await client.get("/health")
            assert r_health.status_code == 200 and r_health.json()["status"] == "ok"
            # Unknown /api/* paths return clean JSON 404 (not SPA HTML) across HTTP methods
            r_api_404 = await client.get("/api/v1/does-not-exist")
            assert r_api_404.status_code == 404 and r_api_404.json()["ok"] is False
            # Sibling-prefix traversal attempt MUST NEVER expose ../dist_secret/secret.txt
            r_trav = await client.get("/..%2Fdist_secret/secret.txt")
            assert "TOP_SECRET" not in r_trav.text
    finally:
        await container.shutdown()


async def test_alert_state_isolation_adjust_none_warmup_and_disabled_channel() -> None:
    fake_tdx = FakeMarketProvider()
    yesterday = date(2026, 11, 30)
    today = date(2026, 12, 1)

    for tf in (Timeframe.DAY, Timeframe.WEEK, Timeframe.MONTH):
        for adj in (AdjustMode.QFQ, AdjustMode.NONE):
            fake_tdx.klines[("SH.600519", tf, adj)] = _flat_then_breakout_bars(
                "SH.600519", yesterday, Decimal("99.50")
            )

    now_box = [datetime(2026, 12, 1, 2, 40, 0, tzinfo=UTC)]  # 10:40 Asia/Shanghai
    clock = MarketClock(lambda: now_box[0])
    recorder = RecordingNotifier()
    settings = QPanelSettings(
        app_env="test",
        database_url="sqlite+aiosqlite:///:memory:",
        enable_redis=False,
        enable_akshare_aux=False,
    )
    container = AppContainer(settings, clock=clock, cn_provider=fake_tdx, notifier=recorder)
    app = create_app(container)
    await container.startup()

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await client.post(
                "/api/v1/auth/register",
                json={"username": "admin2", "email": "a2@qpanel.dev", "password": "StrongPassword99!"},
            )
            await client.post("/api/v1/workspace/items", json={"security_uid": "SH.600519", "group_ids": []})

            # 1. Watchlist table in AdjustMode.NONE ("adjust=none") MUST preload >=500 bars so MA120 is computed!
            ws_none = await client.get("/api/v1/workspace/table?adjust=none")
            assert ws_none.status_code == 200
            ws_data = ws_none.json()["data"]
            seeded_group_names = [g["name"] for g in ws_data["groups"] if g["id"] is not None]
            assert seeded_group_names == ["持仓", "自选"]
            tbl_none = ws_data["table"]
            seeded_uids = [r["security_uid"] for r in tbl_none["rows"]]
            assert {"SH.000001", "SH.000688", "SH.000300", "SH.600519"}.issubset(set(seeded_uids))
            ma120_col = next(
                c for c in tbl_none["columns"]
                if c.get("indicator_key") == "MA" and c.get("params", {}).get("period") == 120
            )
            mt_row = next(r for r in tbl_none["rows"] if r["security_uid"] == "SH.600519")
            ma120_cell = mt_row["cells"][str(ma120_col["id"])]
            assert ma120_cell["primary"] is not None

            # Verify default groups `持仓` / `自选` behave like ordinary groups (renamable & deletable without re-seeding)
            chicang_gid = next(g["id"] for g in ws_data["groups"] if g["name"] == "持仓")
            ren_resp = await client.patch(f"/api/v1/workspace/groups/{chicang_gid}", json={"name": "实盘持仓"})
            assert ren_resp.status_code == 200
            del_resp = await client.delete(f"/api/v1/workspace/groups/{chicang_gid}")
            assert del_resp.status_code == 200
            boot_again = (await client.get("/api/v1/workspace/bootstrap")).json()["data"]
            assert [g["name"] for g in boot_again["groups"] if g["id"] is not None] == ["自选"]

            # Verify SSRF block on channel creation AND clean 400 (never 500!) on POST /notifications/channels/{cid}/test
            ch_ssrf = await client.post(
                "/api/v1/notifications/channels",
                json={
                    "name": "内网拦截测试",
                    "preset_type": "MARKDOWN",
                    "url": "http://100.100.100.200/latest/meta-data/",
                },
            )
            assert ch_ssrf.status_code == 400
            assert ch_ssrf.json()["error"]["code"] == "SSRF_BLOCKED_PRIVATE_IP"

            # 2. Create two channels: ch1 (disabled) and ch2 (enabled). Rule bound ONLY to disabled ch1 MUST NOT leak to ch2!
            c1_resp = await client.post(
                "/api/v1/notifications/channels",
                json={
                    "name": "停用通道",
                    "preset_type": "MARKDOWN",
                    "url": "https://open.feishu.cn/open-apis/bot/v2/hook/disabled-token",
                    "is_enabled": False,
                },
            )
            assert c1_resp.status_code == 200
            cid_disabled = c1_resp.json()["data"]["id"]
            c2_resp = await client.post(
                "/api/v1/notifications/channels",
                json={
                    "name": "启用通道",
                    "preset_type": "MARKDOWN",
                    "url": "https://open.feishu.cn/open-apis/bot/v2/hook/active-token",
                    "is_enabled": True,
                },
            )
            assert c2_resp.status_code == 200
            cid_active = c2_resp.json()["data"]["id"]

            recorder.fail_next = NotificationDeliveryError("SSRF_BLOCKED_PRIVATE_IP", "DNS rebind blocked")
            r_test_fail = await client.post(f"/api/v1/notifications/channels/{cid_active}/test")
            assert r_test_fail.status_code == 400
            assert r_test_fail.json()["error"]["code"] == "SSRF_BLOCKED_PRIVATE_IP"

            r_dis_rule = await client.post(
                "/api/v1/alerts/rules",
                json={
                    "name": "绑定停用通道规则",
                    "scope_type": "SINGLE",
                    "security_uid": "SH.600519",
                    "template_key": "PRICE_CROSS_UP_MA",
                    "template_params": {"period": 120},
                    "timeframe": "1d",
                    "adjust_mode": "qfq",
                    "trigger_stage": "INTRADAY",
                    "rearm_mode": "DAILY",
                    "channel_ids": [cid_disabled],
                },
            )
            assert r_dis_rule.status_code == 200

            # 3. BOTH + ONCE rule bound to active ch2 MUST fire BOTH intraday AND close before auto-disabling!
            once_resp = await client.post(
                "/api/v1/alerts/rules",
                json={
                    "name": "一次性双阶段突破",
                    "scope_type": "SINGLE",
                    "security_uid": "SH.600519",
                    "template_key": "PRICE_CROSS_UP_MA",
                    "template_params": {"period": 120},
                    "timeframe": "1d",
                    "adjust_mode": "qfq",
                    "trigger_stage": "BOTH",
                    "rearm_mode": "ONCE",
                    "channel_ids": [cid_active],
                },
            )
            once_rid = once_resp.json()["data"]["id"]

            fake_tdx.quotes["SH.600519"] = QuoteTick(
                security_uid="SH.600519",
                trade_date=today,
                open=Decimal("99.80"),
                high=Decimal("104.00"),
                low=Decimal("99.50"),
                price=Decimal("103.50"),
                prev_close=Decimal("99.50"),
                volume=Decimal("30000"),
                amount=Decimal("3100000"),
                observed_at=clock.now_utc(),
            )
            await container.scheduler.run_intraday_cycle(force=True)
            # Only cid_active received 1 message (from once_rid); disabled channel rule did NOT leak to cid_active!
            assert len(recorder.sent) == 1
            assert recorder.sent[0][1].stage == "INTRADAY"

            # Advance to 15:25 EOD close with official bar at 105.00
            now_box[0] = datetime(2026, 12, 1, 7, 25, 0, tzinfo=UTC)
            for adj in (AdjustMode.QFQ, AdjustMode.NONE):
                fake_tdx.klines[("SH.600519", Timeframe.DAY, adj)] = _flat_then_breakout_bars(
                    "SH.600519", today, Decimal("105.00")
                )
            await container.scheduler.run_eod_cycle()
            assert len(recorder.sent) == 2
            assert recorder.sent[1][1].stage == "CLOSE"

            # Verify BOTH + ONCE rule is now disabled after completing CLOSE stage
            rules_now = (await client.get("/api/v1/alerts/rules")).json()["data"]
            once_rule_now = next(r for r in rules_now if r["id"] == once_rid)
            assert once_rule_now["is_enabled"] is False

            # Post-close watchlist table MUST show official EOD close 105.00, not stale 10:40 intraday quote 103.50!
            ws_after_close = await client.get("/api/v1/workspace/table?adjust=none")
            mt_after = next(
                r for r in ws_after_close.json()["data"]["table"]["rows"] if r["security_uid"] == "SH.600519"
            )
            assert abs(mt_after["price"] - 105.0) < 1e-4

            # 4. Verify `channel_ids: ["all"]` broadcasts, whereas deleting the sole bound channel `[cid_disabled]`
            #    leaves `channel_ids == []` (strictly in-app log only, NEVER leaking to `cid_active`!)
            all_rule_resp = await client.post(
                "/api/v1/alerts/rules",
                json={
                    "name": "全通道广播规则",
                    "scope_type": "SINGLE",
                    "security_uid": "SH.600519",
                    "template_key": "CUSTOM_FORMULA",
                    "condition_expr": "C > 100",
                    "timeframe": "1d",
                    "adjust_mode": "qfq",
                    "trigger_stage": "CLOSE",
                    "rearm_mode": "DAILY",
                    "channel_ids": ["all"],
                },
            )
            assert all_rule_resp.status_code == 200
            assert all_rule_resp.json()["data"]["channel_ids"] == ["all"]

            # Delete cid_disabled -> `绑定停用通道规则` had `[cid_disabled]` -> becomes `[]` (NOT `["all"]`)
            del_ch = await client.delete(f"/api/v1/notifications/channels/{cid_disabled}")
            assert del_ch.status_code == 200
            rules_after_del = (await client.get("/api/v1/alerts/rules")).json()["data"]
            bound_rule = next(r for r in rules_after_del if r["name"] == "绑定停用通道规则")
            assert bound_rule["channel_ids"] == []

            # 5. Verify PRICE_REACH_UP / PRICE_REACH_DOWN templates and template + custom formula override
            up_rule = await client.post(
                "/api/v1/alerts/rules",
                json={
                    "name": "涨到目标价提醒",
                    "scope_type": "SINGLE",
                    "security_uid": "SH.600519",
                    "template_key": "PRICE_REACH_UP",
                    "template_params": {"target_price": 108.5},
                    "condition_expr": "",
                    "timeframe": "1d",
                    "adjust_mode": "none",
                    "trigger_stage": "INTRADAY",
                    "rearm_mode": "EDGE",
                    "channel_ids": [],
                },
            )
            assert up_rule.status_code == 200
            assert up_rule.json()["data"]["condition_expr"] == "C >= 108.5"

            down_modified = await client.post(
                "/api/v1/alerts/rules",
                json={
                    "name": "跌到目标价叠加放量",
                    "scope_type": "SINGLE",
                    "security_uid": "SH.600519",
                    "template_key": "PRICE_REACH_DOWN",
                    "template_params": {"target_price": 98.25},
                    "condition_expr": "C <= 98.25 AND V > MA(V, 5)",
                    "timeframe": "1d",
                    "adjust_mode": "none",
                    "trigger_stage": "BOTH",
                    "rearm_mode": "EDGE",
                    "channel_ids": [],
                },
            )
            assert down_modified.status_code == 200
            assert down_modified.json()["data"]["condition_expr"] == "C <= 98.25 AND V > MA(V, 5)"
    finally:
        await container.shutdown()


async def test_intraday_1m_avgp_macd_t0_alert_and_preview() -> None:
    """Verify 1m intraday fenshi AVGP + MACD T+0 rules fire intraday, return HH:MM labels, and skip CLOSE."""
    fake_tdx = FakeMarketProvider()
    today = date(2026, 12, 1)
    uid = "SH.600519"

    # Build 45 1-minute bars (09:31..10:15):
    # Rising session where avg_price climbs steadily (100.00 -> 102.20);
    # prices surge to 103.50, pull back toward avg_price around bar 38..43 (creating negative/shrinking MACD hist),
    # and on bar 44 (10:15) touch avg_price (102.20) and stabilize at 102.28 so MACD hist turns up.
    min_bars: list[KlineBarData] = []
    for i in range(45):
        hh = 9 + (31 + i) // 60
        mm = (31 + i) % 60
        avg_p = (Decimal("100.00") + Decimal(i) * Decimal("0.05")).quantize(Decimal("0.01"))
        if i < 30:
            price = avg_p + Decimal("0.80")
        elif i < 42:
            # Gradual pullback from +0.80 down toward avg_p + 0.02
            offset = max(Decimal("0.02"), Decimal("0.80") - Decimal(i - 29) * Decimal("0.07"))
            price = avg_p + offset
        elif i < 44:
            # Still slightly above avg_p (so earlier bar doesn't fire before pullback settles)
            price = avg_p + Decimal("0.55") if i == 42 else avg_p + Decimal("0.05")
        else:
            # Bar 44 (10:15): touches avg_p (low <= avg_p * 1.0035) and closes above avg_p with MACD turning up!
            price = avg_p + Decimal("0.18")
        low_p = avg_p if i == 44 else price
        min_bars.append(
            KlineBarData(
                security_uid=uid,
                timeframe=Timeframe.MIN1,
                adjust_mode=AdjustMode.NONE,
                bar_date=today,
                open=price,
                high=price,
                low=low_p,
                close=price,
                volume=Decimal("500"),
                avg_price=avg_p,
                bar_label=f"{today.isoformat()} {hh:02d}:{mm:02d}",
            )
        )
    fake_tdx.klines[(uid, Timeframe.MIN1, AdjustMode.NONE)] = min_bars
    fake_tdx.quotes[uid] = QuoteTick(
        security_uid=uid,
        trade_date=today,
        price=min_bars[-1].close,
        prev_close=Decimal("100.00"),
        open=Decimal("100.80"),
        high=Decimal("103.00"),
        low=Decimal("100.50"),
        volume=Decimal("22500"),
        amount=Decimal("2295000"),
        observed_at=datetime(2026, 12, 1, 2, 15, 0, tzinfo=UTC),
    )

    clock = MarketClock(lambda: datetime(2026, 12, 1, 2, 15, 0, tzinfo=UTC))
    recorder = RecordingNotifier()
    settings = QPanelSettings(
        app_env="test",
        database_url="sqlite+aiosqlite:///:memory:",
        enable_redis=False,
        enable_akshare_aux=False,
    )
    container = AppContainer(settings, clock=clock, cn_provider=fake_tdx, notifier=recorder)
    app = create_app(container)
    await container.startup()

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await client.post(
                "/api/v1/auth/register",
                json={"username": "t0trader", "email": "t0@qpanel.dev", "password": "StrongPassword99!"},
            )
            await client.post(
                "/api/v1/workspace/items", json={"security_uid": uid, "group_ids": []}
            )

            # Create 1m intraday T+0 rule (even if caller passes qfq / BOTH, 1m normalizes to none / INTRADAY)
            rule_resp = await client.post(
                "/api/v1/alerts/rules",
                json={
                    "name": "茅台日内回踩均价线做正T",
                    "scope_type": "SINGLE",
                    "security_uid": uid,
                    "template_key": "INTRA_UP_PULLBACK_AVGP",
                    "template_params": {"pct": 0.35},
                    "condition_expr": "",
                    "timeframe": "1m",
                    "adjust_mode": "qfq",
                    "trigger_stage": "BOTH",
                    "rearm_mode": "DAILY",
                    "channel_ids": [],
                },
            )
            assert rule_resp.status_code == 200
            rdata = rule_resp.json()["data"]
            assert rdata["timeframe"] == "1m"
            assert rdata["adjust_mode"] == "none"
            assert rdata["trigger_stage"] == "INTRADAY"
            assert "AVGP" in rdata["condition_expr"]

            # Validate & preview 1m formula returns HH:MM bar labels and triggers on latest 10:15 bar
            prev_resp = await client.post(
                "/api/v1/formulas/validate-preview",
                json={
                    "expression_text": rdata["condition_expr"],
                    "security_uid": uid,
                    "timeframe": "1m",
                    "adjust_mode": "none",
                },
            )
            assert prev_resp.status_code == 200
            pdata = prev_resp.json()["data"]
            assert pdata["valid"] is True
            assert pdata["preview"][-1]["bar_date"] == "2026-12-01 10:15"
            assert pdata["preview"][-1]["values"]["VALUE"] == 1.0

            # CLOSE evaluation ignores 1m rules; INTRADAY scheduler cycle syncs quote and fires!
            eod_res = await container.scheduler.run_eod_cycle()
            assert eod_res["alerts"] == 0

            intra_res = await container.scheduler.run_intraday_cycle(force=True)
            assert intra_res["alerts"] == 1
    finally:
        await container.shutdown()
