"""Application configuration with fail-fast production credential validation."""

from __future__ import annotations

import base64
import json
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

INSECURE_PLACEHOLDERS = {
    "",
    "changeme",
    "change-me",
    "replace-with-32-byte-base64-key",
    "ReplaceWithYour32ByteBase64GeneratedSecretKey=",
    "dev-secret-key-do-not-use-in-prod-012345",
}

INSECURE_DB_PASSWORDS = (
    "qpanel_dev_pass",
    "ReplaceWithStrongDbPassword2026",
)


class QPanelSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="QPANEL_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: Literal["development", "test", "production"] = "development"
    run_mode: Literal["all", "web", "worker"] = "all"
    http_host: str = "0.0.0.0"
    http_port: int = 8080

    database_url: str = "postgresql+asyncpg://qpanel:qpanel_dev_pass@postgres:5432/qpanel"
    redis_url: str = "redis://redis:6379/0"
    enable_redis: bool = True

    # AES-GCM 32-byte URL-safe base64 master key (default valid 32-byte dev key for local/test)
    secret_key: str = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
    secret_key_version: str = "v1"
    previous_secret_keys_json: str = "{}"

    # Cookie & Session
    session_cookie_name: str = "qpanel_sid"
    session_ttl_seconds: int = 60 * 60 * 24 * 14  # 14 days sliding
    cookie_secure: bool = False

    # Initial admin bootstrap (optional; if empty, first registered user becomes ADMIN)
    init_admin_username: str = ""
    init_admin_email: str = ""
    init_admin_password: str = ""

    # Sync & Market Data
    intraday_sync_interval_sec: int = Field(default=3, ge=3, le=3600)
    manual_refresh_cooldown_sec: int = Field(default=3, ge=1, le=300)
    tdx_pool_workers: int = 4
    tdx_timeout_sec: float = 15.0
    tdx_hosts_csv: str = ""
    enable_akshare_aux: bool = True

    # SSRF & Webhook Security
    allow_private_webhook: bool = False
    allowed_private_cidrs_csv: str = ""
    webhook_timeout_sec: float = 5.0
    webhook_max_response_bytes: int = 4096

    # Default User Resource Quotas
    quota_max_watch_items: int = Field(default=300, ge=10)
    quota_max_groups: int = Field(default=20, ge=1)
    quota_max_formulas: int = Field(default=50, ge=1)
    quota_max_alert_rules: int = Field(default=100, ge=1)
    quota_max_webhooks: int = Field(default=5, ge=1)

    # Static SPA dist directory
    frontend_dist_dir: str = "/app/frontend/dist"

    def decoded_secret_keyring(self) -> tuple[str, dict[str, bytes]]:
        """Validate and decode current + previous 32-byte AES-GCM keys."""
        raw_previous = json.loads(self.previous_secret_keys_json or "{}")
        if not isinstance(raw_previous, dict):
            raise ValueError("previous_secret_keys_json must decode to a JSON object")

        def _decode_key(label: str, encoded: str) -> bytes:
            padded = encoded.strip() + "=" * (-len(encoded.strip()) % 4)
            try:
                raw = base64.urlsafe_b64decode(padded.encode("ascii"))
            except Exception as exc:
                raise ValueError(f"{label} is not valid base64") from exc
            if len(raw) != 32:
                raise ValueError(f"{label} must decode to exactly 32 bytes (got {len(raw)})")
            return raw

        keyring: dict[str, bytes] = {
            self.secret_key_version: _decode_key("secret_key", self.secret_key)
        }
        for version, val in raw_previous.items():
            if version == self.secret_key_version:
                raise ValueError(f"Duplicate key version in previous_secret_keys_json: {version}")
            keyring[str(version)] = _decode_key(f"previous_key[{version}]", str(val))
        return self.secret_key_version, keyring

    @model_validator(mode="after")
    def _validate_security_boundaries(self) -> QPanelSettings:
        if self.app_env == "production":
            default_dev_key = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
            if self.secret_key.strip() in INSECURE_PLACEHOLDERS | {default_dev_key}:
                raise ValueError(
                    "Production environment refuses to start with default/placeholder QPANEL_SECRET_KEY"
                )
            if any(bad_pw in self.database_url for bad_pw in INSECURE_DB_PASSWORDS):
                raise ValueError(
                    "Production environment refuses to start with default/placeholder database password"
                )
        self.decoded_secret_keyring()
        return self
