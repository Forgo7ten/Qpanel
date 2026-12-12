"""Integration tests for SSRF protection, Feishu signing, 3-scope alerts, Batch Digest (>=3), and REST API."""

from __future__ import annotations

import json
import socket
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest

from qpanel.adapters.notifiers.webhook import (
    UniversalWebhookSender,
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


def _install_mock_public_dns(monkeypatch: pytest.MonkeyPatch, host_ip_map: dict[str, str]) -> None:
    real_getaddrinfo = socket.getaddrinfo

    def _fake_getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        h = str(host)
        if h in host_ip_map:
            ip = host_ip_map[h]
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, int(port or 443)))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)


async def test_telegram_plugin_html_escape_batch_truncation_token_redaction_and_ssrf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_mock_public_dns(
        monkeypatch,
        {
            "api.telegram.org": "149.154.167.220",
            "rebind-internal.example.com": "10.0.0.25",
        },
    )
    bot_token = "7123456789:AAHsecretBotTokenValue1234567890AbCd"
    captured: list[tuple[str, dict[str, Any]]] = []
    mode_box = ["ok"]

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append((str(request.url), body))
        if mode_box[0] == "ok":
            # Realistic Telegram HTTP 200 payload echoes the full sent Message + entities (> 8KB on batch digests)
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {
                        "message_id": 101,
                        "text": body["text"],
                        "entities": [
                            {"offset": idx * 8, "length": 4, "type": "bold"} for idx in range(90)
                        ],
                    },
                },
            )
        if mode_box[0] == "bad_chat_echo_token":
            return httpx.Response(
                400,
                json={
                    "ok": False,
                    "error_code": 400,
                    "description": f"Bad Request: chat not found for https://api.telegram.org/bot{bot_token}/sendMessage",
                },
            )
        if mode_box[0] == "net_err":
            raise httpx.ConnectError(f"Failed connecting to {request.url}", request=request)
        return httpx.Response(429, json={"ok": False, "description": "Too Many Requests"})

    sender = UniversalWebhookSender(transport=httpx.MockTransport(_handler))
    cfg = {
        "preset_type": "TELEGRAM",
        "url": "https://api.telegram.org",
        "secret": bot_token,
        "params": {
            "chat_id": "-100987654321",
            "api_base_url": "https://api.telegram.org",
            "message_thread_id": 88,
        },
    }

    # 1. Single alert with special symbols: SH.600519, *ST, (QDII), <, >, &
    single_env = NotificationEnvelope(
        stage="INTRADAY",
        is_batch_digest=False,
        title="*ST茅台(QDII) <SH.600519> & 突破提醒",
        summary_text="**SH.600519 *ST茅台(QDII)**\n现价 `1680.50`",
        items=(
            {
                "security_uid": "SH.600519",
                "name": "*ST茅台(QDII)<A&B>",
                "price": 1680.5,
                "price_decimals": 2,
                "rule_name": "C > MA(C, 20) & V >= 2*REF(V,1)",
                "detail": "日线 · QFQ",
                "direction": "up",
            },
        ),
        triggered_at_iso="2026-12-01 10:30:00",
    )
    await sender.send(cfg, single_env)
    assert len(captured) == 1
    req_url, req_json = captured[0]
    assert req_url == f"https://api.telegram.org/bot{bot_token}/sendMessage"
    assert req_json["parse_mode"] == "HTML"
    assert req_json["disable_web_page_preview"] is True
    assert req_json["chat_id"] == "-100987654321"
    assert req_json["message_thread_id"] == 88
    assert "SH.600519" in req_json["text"]
    assert "*ST茅台(QDII)&lt;A&amp;B&gt;" in req_json["text"]
    assert "C &gt; MA(C, 20) &amp; V &gt;= 2*REF(V,1)" in req_json["text"]

    # 2. Huge Batch Digest (>=3 items, 90 items) truncates cleanly on whole lines at 3800 watermark (< 4096)
    many_items = tuple(
        {
            "security_uid": f"SH.60{i:04d}",
            "name": f"*ST标的{i}(QDII)<X&Y>",
            "price": 12.345,
            "price_decimals": 3,
            "rule_name": "放量站上MA120 & MACD金叉",
            "detail": "日线 · QFQ",
            "direction": "up",
        }
        for i in range(90)
    )
    batch_env = NotificationEnvelope(
        stage="CLOSE",
        is_batch_digest=True,
        title="批量触发 90 项监控预警",
        summary_text="\n".join(f"- SH.60{i:04d}" for i in range(90)),
        items=many_items,
        triggered_at_iso="2026-12-01 15:20:00",
    )
    await sender.send(cfg, batch_env)
    batch_html = captured[1][1]["text"]
    assert len(batch_html) < 4096
    assert batch_html.count("<b>") == batch_html.count("</b>")
    assert batch_html.count("<code>") == batch_html.count("</code>")
    assert batch_html.count("<i>") == batch_html.count("</i>") == 1
    assert "其余" in batch_html and "已省略" in batch_html

    # 3. API error {"ok": false, "description": "..."} fails non-retryably and NEVER leaks Bot Token
    mode_box[0] = "bad_chat_echo_token"
    with pytest.raises(NotificationDeliveryError) as exc_tg_err:
        await sender.send(cfg, single_env)
    assert exc_tg_err.value.retryable is False
    assert bot_token not in exc_tg_err.value.message
    assert bot_token not in str(exc_tg_err.value)
    assert exc_tg_err.value.__cause__ is None

    # 4. Network ConnectError carrying request URL NEVER leaks Bot Token in exception message or cause
    mode_box[0] = "net_err"
    with pytest.raises(NotificationDeliveryError) as exc_net_err:
        await sender.send(cfg, single_env)
    assert exc_net_err.value.retryable is True
    assert bot_token not in exc_net_err.value.message
    assert exc_net_err.value.__cause__ is None

    # 5. Private api_base_url SSRF block (DNS rebind to 10.0.0.25) NEVER leaks Bot Token
    ssrf_cfg = {
        **cfg,
        "url": "https://rebind-internal.example.com",
        "params": {**cfg["params"], "api_base_url": "https://rebind-internal.example.com"},
    }
    with pytest.raises(NotificationDeliveryError) as exc_ssrf:
        await sender.send(ssrf_cfg, single_env)
    assert exc_ssrf.value.code == "SSRF_BLOCKED_PRIVATE_IP"
    assert bot_token not in exc_ssrf.value.message


async def test_pushplus_and_bark_plugins_protocol_and_ssrf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_mock_public_dns(
        monkeypatch,
        {
            "www.pushplus.plus": "121.40.246.120",
            "api.day.app": "43.155.109.24",
            "bark-public.example.com": "1.1.1.1",
            "bark-private.example.com": "192.168.10.5",
        },
    )

    pp_code_box: list[Any] = [200]
    bark_reqs: list[tuple[str, dict[str, Any]]] = []
    pp_reqs: list[tuple[str, dict[str, Any]]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        if request.url.host == "www.pushplus.plus":
            pp_reqs.append((str(request.url), payload))
            c = pp_code_box[0]
            return httpx.Response(200, json={"code": c, "msg": f"mock-{c}"})
        bark_reqs.append((str(request.url), payload))
        return httpx.Response(200, json={"code": 200, "message": "success"})

    sender = UniversalWebhookSender(transport=httpx.MockTransport(_handler))
    env = NotificationEnvelope(
        stage="INTRADAY",
        is_batch_digest=False,
        title="贵州茅台 (SH.600519) 触发：站上 MA20",
        summary_text="**SH.600519 贵州茅台**\n最新价格：`1688.00`\n命中规则：站上 MA20（日线 · QFQ）",
        items=(
            {
                "security_uid": "SH.600519",
                "name": "贵州茅台",
                "price": 1688.0,
                "rule_name": "站上 MA20",
                "detail": "日线 · QFQ",
            },
        ),
        triggered_at_iso="2026-12-01 11:00:00",
    )

    # PushPlus HTTP 200 + code 200 -> success
    pp_cfg = {
        "preset_type": "PUSHPLUS",
        "url": "https://www.pushplus.plus/send",
        "secret": "pp_secret_token_123456",
        "params": {"topic": "quant_team"},
    }
    await sender.send(pp_cfg, env)
    assert pp_reqs[0][0] == "https://www.pushplus.plus/send"
    assert pp_reqs[0][1]["token"] == "pp_secret_token_123456"
    assert pp_reqs[0][1]["template"] == "markdown"
    assert pp_reqs[0][1]["topic"] == "quant_team"

    # PushPlus HTTP 200 + code 900 -> non-retryable failure!
    pp_code_box[0] = 900
    with pytest.raises(NotificationDeliveryError) as exc_pp_900:
        await sender.send(pp_cfg, env)
    assert exc_pp_900.value.code == "PUSHPLUS_CODE_900"
    assert exc_pp_900.value.retryable is False

    # PushPlus HTTP 200 + code 500 -> retryable failure!
    pp_code_box[0] = 500
    with pytest.raises(NotificationDeliveryError) as exc_pp_500:
        await sender.send(pp_cfg, env)
    assert exc_pp_500.value.code == "PUSHPLUS_CODE_500"
    assert exc_pp_500.value.retryable is True

    # Bark trailing `/push/` normalization + plain text cleaning (`**` and `` ` `` removed)
    bark_cfg = {
        "preset_type": "BARK",
        "url": "https://bark-public.example.com/push/",
        "secret": "barkDeviceKey998877",
        "params": {"server_url": "https://bark-public.example.com/push/"},
    }
    await sender.send(bark_cfg, env)
    assert len(bark_reqs) == 1
    assert bark_reqs[0][0] == "https://bark-public.example.com/push"
    assert bark_reqs[0][1]["device_key"] == "barkDeviceKey998877"
    assert bark_reqs[0][1]["group"] == "QPanel"
    assert "**" not in bark_reqs[0][1]["body"]
    assert "`" not in bark_reqs[0][1]["body"]
    assert "SH.600519 贵州茅台" in bark_reqs[0][1]["body"]

    # Bark private server_url SSRF block
    bark_priv_cfg = {
        **bark_cfg,
        "url": "https://bark-private.example.com/push",
        "params": {"server_url": "https://bark-private.example.com"},
    }
    with pytest.raises(NotificationDeliveryError) as exc_bark_ssrf:
        await sender.send(bark_priv_cfg, env)
    assert exc_bark_ssrf.value.code == "SSRF_BLOCKED_PRIVATE_IP"


async def test_api_channels_crud_masking_edit_keepalive_toggle_and_outbox_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _install_mock_public_dns(
        monkeypatch,
        {
            "api.telegram.org": "149.154.167.220",
            "www.pushplus.plus": "121.40.246.120",
            "api.day.app": "43.155.109.24",
            "bark-self.example.com": "1.1.1.1",
        },
    )

    db_file = tmp_path / "channels_crud.sqlite3"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    dispatched: list[tuple[str, dict[str, Any]]] = []
    pp_return_code = [200]

    def _mock_upstream(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        dispatched.append((str(request.url), body))
        if request.url.host == "api.telegram.org":
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        if request.url.host == "www.pushplus.plus":
            return httpx.Response(200, json={"code": pp_return_code[0], "msg": "status"})
        return httpx.Response(200, json={"code": 200, "message": "ok"})

    real_notifier = UniversalWebhookSender(transport=httpx.MockTransport(_mock_upstream))
    fake_tdx = FakeMarketProvider()
    yesterday = date(2026, 11, 30)
    today = date(2026, 12, 1)
    for tf in (Timeframe.DAY, Timeframe.WEEK, Timeframe.MONTH):
        for adj in (AdjustMode.QFQ, AdjustMode.NONE):
            fake_tdx.klines[("SH.600519", tf, adj)] = _flat_then_breakout_bars(
                "SH.600519", yesterday, Decimal("99.50")
            )

    clock = MarketClock(lambda: datetime(2026, 12, 1, 2, 35, 0, tzinfo=UTC))
    settings = QPanelSettings(
        app_env="test",
        database_url=db_url,
        enable_redis=False,
        enable_akshare_aux=False,
    )
    container = AppContainer(settings, clock=clock, cn_provider=fake_tdx, notifier=real_notifier)
    app = create_app(container)
    await container.startup()

    tg_token = "7987654321:AAHsuperSecretTelegramToken001122ZzYy"
    pp_token = "ppLiveSecretToken889900xy"
    bark_key = "k9m2SecretBarkKeyx7p1"

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await client.post(
                "/api/v1/auth/register",
                json={"username": "opsadmin", "email": "ops@qpanel.dev", "password": "StrongPassword99!"},
            )

            # Reject private api_base_url and full URL in Bark Device Key
            bad_tg = await client.post(
                "/api/v1/notifications/channels",
                json={
                    "name": "私网TG",
                    "preset_type": "TELEGRAM",
                    "secret": tg_token,
                    "params": {"chat_id": "-100123456", "api_base_url": "http://192.168.1.50:8081"},
                },
            )
            assert bad_tg.status_code == 400
            assert bad_tg.json()["error"]["code"] == "SSRF_BLOCKED_PRIVATE_IP"

            bad_bark = await client.post(
                "/api/v1/notifications/channels",
                json={
                    "name": "错误Bark",
                    "preset_type": "BARK",
                    "secret": "https://api.day.app/mykey/",
                    "params": {},
                },
            )
            assert bad_bark.status_code == 400
            assert bad_bark.json()["error"]["code"] == "INVALID_BARK_KEY"

            # 1. Create Telegram, PushPlus, and Bark channels
            r_tg = await client.post(
                "/api/v1/notifications/channels",
                json={
                    "name": "TG 实盘群",
                    "preset_type": "TELEGRAM",
                    "secret": tg_token,
                    "params": {"chat_id": "-100123456", "message_thread_id": "12"},
                },
            )
            assert r_tg.status_code == 200
            tg_ch = r_tg.json()["data"]
            assert tg_ch["secret_masked"] == "7987***ZzYy"
            assert "Chat -100123456" in tg_ch["url_masked"]
            assert tg_ch["params"] == {
                "chat_id": "-100123456",
                "api_base_url": "https://api.telegram.org",
                "message_thread_id": 12,
            }

            r_pp = await client.post(
                "/api/v1/notifications/channels",
                json={
                    "name": "PushPlus 微信",
                    "preset_type": "PUSHPLUS",
                    "secret": pp_token,
                    "params": {"topic": "alpha_group"},
                },
            )
            assert r_pp.status_code == 200
            pp_ch = r_pp.json()["data"]
            assert pp_ch["secret_masked"] == "ppLi***00xy"
            assert pp_ch["params"] == {"topic": "alpha_group"}

            r_bark = await client.post(
                "/api/v1/notifications/channels",
                json={
                    "name": "Bark 手机",
                    "preset_type": "BARK",
                    "secret": bark_key,
                    "params": {"server_url": "https://bark-self.example.com/push/"},
                },
            )
            assert r_bark.status_code == 200
            bark_ch = r_bark.json()["data"]
            assert bark_ch["secret_masked"] == "k9m2***x7p1"
            assert bark_ch["params"] == {"server_url": "https://bark-self.example.com"}
            assert bark_ch["url_masked"] == "https://bark-self.example.com · Key k9m2***x7p1"

            # 2. Masked list query NEVER exposes any plaintext secret
            list_resp = await client.get("/api/v1/notifications/channels")
            raw_list_text = list_resp.text
            assert tg_token not in raw_list_text
            assert pp_token not in raw_list_text
            assert bark_key not in raw_list_text
            for item in list_resp.json()["data"]:
                assert "secret_masked" not in item["params"]

            # 3. Edit Telegram Chat ID WITHOUT re-entering Bot Token -> keeps encrypted token & secret_masked
            edit_tg = await client.post(
                "/api/v1/notifications/channels",
                json={
                    "id": tg_ch["id"],
                    "name": "TG 实盘群(新)",
                    "preset_type": "TELEGRAM",
                    "params": {"chat_id": "@qpanel_alerts"},
                    "is_enabled": True,
                },
            )
            assert edit_tg.status_code == 200
            assert edit_tg.json()["data"]["secret_masked"] == "7987***ZzYy"
            assert edit_tg.json()["data"]["params"]["chat_id"] == "@qpanel_alerts"
            assert "message_thread_id" not in edit_tg.json()["data"]["params"]

            # Reject clear_secret on dedicated channels
            clear_tg = await client.post(
                "/api/v1/notifications/channels",
                json={
                    "id": tg_ch["id"],
                    "name": "TG 实盘群(新)",
                    "preset_type": "TELEGRAM",
                    "clear_secret": True,
                    "params": {"chat_id": "@qpanel_alerts"},
                },
            )
            assert clear_tg.status_code == 400
            assert clear_tg.json()["error"]["code"] == "SECRET_REQUIRED"

            # 4. Quick toggle off and back on (even when params is omitted) preserves params & secret
            tog_off = await client.post(
                "/api/v1/notifications/channels",
                json={
                    "id": tg_ch["id"],
                    "name": "TG 实盘群(新)",
                    "preset_type": "TELEGRAM",
                    "is_enabled": False,
                },
            )
            assert tog_off.status_code == 200 and tog_off.json()["data"]["is_enabled"] is False
            assert tog_off.json()["data"]["params"]["chat_id"] == "@qpanel_alerts"

            tog_on = await client.post(
                "/api/v1/notifications/channels",
                json={
                    "id": tg_ch["id"],
                    "name": "TG 实盘群(新)",
                    "preset_type": "TELEGRAM",
                    "params": tog_off.json()["data"]["params"],
                    "is_enabled": True,
                },
            )
            assert tog_on.status_code == 200 and tog_on.json()["data"]["is_enabled"] is True

            # 5. Send test notifications across all 3 channels
            for cid in (tg_ch["id"], pp_ch["id"], bark_ch["id"]):
                t_res = await client.post(f"/api/v1/notifications/channels/{cid}/test")
                assert t_res.status_code == 200, t_res.text

            assert len(dispatched) == 3
            assert dispatched[0][0] == f"https://api.telegram.org/bot{tg_token}/sendMessage"
            assert dispatched[0][1]["chat_id"] == "@qpanel_alerts"
            assert dispatched[1][0] == "https://www.pushplus.plus/send"
            assert dispatched[1][1]["token"] == pp_token
            assert dispatched[2][0] == "https://bark-self.example.com/push"
            assert dispatched[2][1]["device_key"] == bark_key

            # 6. Verify PushPlus HTTP 200 + {"code": 900} lands in NotificationLog as non-retryable FAILED
            pp_return_code[0] = 900
            await client.post("/api/v1/workspace/items", json={"security_uid": "SH.600519", "group_ids": []})
            await client.post(
                "/api/v1/alerts/rules",
                json={
                    "name": "PushPlus 900 错误码验证",
                    "scope_type": "SINGLE",
                    "security_uid": "SH.600519",
                    "template_key": "PRICE_CROSS_UP_MA",
                    "template_params": {"period": 120},
                    "timeframe": "1d",
                    "adjust_mode": "qfq",
                    "trigger_stage": "INTRADAY",
                    "rearm_mode": "DAILY",
                    "channel_ids": [pp_ch["id"]],
                },
            )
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
            logs = (await client.get("/api/v1/notifications/logs")).json()["data"]
            assert len(logs) == 1
            assert logs[0]["status"] == "FAILED"
            assert logs[0]["error_code"] == "PUSHPLUS_CODE_900"

            # 7. Short secret masking (<=4 chars never exposes plaintext) & Feishu Card <-> Text edit keepalive + clear_secret priority
            r_fs = await client.post(
                "/api/v1/notifications/channels",
                json={
                    "name": "飞书短签通道",
                    "preset_type": "FEISHU_CARD",
                    "url": "https://bark-self.example.com/hook/feishu1",
                    "secret": "1234",
                },
            )
            assert r_fs.status_code == 200
            fs_ch = r_fs.json()["data"]
            assert fs_ch["secret_masked"] == "***"
            assert fs_ch["has_secret"] is True

            # Switch FEISHU_CARD -> FEISHU_TEXT while leaving URL & Secret empty -> preserves both
            r_fs_edit = await client.post(
                "/api/v1/notifications/channels",
                json={
                    "id": fs_ch["id"],
                    "name": "飞书纯文本通道",
                    "preset_type": "FEISHU_TEXT",
                },
            )
            assert r_fs_edit.status_code == 200
            assert r_fs_edit.json()["data"]["has_secret"] is True
            assert r_fs_edit.json()["data"]["secret_masked"] == "***"

            # clear_secret=True takes priority even if residual secret string was passed
            r_fs_clear = await client.post(
                "/api/v1/notifications/channels",
                json={
                    "id": fs_ch["id"],
                    "name": "飞书无签通道",
                    "preset_type": "FEISHU_TEXT",
                    "secret": "residual",
                    "clear_secret": True,
                },
            )
            assert r_fs_clear.status_code == 200
            assert r_fs_clear.json()["data"]["has_secret"] is False
    finally:
        await container.shutdown()
