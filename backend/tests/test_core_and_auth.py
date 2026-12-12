"""Tests for QPanel core defensive guardrails, MarketClock, SecretVault, and AuthService."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime

import pytest

from qpanel.core.clock import MarketClock, sanitize_json_payload
from qpanel.core.config import QPanelSettings
from qpanel.core.security import SecretDecryptionError, SecretVault
from qpanel.db.session import build_async_engine, build_session_factory, init_schema
from qpanel.domain.models import (
    AdjustMode,
    AssetType,
    KlineBarData,
    Market,
    Timeframe,
    UserRole,
    infer_price_decimals,
    parse_security_uid,
)
from qpanel.services.auth_service import AuthError, AuthService


def test_parse_security_uid_variants() -> None:
    assert parse_security_uid("600519") == (Market.SH, "600519", "SH.600519")
    assert parse_security_uid("sz000001") == (Market.SZ, "000001", "SZ.000001")
    assert parse_security_uid("920001") == (Market.BJ, "920001", "BJ.920001")
    assert parse_security_uid("830799") == (Market.BJ, "830799", "BJ.830799")
    assert parse_security_uid("510300") == (Market.SH, "510300", "SH.510300")
    assert parse_security_uid("SH.000300") == (Market.SH, "000300", "SH.000300")
    assert parse_security_uid("HK.00700") == (Market.HK, "00700", "HK.00700")
    assert parse_security_uid("US.AAPL") == (Market.US, "AAPL", "US.AAPL")
    with pytest.raises(ValueError, match="6 digits"):
        parse_security_uid("SH.60051")
    with pytest.raises(ValueError, match="6 digits"):
        parse_security_uid("SZ.ABCDEF")


def test_infer_price_decimals_from_unadjusted_bars() -> None:
    from datetime import date
    from decimal import Decimal

    # 1. Ordinary A-share stock with 2-decimal prices -> 2
    stock_bars = [
        KlineBarData(
            "SH.600519",
            Timeframe.DAY,
            AdjustMode.NONE,
            date(2026, 12, 11),
            Decimal("1520.0000"),
            Decimal("1545.5000"),
            Decimal("1518.2000"),
            Decimal("1542.0000"),
            Decimal("20000"),
        )
    ]
    assert infer_price_decimals(AssetType.STOCK, stock_bars) == 2

    # 2. B-share / HK penny / cross-border security classified as STOCK whose historical bars carry 3 decimals,
    #    even when today's latest close lands on a round .500! -> locked at 3 without jitter!
    bshare_bars = [
        KlineBarData(
            "SH.900901",
            Timeframe.DAY,
            AdjustMode.NONE,
            date(2026, 12, 10),
            Decimal("0.5080"),
            Decimal("0.5120"),
            Decimal("0.5040"),
            Decimal("0.5090"),
            Decimal("5000"),
        ),
        KlineBarData(
            "SH.900901",
            Timeframe.DAY,
            AdjustMode.NONE,
            date(2026, 12, 11),
            Decimal("0.5100"),
            Decimal("0.5100"),
            Decimal("0.5000"),
            Decimal("0.5000"),
            Decimal("4200"),
        ),
    ]
    assert infer_price_decimals(AssetType.STOCK, bshare_bars) == 3

    # 3. 4-decimal instrument -> 4
    bond_bars = [
        KlineBarData(
            "US.PENNY",
            Timeframe.DAY,
            AdjustMode.NONE,
            date(2026, 12, 11),
            Decimal("0.1234"),
            Decimal("0.1250"),
            Decimal("0.1200"),
            Decimal("0.1240"),
            Decimal("1000"),
        )
    ]
    assert infer_price_decimals(AssetType.STOCK, bond_bars) == 4


def test_market_clock_blocks_pre_market_fake_auction() -> None:
    # 2026-12-01 is Tuesday. 01:18 UTC == 09:18 Asia/Shanghai (pre-09:25 cancelable auction -> MUST BE FALSE)
    clock_0918 = MarketClock(lambda: datetime(2026, 12, 1, 1, 18, 0, tzinfo=UTC))
    assert clock_0918.is_cn_intraday_window() is False

    # 01:26 UTC == 09:26 Asia/Shanghai (post-09:25 matched auction -> TRUE)
    clock_0926 = MarketClock(lambda: datetime(2026, 12, 1, 1, 26, 0, tzinfo=UTC))
    assert clock_0926.is_cn_intraday_window() is True

    # 04:00 UTC == 12:00 Asia/Shanghai (lunch break -> FALSE)
    clock_lunch = MarketClock(lambda: datetime(2026, 12, 1, 4, 0, 0, tzinfo=UTC))
    assert clock_lunch.is_cn_intraday_window() is False


def test_json_nan_inf_sanitizer() -> None:
    dirty = {"ma5": 12.345, "bad_nan": float("nan"), "bad_inf": float("inf"), "arr": [float("-inf"), 1.5]}
    cleaned = sanitize_json_payload(dirty)
    assert cleaned == {"ma5": 12.345, "bad_nan": None, "bad_inf": None, "arr": [None, 1.5]}
    # Must serialize cleanly under strict allow_nan=False
    encoded = json.dumps(cleaned, allow_nan=False)
    assert "null" in encoded


def test_secret_vault_version_rotation_and_aad() -> None:
    k1 = b"0" * 32
    k2 = b"1" * 32
    vault_v1 = SecretVault("v1", {"v1": k1})
    ct_v1 = vault_v1.encrypt("https://open.feishu.cn/open-apis/bot/v2/hook/secret", aad="user:1")
    assert ct_v1.startswith("v1:")

    # Rotate to v2 while keeping v1 in keyring
    vault_v2 = SecretVault("v2", {"v2": k2, "v1": k1})
    assert (
        vault_v2.decrypt(ct_v1, aad="user:1")
        == "https://open.feishu.cn/open-apis/bot/v2/hook/secret"
    )
    with pytest.raises(SecretDecryptionError):
        vault_v2.decrypt(ct_v1, aad="user:2")


def test_production_config_rejects_default_secrets() -> None:
    with pytest.raises(ValueError, match="Production environment refuses"):
        QPanelSettings(app_env="production")

    strong_key = base64.urlsafe_b64encode(b"x" * 32).decode("ascii")
    with pytest.raises(ValueError, match="default/placeholder database password"):
        QPanelSettings(
            app_env="production",
            secret_key=strong_key,
            database_url="postgresql+asyncpg://qpanel:ReplaceWithStrongDbPassword2026@postgres:5432/qpanel",
        )

    ok = QPanelSettings(
        app_env="production",
        secret_key=strong_key,
        database_url="postgresql+asyncpg://qpanel:StrongProdPass99@postgres:5432/qpanel",
    )
    assert ok.app_env == "production"


async def test_auth_first_user_admin_and_registration_modes() -> None:
    engine = build_async_engine("sqlite+aiosqlite:///:memory:")
    await init_schema(engine)
    sf = build_session_factory(engine)
    settings = QPanelSettings(app_env="test", database_url="sqlite+aiosqlite:///:memory:")
    clock = MarketClock(lambda: datetime(2026, 12, 1, 2, 0, 0, tzinfo=UTC))
    auth = AuthService(sf, settings, clock)

    # First registered user automatically becomes ADMIN
    admin_user, admin_sid = await auth.register_user(
        username="founder", email="founder@example.com", password="Password123!"
    )
    assert admin_user.role == UserRole.ADMIN
    resolved = await auth.resolve_session(admin_sid)
    assert resolved is not None and resolved.username == "founder"

    # Admin switches registration mode to INVITE_ONLY
    await auth.update_system_settings(actor=admin_user, registration_mode="INVITE_ONLY")

    with pytest.raises(AuthError) as exc_info:
        await auth.register_user(username="alice", email="alice@example.com", password="Password123!")
    assert exc_info.value.code == "INVITE_REQUIRED"

    # Admin generates invite -> Alice registers as regular USER -> second reuse fails
    inv = await auth.create_invitation(admin_user, ttl_days=3)
    alice, _ = await auth.register_user(
        username="alice",
        email="alice@example.com",
        password="Password123!",
        invite_code=inv["invite_code"],
    )
    assert alice.role == UserRole.USER

    with pytest.raises(AuthError) as exc_reuse:
        await auth.register_user(
            username="bob",
            email="bob@example.com",
            password="Password123!",
            invite_code=inv["invite_code"],
        )
    assert exc_reuse.value.code == "INVALID_INVITE"

    # Switch to CLOSED and update intraday polling interval
    updated_sys = await auth.update_system_settings(
        actor=admin_user, registration_mode="CLOSED", intraday_sync_interval_sec=45
    )
    assert updated_sys["intraday_sync_interval_sec"] == 45
    assert (await auth.get_system_settings())["intraday_sync_interval_sec"] == 45
    with pytest.raises(AuthError) as exc_closed:
        await auth.register_user(username="charlie", email="c@example.com", password="Password123!")
    assert exc_closed.value.code == "REGISTRATION_CLOSED"

    await engine.dispose()
