"""SQLAlchemy 2.0 ORM schema definitions covering QPanel's 12 core storage entities."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


# 1. Users
class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False)
    username_lower: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    email: Mapped[str] = mapped_column(String(128), nullable=False)
    email_lower: Mapped[str] = mapped_column(String(128), nullable=False, unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="USER")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    preferences_json: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=lambda: {"theme": "dark", "color_scheme": "cn_red_up", "default_adjust": "qfq"},
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utc_now)


# 2. User Sessions (Same-Origin HttpOnly Sliding Sessions)
class UserSession(Base):
    __tablename__ = "user_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    user_agent: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utc_now)


# 3. System Settings (Registration Mode, Quotas, Sync Intervals)
class SystemSetting(Base):
    __tablename__ = "system_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value_json: Mapped[Any] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utc_now)


# 4. Invitation Codes
class InvitationCode(Base):
    __tablename__ = "invitation_codes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    code_hint: Mapped[str] = mapped_column(String(16), nullable=False)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    used_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    is_revoked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utc_now)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# 5. Securities Master
class Security(Base):
    __tablename__ = "securities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    security_uid: Mapped[str] = mapped_column(String(24), nullable=False, unique=True, index=True)
    market: Mapped[str] = mapped_column(String(8), nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    pinyin_abbr: Mapped[str] = mapped_column(String(32), nullable=False, default="", index=True)
    asset_type: Mapped[str] = mapped_column(String(16), nullable=False, default="STOCK")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    qfq_factor_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    data_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utc_now)


# 6. Multi-Timeframe (1d/1w/1M) & Dual-Adjust (qfq/none) K-Line Bars
class KlineBar(Base):
    __tablename__ = "kline_bars"

    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.id", ondelete="CASCADE"), primary_key=True
    )
    timeframe: Mapped[str] = mapped_column(String(4), primary_key=True)
    adjust_mode: Mapped[str] = mapped_column(String(8), primary_key=True)
    bar_date: Mapped[date] = mapped_column(Date, primary_key=True)
    open: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    high: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    low: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    close: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    volume: Mapped[Decimal] = mapped_column(Numeric(22, 2), nullable=False)
    amount: Mapped[Decimal | None] = mapped_column(Numeric(24, 2), nullable=True)


# 7. Cash Dividend Events
class DividendEvent(Base):
    __tablename__ = "dividend_events"
    __table_args__ = (UniqueConstraint("security_id", "ex_date", name="uq_dividend_sec_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.id", ondelete="CASCADE"), nullable=False, index=True
    )
    ex_date: Mapped[date] = mapped_column(Date, nullable=False)
    cash_per_share: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)


# 8. Trading Calendar
class TradingCalendar(Base):
    __tablename__ = "trading_calendar"

    market: Mapped[str] = mapped_column(String(8), primary_key=True)
    cal_date: Mapped[date] = mapped_column(Date, primary_key=True)
    is_open: Mapped[bool] = mapped_column(Boolean, nullable=False)
    source: Mapped[str] = mapped_column(String(24), nullable=False, default="TDX_ACTUAL")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utc_now)


# 9. Watch Groups (Tabs)
class WatchGroup(Base):
    __tablename__ = "watch_groups"
    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_user_group_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(48), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    use_custom_columns: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utc_now)


# 10. Watch Items (User Security Pool + Multi-Group Membership)
class WatchItem(Base):
    __tablename__ = "watch_items"
    __table_args__ = (UniqueConstraint("user_id", "security_id", name="uq_user_watch_security"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.id", ondelete="CASCADE"), nullable=False, index=True
    )
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    group_ids_json: Mapped[list[int]] = mapped_column(JSON, nullable=False, default=list)
    group_orders_json: Mapped[dict[str, int]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utc_now)


# 11a. User Saved MyLang Formulas
class UserFormula(Base):
    __tablename__ = "user_formulas"
    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_user_formula_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    expression_text: Mapped[str] = mapped_column(Text, nullable=False)
    output_format: Mapped[str] = mapped_column(String(16), nullable=False, default="number")  # number|percent|boolean
    decimals: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    required_lookback: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utc_now)


# 11b. Dynamic Table Columns (Global Default when group_id is NULL, or Per-Group Override)
class TableColumn(Base):
    __tablename__ = "table_columns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    group_id: Mapped[int | None] = mapped_column(
        ForeignKey("watch_groups.id", ondelete="CASCADE"), nullable=True, index=True
    )
    column_type: Mapped[str] = mapped_column(String(16), nullable=False, default="BUILTIN")  # BUILTIN|FORMULA
    indicator_key: Mapped[str] = mapped_column(String(32), nullable=False)
    display_name: Mapped[str] = mapped_column(String(64), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(4), nullable=False, default="1d")
    adjust_policy: Mapped[str] = mapped_column(String(12), nullable=False, default="INHERIT")
    params_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    formula_id: Mapped[int | None] = mapped_column(
        ForeignKey("user_formulas.id", ondelete="CASCADE"), nullable=True
    )
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


# 12a. Multi-Channel Notification Endpoints (AES-GCM Encrypted Credentials & Channel Params)
class WebhookChannel(Base):
    __tablename__ = "webhook_channels"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    preset_type: Mapped[str] = mapped_column(String(24), nullable=False, default="FEISHU_CARD")
    http_method: Mapped[str] = mapped_column(String(8), nullable=False, default="POST")
    encrypted_url: Mapped[str] = mapped_column(Text, nullable=False)
    url_masked: Mapped[str] = mapped_column(String(128), nullable=False)
    encrypted_secret: Mapped[str] = mapped_column(Text, nullable=False, default="")
    has_secret: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    headers_json: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False, default=dict)
    params_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    single_template: Mapped[str] = mapped_column(Text, nullable=False, default="")
    batch_template: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utc_now)


# 12b. Alert Rules (SINGLE / GROUP / ALL_WATCHED, Intraday & Close Stages)
class AlertRule(Base):
    __tablename__ = "alert_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(96), nullable=False)
    scope_type: Mapped[str] = mapped_column(String(16), nullable=False, default="SINGLE")
    security_id: Mapped[int | None] = mapped_column(
        ForeignKey("securities.id", ondelete="CASCADE"), nullable=True
    )
    group_id: Mapped[int | None] = mapped_column(
        ForeignKey("watch_groups.id", ondelete="CASCADE"), nullable=True
    )
    excluded_uids_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    template_key: Mapped[str] = mapped_column(String(32), nullable=False, default="CUSTOM_FORMULA")
    template_params_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    condition_expr: Mapped[str] = mapped_column(Text, nullable=False)
    timeframe: Mapped[str] = mapped_column(String(4), nullable=False, default="1d")
    adjust_mode: Mapped[str] = mapped_column(String(8), nullable=False, default="qfq")
    trigger_stage: Mapped[str] = mapped_column(String(12), nullable=False, default="BOTH")
    rearm_mode: Mapped[str] = mapped_column(String(12), nullable=False, default="EDGE")
    channel_ids_json: Mapped[list[int]] = mapped_column(JSON, nullable=False, default=list)
    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utc_now)


# 12c. Per-Security Alert Trigger & Same-Day Cooldown State
class AlertState(Base):
    __tablename__ = "alert_states"

    rule_id: Mapped[int] = mapped_column(
        ForeignKey("alert_rules.id", ondelete="CASCADE"), primary_key=True
    )
    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.id", ondelete="CASCADE"), primary_key=True
    )
    last_intraday_satisfied: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    last_intraday_notified_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    last_close_satisfied: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    last_close_notified_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=_utc_now
    )


# 12d. Notification Delivery Outbox & Logs
class NotificationLog(Base):
    __tablename__ = "notification_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    channel_id: Mapped[int | None] = mapped_column(
        ForeignKey("webhook_channels.id", ondelete="SET NULL"), nullable=True
    )
    channel_name: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    stage: Mapped[str] = mapped_column(String(16), nullable=False)
    is_batch_digest: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    item_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    summary_text: Mapped[str] = mapped_column(Text, nullable=False)
    matched_items_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING", index=True)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utc_now)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
