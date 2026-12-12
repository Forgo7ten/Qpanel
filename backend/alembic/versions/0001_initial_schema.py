"""Initial QPanel frozen schema baseline (16 physical tables for the 12 core domain entities)."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    existing: set[str] = set()
    if not op.get_context().as_sql:
        existing = set(sa.inspect(bind).get_table_names())

    if "users" not in existing:
        op.create_table(
            "users",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("username", sa.String(64), nullable=False),
            sa.Column("username_lower", sa.String(64), nullable=False),
            sa.Column("email", sa.String(128), nullable=False),
            sa.Column("email_lower", sa.String(128), nullable=False),
            sa.Column("password_hash", sa.String(255), nullable=False),
            sa.Column("role", sa.String(16), nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False),
            sa.Column("preferences_json", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_users_username_lower", "users", ["username_lower"], unique=True)
        op.create_index("ix_users_email_lower", "users", ["email_lower"], unique=True)

    if "user_sessions" not in existing:
        op.create_table(
            "user_sessions",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("token_hash", sa.String(64), nullable=False),
            sa.Column("user_agent", sa.String(255), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_user_sessions_user_id", "user_sessions", ["user_id"])
        op.create_index("ix_user_sessions_token_hash", "user_sessions", ["token_hash"], unique=True)
        op.create_index("ix_user_sessions_expires_at", "user_sessions", ["expires_at"])

    if "system_settings" not in existing:
        op.create_table(
            "system_settings",
            sa.Column("key", sa.String(64), primary_key=True),
            sa.Column("value_json", sa.JSON(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )

    if "invitation_codes" not in existing:
        op.create_table(
            "invitation_codes",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("code_hash", sa.String(64), nullable=False),
            sa.Column("code_hint", sa.String(16), nullable=False),
            sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("used_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("is_revoked", sa.Boolean(), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_invitation_codes_code_hash", "invitation_codes", ["code_hash"], unique=True)

    if "securities" not in existing:
        op.create_table(
            "securities",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("security_uid", sa.String(24), nullable=False),
            sa.Column("market", sa.String(8), nullable=False),
            sa.Column("code", sa.String(16), nullable=False),
            sa.Column("name", sa.String(64), nullable=False),
            sa.Column("pinyin_abbr", sa.String(32), nullable=False),
            sa.Column("asset_type", sa.String(16), nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False),
            sa.Column("qfq_factor_hash", sa.String(64), nullable=False),
            sa.Column("data_version", sa.Integer(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_securities_security_uid", "securities", ["security_uid"], unique=True)
        op.create_index("ix_securities_market", "securities", ["market"])
        op.create_index("ix_securities_code", "securities", ["code"])
        op.create_index("ix_securities_name", "securities", ["name"])
        op.create_index("ix_securities_pinyin_abbr", "securities", ["pinyin_abbr"])

    if "kline_bars" not in existing:
        op.create_table(
            "kline_bars",
            sa.Column(
                "security_id",
                sa.Integer(),
                sa.ForeignKey("securities.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column("timeframe", sa.String(4), primary_key=True),
            sa.Column("adjust_mode", sa.String(8), primary_key=True),
            sa.Column("bar_date", sa.Date(), primary_key=True),
            sa.Column("open", sa.Numeric(18, 4), nullable=False),
            sa.Column("high", sa.Numeric(18, 4), nullable=False),
            sa.Column("low", sa.Numeric(18, 4), nullable=False),
            sa.Column("close", sa.Numeric(18, 4), nullable=False),
            sa.Column("volume", sa.Numeric(22, 2), nullable=False),
            sa.Column("amount", sa.Numeric(24, 2), nullable=True),
        )

    if "dividend_events" not in existing:
        op.create_table(
            "dividend_events",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "security_id",
                sa.Integer(),
                sa.ForeignKey("securities.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("ex_date", sa.Date(), nullable=False),
            sa.Column("cash_per_share", sa.Numeric(18, 6), nullable=False),
            sa.UniqueConstraint("security_id", "ex_date", name="uq_dividend_sec_date"),
        )
        op.create_index("ix_dividend_events_security_id", "dividend_events", ["security_id"])

    if "trading_calendar" not in existing:
        op.create_table(
            "trading_calendar",
            sa.Column("market", sa.String(8), primary_key=True),
            sa.Column("cal_date", sa.Date(), primary_key=True),
            sa.Column("is_open", sa.Boolean(), nullable=False),
            sa.Column("source", sa.String(24), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )

    if "watch_groups" not in existing:
        op.create_table(
            "watch_groups",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("name", sa.String(48), nullable=False),
            sa.Column("sort_order", sa.Integer(), nullable=False),
            sa.Column("use_custom_columns", sa.Boolean(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("user_id", "name", name="uq_user_group_name"),
        )
        op.create_index("ix_watch_groups_user_id", "watch_groups", ["user_id"])

    if "watch_items" not in existing:
        op.create_table(
            "watch_items",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column(
                "security_id",
                sa.Integer(),
                sa.ForeignKey("securities.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("sort_order", sa.Integer(), nullable=False),
            sa.Column("group_ids_json", sa.JSON(), nullable=False),
            sa.Column("group_orders_json", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("user_id", "security_id", name="uq_user_watch_security"),
        )
        op.create_index("ix_watch_items_user_id", "watch_items", ["user_id"])
        op.create_index("ix_watch_items_security_id", "watch_items", ["security_id"])

    if "user_formulas" not in existing:
        op.create_table(
            "user_formulas",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("name", sa.String(64), nullable=False),
            sa.Column("expression_text", sa.Text(), nullable=False),
            sa.Column("output_format", sa.String(16), nullable=False),
            sa.Column("decimals", sa.Integer(), nullable=False),
            sa.Column("required_lookback", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("user_id", "name", name="uq_user_formula_name"),
        )
        op.create_index("ix_user_formulas_user_id", "user_formulas", ["user_id"])

    if "table_columns" not in existing:
        op.create_table(
            "table_columns",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column(
                "group_id",
                sa.Integer(),
                sa.ForeignKey("watch_groups.id", ondelete="CASCADE"),
                nullable=True,
            ),
            sa.Column("column_type", sa.String(16), nullable=False),
            sa.Column("indicator_key", sa.String(32), nullable=False),
            sa.Column("display_name", sa.String(64), nullable=False),
            sa.Column("timeframe", sa.String(4), nullable=False),
            sa.Column("adjust_policy", sa.String(12), nullable=False),
            sa.Column("params_json", sa.JSON(), nullable=False),
            sa.Column(
                "formula_id",
                sa.Integer(),
                sa.ForeignKey("user_formulas.id", ondelete="CASCADE"),
                nullable=True,
            ),
            sa.Column("sort_order", sa.Integer(), nullable=False),
        )
        op.create_index("ix_table_columns_user_id", "table_columns", ["user_id"])
        op.create_index("ix_table_columns_group_id", "table_columns", ["group_id"])

    if "webhook_channels" not in existing:
        op.create_table(
            "webhook_channels",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("name", sa.String(64), nullable=False),
            sa.Column("preset_type", sa.String(24), nullable=False),
            sa.Column("http_method", sa.String(8), nullable=False),
            sa.Column("encrypted_url", sa.Text(), nullable=False),
            sa.Column("url_masked", sa.String(128), nullable=False),
            sa.Column("encrypted_secret", sa.Text(), nullable=False),
            sa.Column("has_secret", sa.Boolean(), nullable=False),
            sa.Column("headers_json", sa.JSON(), nullable=False),
            sa.Column("params_json", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("single_template", sa.Text(), nullable=False),
            sa.Column("batch_template", sa.Text(), nullable=False),
            sa.Column("is_enabled", sa.Boolean(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_webhook_channels_user_id", "webhook_channels", ["user_id"])

    if "alert_rules" not in existing:
        op.create_table(
            "alert_rules",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("name", sa.String(96), nullable=False),
            sa.Column("scope_type", sa.String(16), nullable=False),
            sa.Column(
                "security_id",
                sa.Integer(),
                sa.ForeignKey("securities.id", ondelete="CASCADE"),
                nullable=True,
            ),
            sa.Column(
                "group_id",
                sa.Integer(),
                sa.ForeignKey("watch_groups.id", ondelete="CASCADE"),
                nullable=True,
            ),
            sa.Column("excluded_uids_json", sa.JSON(), nullable=False),
            sa.Column("template_key", sa.String(32), nullable=False),
            sa.Column("template_params_json", sa.JSON(), nullable=False),
            sa.Column("condition_expr", sa.Text(), nullable=False),
            sa.Column("timeframe", sa.String(4), nullable=False),
            sa.Column("adjust_mode", sa.String(8), nullable=False),
            sa.Column("trigger_stage", sa.String(12), nullable=False),
            sa.Column("rearm_mode", sa.String(12), nullable=False),
            sa.Column("channel_ids_json", sa.JSON(), nullable=False),
            sa.Column("is_enabled", sa.Boolean(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_alert_rules_user_id", "alert_rules", ["user_id"])

    if "alert_states" not in existing:
        op.create_table(
            "alert_states",
            sa.Column(
                "rule_id",
                sa.Integer(),
                sa.ForeignKey("alert_rules.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column(
                "security_id",
                sa.Integer(),
                sa.ForeignKey("securities.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column("last_intraday_satisfied", sa.Boolean(), nullable=True),
            sa.Column("last_intraday_notified_date", sa.Date(), nullable=True),
            sa.Column("last_close_satisfied", sa.Boolean(), nullable=True),
            sa.Column("last_close_notified_date", sa.Date(), nullable=True),
        )

    if "notification_logs" not in existing:
        op.create_table(
            "notification_logs",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column(
                "channel_id",
                sa.Integer(),
                sa.ForeignKey("webhook_channels.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("channel_name", sa.String(64), nullable=False),
            sa.Column("stage", sa.String(16), nullable=False),
            sa.Column("is_batch_digest", sa.Boolean(), nullable=False),
            sa.Column("item_count", sa.Integer(), nullable=False),
            sa.Column("title", sa.String(160), nullable=False),
            sa.Column("summary_text", sa.Text(), nullable=False),
            sa.Column("matched_items_json", sa.JSON(), nullable=False),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("retry_count", sa.Integer(), nullable=False),
            sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("error_code", sa.String(64), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_notification_logs_user_id", "notification_logs", ["user_id"])
        op.create_index("ix_notification_logs_status", "notification_logs", ["status"])


def downgrade() -> None:
    for tbl in (
        "notification_logs",
        "alert_states",
        "alert_rules",
        "webhook_channels",
        "table_columns",
        "user_formulas",
        "watch_items",
        "watch_groups",
        "trading_calendar",
        "dividend_events",
        "kline_bars",
        "securities",
        "invitation_codes",
        "system_settings",
        "user_sessions",
        "users",
    ):
        op.drop_table(tbl)
