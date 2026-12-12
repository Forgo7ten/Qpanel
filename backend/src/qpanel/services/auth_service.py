"""Authentication, dynamic registration policy, invitation codes, and sliding HttpOnly sessions."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from qpanel.core.clock import MarketClock
from qpanel.core.config import QPanelSettings
from qpanel.core.security import PasswordManager, generate_opaque_token, sha256_hex
from qpanel.db.models import InvitationCode, SystemSetting, User, UserSession
from qpanel.domain.models import RegistrationMode, UserRole

SETTING_REGISTRATION_MODE = "registration_mode"
SETTING_QUOTAS = "user_quotas"
SETTING_SYNC_INTERVAL = "intraday_sync_interval_sec"
SYSTEM_SETTINGS_CACHE_TTL_SEC = 5.0


class AuthError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class AuthenticatedUser:
    id: int
    username: str
    email: str
    role: UserRole
    preferences: dict[str, Any]


class AuthService:
    """Seam-ready authentication and system registration policy service."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: QPanelSettings,
        clock: MarketClock,
        password_manager: PasswordManager | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._clock = clock
        self._passwords = password_manager or PasswordManager()
        self._reg_lock = asyncio.Lock()
        self._sys_settings_cache: tuple[float, dict[str, Any]] | None = None

    async def bootstrap_preset_admin_if_configured(self) -> None:
        """Create initial ADMIN from environment variables when the user table is empty."""
        username = self._settings.init_admin_username.strip()
        email = self._settings.init_admin_email.strip()
        password = self._settings.init_admin_password
        if not (username and email and password):
            return

        async with self._reg_lock:
            async with self._session_factory() as session:
                count = int((await session.scalar(select(func.count()).select_from(User))) or 0)
                if count > 0:
                    return
                admin = User(
                    username=username,
                    username_lower=username.lower(),
                    email=email,
                    email_lower=email.lower(),
                    password_hash=self._passwords.hash_password(password),
                    role=UserRole.ADMIN.value,
                    is_active=True,
                    created_at=self._clock.now_utc(),
                )
                session.add(admin)
                try:
                    await session.commit()
                except IntegrityError:
                    await session.rollback()

    async def get_bootstrap_status(self) -> dict[str, Any]:
        async with self._session_factory() as session:
            user_count = int((await session.scalar(select(func.count()).select_from(User))) or 0)
            mode = await self._read_registration_mode(session)
            return {
                "has_admin": user_count > 0,
                "first_user_becomes_admin": user_count == 0,
                "registration_mode": mode.value,
            }

    def _invalidate_system_settings_cache(self) -> None:
        self._sys_settings_cache = None

    async def get_system_settings(self) -> dict[str, Any]:
        now_mono = time.monotonic()
        cached = self._sys_settings_cache
        if cached is not None and now_mono < cached[0]:
            snap = cached[1]
            return {
                "registration_mode": snap["registration_mode"],
                "quotas": dict(snap["quotas"]),
                "intraday_sync_interval_sec": snap["intraday_sync_interval_sec"],
            }

        async with self._session_factory() as session:
            mode = await self._read_registration_mode(session)
            quotas = await self._read_quotas(session)
            interval_row = await session.get(SystemSetting, SETTING_SYNC_INTERVAL)
            interval = max(3, min(3600, int(self._settings.intraday_sync_interval_sec)))
            if interval_row is not None:
                try:
                    interval = max(3, min(3600, int(interval_row.value_json)))
                except (TypeError, ValueError):
                    interval = max(3, min(3600, int(self._settings.intraday_sync_interval_sec)))
            payload = {
                "registration_mode": mode.value,
                "quotas": dict(quotas),
                "intraday_sync_interval_sec": interval,
            }
            self._sys_settings_cache = (time.monotonic() + SYSTEM_SETTINGS_CACHE_TTL_SEC, payload)
            return {
                "registration_mode": payload["registration_mode"],
                "quotas": dict(payload["quotas"]),
                "intraday_sync_interval_sec": payload["intraday_sync_interval_sec"],
            }

    async def get_user_quotas(self) -> dict[str, int]:
        async with self._session_factory() as session:
            return await self._read_quotas(session)

    async def update_system_settings(
        self,
        *,
        actor: AuthenticatedUser,
        registration_mode: str | None = None,
        quotas: dict[str, int] | None = None,
        intraday_sync_interval_sec: int | None = None,
    ) -> dict[str, Any]:
        if actor.role != UserRole.ADMIN:
            raise AuthError("FORBIDDEN", "仅系统管理员可修改全局设置")

        now = self._clock.now_utc()
        async with self._session_factory() as session:
            if registration_mode is not None:
                parsed_mode = RegistrationMode(registration_mode)
                await self._upsert_setting(session, SETTING_REGISTRATION_MODE, parsed_mode.value, now)
            if quotas is not None:
                current = await self._read_quotas(session)
                for k in ("max_watch_items", "max_groups", "max_formulas", "max_alert_rules", "max_webhooks"):
                    if k in quotas and int(quotas[k]) >= 1:
                        current[k] = int(quotas[k])
                await self._upsert_setting(session, SETTING_QUOTAS, current, now)
            if intraday_sync_interval_sec is not None:
                bounded = max(3, min(3600, int(intraday_sync_interval_sec)))
                await self._upsert_setting(session, SETTING_SYNC_INTERVAL, bounded, now)
            await session.commit()
        self._invalidate_system_settings_cache()
        return await self.get_system_settings()

    async def register_user(
        self,
        *,
        username: str,
        email: str,
        password: str,
        invite_code: str | None = None,
        user_agent: str = "",
    ) -> tuple[AuthenticatedUser, str]:
        clean_username = username.strip()
        clean_email = email.strip()
        if len(clean_username) < 2 or len(clean_username) > 48 or "@" in clean_username:
            raise AuthError("INVALID_USERNAME", "用户名长度须在 2~48 个字符之间且不能包含 @")
        if "@" not in clean_email or len(clean_email) > 120:
            raise AuthError("INVALID_EMAIL", "请输入有效的邮箱地址")

        try:
            pwd_hash = self._passwords.hash_password(password)
        except ValueError as exc:
            raise AuthError("WEAK_PASSWORD", str(exc)) from exc

        now = self._clock.now_utc()
        async with self._reg_lock:
            async with self._session_factory() as session:
                user_count = int((await session.scalar(select(func.count()).select_from(User))) or 0)
                is_first_user = user_count == 0
                reg_mode = await self._read_registration_mode(session)

                invite_row: InvitationCode | None = None
                if not is_first_user:
                    if reg_mode == RegistrationMode.CLOSED:
                        raise AuthError("REGISTRATION_CLOSED", "当前系统已关闭新用户注册")
                    if reg_mode == RegistrationMode.INVITE_ONLY:
                        if not invite_code or not invite_code.strip():
                            raise AuthError("INVITE_REQUIRED", "当前仅限邀请码注册，请填写有效邀请码")
                        code_hash = sha256_hex(invite_code.strip())
                        invite_row = await session.scalar(
                            select(InvitationCode).where(InvitationCode.code_hash == code_hash)
                        )
                        if (
                            invite_row is None
                            or invite_row.is_revoked
                            or invite_row.used_by is not None
                            or self._ensure_utc(invite_row.expires_at) <= now
                        ):
                            raise AuthError("INVALID_INVITE", "邀请码无效、已使用或已过期")

                conflict = await session.scalar(
                    select(User).where(
                        or_(
                            User.username_lower == clean_username.lower(),
                            User.email_lower == clean_email.lower(),
                        )
                    )
                )
                if conflict is not None:
                    raise AuthError("USER_EXISTS", "用户名或邮箱已被占用")

                role = UserRole.ADMIN if is_first_user else UserRole.USER
                user = User(
                    username=clean_username,
                    username_lower=clean_username.lower(),
                    email=clean_email,
                    email_lower=clean_email.lower(),
                    password_hash=pwd_hash,
                    role=role.value,
                    is_active=True,
                    preferences_json={
                        "theme": "dark",
                        "color_scheme": "cn_red_up",
                        "default_adjust": "qfq",
                    },
                    created_at=now,
                )
                session.add(user)
                try:
                    await session.flush()
                except IntegrityError as exc:
                    await session.rollback()
                    raise AuthError("USER_EXISTS", "用户名或邮箱已被占用") from exc

                if invite_row is not None:
                    claim_res = await session.execute(
                        update(InvitationCode)
                        .where(
                            InvitationCode.id == invite_row.id,
                            InvitationCode.used_by.is_(None),
                            InvitationCode.is_revoked.is_(False),
                        )
                        .values(used_by=user.id, used_at=now)
                    )
                    if (claim_res.rowcount or 0) != 1:
                        await session.rollback()
                        raise AuthError("INVALID_INVITE", "邀请码无效、已使用或已过期")

                raw_token = await self._create_session_row(session, user.id, user_agent, now)
                await session.commit()
                return self._to_auth_user(user), raw_token

    async def login(
        self,
        *,
        identifier: str,
        password: str,
        user_agent: str = "",
    ) -> tuple[AuthenticatedUser, str]:
        if len(password) > 128:
            raise AuthError("INVALID_CREDENTIALS", "账号或密码错误")
        ident = identifier.strip().lower()
        now = self._clock.now_utc()
        async with self._session_factory() as session:
            user = await session.scalar(
                select(User).where(or_(User.email_lower == ident, User.username_lower == ident))
            )

            valid = self._passwords.verify_password(password, user.password_hash if user else None)
            if not valid or user is None or not user.is_active:
                raise AuthError("INVALID_CREDENTIALS", "账号或密码错误")

            raw_token = await self._create_session_row(session, user.id, user_agent, now)
            await session.commit()
            return self._to_auth_user(user), raw_token

    async def resolve_session_with_renewal(
        self, raw_token: str | None
    ) -> tuple[AuthenticatedUser | None, bool]:
        if not raw_token:
            return None, False
        now = self._clock.now_utc()
        token_hash = sha256_hex(raw_token)
        async with self._session_factory() as session:
            sess = await session.scalar(
                select(UserSession).where(UserSession.token_hash == token_hash)
            )
            if sess is None or self._ensure_utc(sess.expires_at) <= now:
                if sess is not None:
                    await session.delete(sess)
                    await session.commit()
                return None, False

            user = await session.get(User, sess.user_id)
            if user is None or not user.is_active:
                return None, False

            renewed = False
            remaining = (self._ensure_utc(sess.expires_at) - now).total_seconds()
            if remaining < self._settings.session_ttl_seconds * 0.5:
                sess.expires_at = now + timedelta(seconds=self._settings.session_ttl_seconds)
                await session.commit()
                renewed = True

            return self._to_auth_user(user), renewed

    async def resolve_session(self, raw_token: str | None) -> AuthenticatedUser | None:
        user, _ = await self.resolve_session_with_renewal(raw_token)
        return user

    async def logout(self, raw_token: str | None) -> None:
        if not raw_token:
            return
        token_hash = sha256_hex(raw_token)
        async with self._session_factory() as session:
            await session.execute(delete(UserSession).where(UserSession.token_hash == token_hash))
            await session.commit()

    async def update_preferences(
        self, user_id: int, updates: dict[str, Any]
    ) -> AuthenticatedUser:
        async with self._session_factory() as session:
            user = await session.get(User, user_id)
            if user is None:
                raise AuthError("NOT_FOUND", "用户不存在")
            prefs = dict(user.preferences_json or {})
            if "theme" in updates and updates["theme"] in ("dark", "light"):
                prefs["theme"] = updates["theme"]
            if "color_scheme" in updates and updates["color_scheme"] in ("cn_red_up", "us_green_up"):
                prefs["color_scheme"] = updates["color_scheme"]
            if "default_adjust" in updates and updates["default_adjust"] in ("qfq", "none"):
                prefs["default_adjust"] = updates["default_adjust"]
            if "workspace_seeded" in updates:
                prefs["workspace_seeded"] = bool(updates["workspace_seeded"])
            user.preferences_json = prefs
            await session.commit()
            return self._to_auth_user(user)

    async def create_invitation(self, actor: AuthenticatedUser, ttl_days: int = 7) -> dict[str, Any]:
        if actor.role != UserRole.ADMIN:
            raise AuthError("FORBIDDEN", "仅管理员可创建邀请码")
        raw_code = f"QP-{generate_opaque_token(12)}"
        now = self._clock.now_utc()
        expires_at = now + timedelta(days=max(1, min(ttl_days, 90)))
        async with self._session_factory() as session:
            row = InvitationCode(
                code_hash=sha256_hex(raw_code),
                code_hint=f"{raw_code[:6]}...{raw_code[-4:]}",
                created_by=actor.id,
                expires_at=expires_at,
                created_at=now,
            )
            session.add(row)
            await session.commit()
            return {
                "id": row.id,
                "invite_code": raw_code,
                "code_hint": row.code_hint,
                "expires_at": expires_at.isoformat(),
            }

    async def list_invitations(self, actor: AuthenticatedUser) -> list[dict[str, Any]]:
        if actor.role != UserRole.ADMIN:
            raise AuthError("FORBIDDEN", "仅管理员可查看邀请码")
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(InvitationCode).order_by(InvitationCode.id.desc()).limit(100)
                )
            ).all()
            return [
                {
                    "id": r.id,
                    "code_hint": r.code_hint,
                    "used_by": r.used_by,
                    "is_revoked": r.is_revoked,
                    "expires_at": self._ensure_utc(r.expires_at).isoformat(),
                    "created_at": self._ensure_utc(r.created_at).isoformat(),
                }
                for r in rows
            ]

    async def cleanup_expired_sessions(self) -> int:
        now = self._clock.now_utc()
        async with self._session_factory() as session:
            res = await session.execute(delete(UserSession).where(UserSession.expires_at <= now))
            await session.commit()
            return int(res.rowcount or 0)

    async def _create_session_row(
        self, session: AsyncSession, user_id: int, user_agent: str, now: datetime
    ) -> str:
        raw_token = generate_opaque_token(32)
        sess = UserSession(
            user_id=user_id,
            token_hash=sha256_hex(raw_token),
            user_agent=(user_agent or "")[:255],
            expires_at=now + timedelta(seconds=self._settings.session_ttl_seconds),
            created_at=now,
        )
        session.add(sess)
        return raw_token

    async def _read_registration_mode(self, session: AsyncSession) -> RegistrationMode:
        row = await session.get(SystemSetting, SETTING_REGISTRATION_MODE)
        if row is None:
            return RegistrationMode.OPEN
        try:
            return RegistrationMode(str(row.value_json))
        except ValueError:
            return RegistrationMode.OPEN

    async def _read_quotas(self, session: AsyncSession) -> dict[str, int]:
        defaults = {
            "max_watch_items": self._settings.quota_max_watch_items,
            "max_groups": self._settings.quota_max_groups,
            "max_formulas": self._settings.quota_max_formulas,
            "max_alert_rules": self._settings.quota_max_alert_rules,
            "max_webhooks": self._settings.quota_max_webhooks,
        }
        row = await session.get(SystemSetting, SETTING_QUOTAS)
        if row is not None and isinstance(row.value_json, dict):
            for k in defaults:
                if k in row.value_json:
                    defaults[k] = int(row.value_json[k])
        return defaults

    @staticmethod
    async def _upsert_setting(
        session: AsyncSession, key: str, value: Any, now: datetime
    ) -> None:
        existing = await session.get(SystemSetting, key)
        if existing is None:
            session.add(SystemSetting(key=key, value_json=value, updated_at=now))
        else:
            existing.value_json = value
            existing.updated_at = now

    @staticmethod
    def _ensure_utc(dt: datetime) -> datetime:
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)

    @staticmethod
    def _to_auth_user(user: User) -> AuthenticatedUser:
        return AuthenticatedUser(
            id=user.id,
            username=user.username,
            email=user.email,
            role=UserRole(user.role),
            preferences=dict(user.preferences_json or {}),
        )
