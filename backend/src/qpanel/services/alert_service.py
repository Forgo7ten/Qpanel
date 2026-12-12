"""Three-scope alert engine (SINGLE/GROUP/ALL_WATCHED), dual-stage triggers, Batch Digest, and Outbox delivery."""

from __future__ import annotations

import ipaddress
import logging
import math
import re
from collections import defaultdict
from datetime import UTC, date, timedelta
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from qpanel.adapters.formula import FormulaCompileError
from qpanel.adapters.notifiers.channels import normalize_bark_server_url
from qpanel.adapters.notifiers.safe_client import redact_sensitive_text
from qpanel.core.clock import FLOAT_EPSILON, MARKET_TIMEZONES, MarketClock
from qpanel.core.events import EventBus
from qpanel.core.security import SecretDecryptionError, SecretVault
from qpanel.db.models import (
    AlertRule,
    AlertState,
    NotificationLog,
    Security,
    User,
    WatchGroup,
    WatchItem,
    WebhookChannel,
)
from qpanel.domain.models import (
    AdjustMode,
    AlertScope,
    AlertTriggeredEvent,
    Market,
    RearmMode,
    Timeframe,
    TriggerStage,
    UserRole,
    WebhookPreset,
    infer_price_decimals,
    parse_security_uid,
)
from qpanel.ports.notifier import (
    NotificationDeliveryError,
    NotificationEnvelope,
    NotificationSender,
)
from qpanel.services.auth_service import AuthenticatedUser, AuthService
from qpanel.services.indicator_service import IndicatorService, bars_to_eval_context
from qpanel.services.sync_service import SyncService, _same_trading_period

logger = logging.getLogger(__name__)


class AlertError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def mask_webhook_url(raw_url: str) -> str:
    text = raw_url.strip()
    if len(text) <= 24:
        return f"{text[:8]}***"
    return f"{text[:22]}...{text[-6:]}"


def mask_secret_token(raw_secret: str) -> str:
    text = raw_secret.strip()
    if not text:
        return ""
    if len(text) <= 4:
        return "***"
    if len(text) <= 8:
        return f"{text[0]}***{text[-1]}"
    return f"{text[:4]}***{text[-4:]}"


_DEDICATED_SECRET_PRESETS = frozenset(
    {WebhookPreset.TELEGRAM, WebhookPreset.PUSHPLUS, WebhookPreset.BARK}
)
_TELEGRAM_TOKEN_RE = re.compile(r"^\d+:[A-Za-z0-9_-]{20,}$")
_TELEGRAM_CHAT_ID_RE = re.compile(r"^(@[A-Za-z0-9_]{4,}|-?\d+)$")
_PUSHPLUS_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_BARK_DEVICE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{6,128}$")


def _validate_webhook_url_syntax(
    raw_url: str, *, allow_private: bool = False, allowed_cidrs_csv: str = ""
) -> str:
    cleaned = raw_url.strip()
    try:
        parsed = urlparse(cleaned)
        port = parsed.port
    except ValueError as exc:
        raise AlertError("INVALID_URL", f"Webhook URL 格式或端口有误: {exc}") from exc
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise AlertError("INVALID_URL", "Webhook URL 必须包含有效的 http/https 协议与域名")
    if parsed.username or parsed.password:
        raise AlertError("FORBIDDEN_USERINFO", "Webhook URL 不允许包含认证用户名密码段")
    if port is not None and (port <= 0 or port > 65535):
        raise AlertError("INVALID_URL", "Webhook URL 端口超出合法范围")
    if allow_private:
        return cleaned

    allowed_nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for raw_cidr in (allowed_cidrs_csv or "").split(","):
        cidr = raw_cidr.strip()
        if cidr:
            try:
                allowed_nets.append(ipaddress.ip_network(cidr, strict=False))
            except ValueError:
                continue

    host = parsed.hostname.strip("[]")
    if host.lower() in ("localhost", "localhost.localdomain"):
        if not any(ipaddress.ip_address("127.0.0.1") in net for net in allowed_nets):
            raise AlertError("SSRF_BLOCKED_PRIVATE_IP", "禁止配置指向本地回环地址的 Webhook URL")
        return cleaned
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        effective_ip = (
            ip_obj.ipv4_mapped
            if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None
            else ip_obj
        )
        if any(effective_ip in net for net in allowed_nets):
            return cleaned
        if not effective_ip.is_global:
            raise AlertError("SSRF_BLOCKED_PRIVATE_IP", "禁止配置指向本地、私网或保留网段的 Webhook URL")
    return cleaned


def _format_price_literal(val: float) -> str:
    text = f"{round(val, 4):.4f}".rstrip("0").rstrip(".")
    return text or "0"


def _safe_float_param(params: dict[str, Any], key: str, default: float) -> float:
    raw = params.get(key, default)
    if raw is None:
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise AlertError("INVALID_TEMPLATE_PARAMS", f"模板参数 {key} 必须为有效数值") from exc
    if not math.isfinite(val):
        raise AlertError("INVALID_TEMPLATE_PARAMS", f"模板参数 {key} 不能为 NaN 或无穷大")
    return val


def _safe_int_param(params: dict[str, Any], key: str, default: int) -> int:
    return int(round(_safe_float_param(params, key, float(default))))


def build_expression_from_template(template_key: str, params: dict[str, Any], custom_expr: str = "") -> str:
    key = template_key.strip().upper()
    valid_keys = {t["key"] for t in ALERT_TEMPLATES_CATALOG}
    if key not in valid_keys:
        raise AlertError("UNKNOWN_TEMPLATE", f"未知的预警模板: {template_key}")

    if custom_expr.strip():
        return custom_expr.strip()

    if key in ("PRICE_REACH_UP", "PRICE_REACH_DOWN"):
        target_price = _safe_float_param(params, "target_price", 100.0)
        if target_price <= 0 or target_price > 1_000_000:
            raise AlertError("INVALID_TARGET_PRICE", "目标价格须在 0~1000000 之间")
        p_lit = _format_price_literal(target_price)
        return f"C >= {p_lit}" if key == "PRICE_REACH_UP" else f"C <= {p_lit}"

    period = max(1, min(1000, _safe_int_param(params, "period", 120)))
    days = max(1, min(30, _safe_int_param(params, "days", 5)))
    pct = max(0.05, min(20.0, _safe_float_param(params, "pct", 1.0)))
    intra_pct = round(max(0.05, min(5.0, _safe_float_param(params, "pct", 0.35))), 2)
    yield_pct = max(0.1, min(50.0, _safe_float_param(params, "yield_pct", 4.5)))

    if key == "INTRA_UP_PULLBACK_AVGP":
        return (
            "日内上升 := SLOPE(AVGP, 15) > 0 AND COUNT(C >= AVGP, 20) >= 13; "
            f"下踩均线 := ABS(C - AVGP) / AVGP * 100 <= {intra_pct} AND C >= REF(C, 1); "
            "DIF := EMA(C, 12) - EMA(C, 26); DEA := EMA(DIF, 9); HBAR := (DIF - DEA) * 2; "
            "动能企稳 := CROSS(DIF, DEA) OR (HBAR < 0 AND HBAR > REF(HBAR, 1)) OR DIF > DEA; "
            "日内上升 AND 下踩均线 AND 动能企稳"
        )
    if key == "INTRA_DOWN_REBOUND_AVGP":
        return (
            "日内下跌 := SLOPE(AVGP, 15) < 0 AND COUNT(C <= AVGP, 20) >= 13; "
            f"顶到均线 := ABS(C - AVGP) / AVGP * 100 <= {intra_pct} AND C <= REF(C, 1); "
            "DIF := EMA(C, 12) - EMA(C, 26); DEA := EMA(DIF, 9); HBAR := (DIF - DEA) * 2; "
            "动能受阻 := CROSS(DEA, DIF) OR (HBAR > 0 AND HBAR < REF(HBAR, 1)) OR DIF < DEA; "
            "日内下跌 AND 顶到均线 AND 动能受阻"
        )
    if key == "INTRA_CROSS_UP_AVGP_MACD":
        return (
            "DIF := EMA(C, 12) - EMA(C, 26); DEA := EMA(DIF, 9); "
            "(CROSS(C, AVGP) AND DIF >= DEA) OR (C >= AVGP AND CROSS(DIF, DEA))"
        )
    if key == "INTRA_CROSS_DOWN_AVGP_MACD":
        return (
            "DIF := EMA(C, 12) - EMA(C, 26); DEA := EMA(DIF, 9); "
            "(CROSS(AVGP, C) AND DIF <= DEA) OR (C <= AVGP AND CROSS(DEA, DIF))"
        )

    if key == "PRICE_CROSS_UP_MA":
        return f"CROSS(C, MA(C, {period}))"
    if key == "PRICE_CROSS_DOWN_MA":
        return f"CROSS(MA(C, {period}), C)"
    if key == "PRICE_PROJECTED_UP_MA":
        return f"C <= MA(C, {period}) AND C >= PMA(C, {period})"
    if key == "SLOPE_ETA_UP_MA":
        return f"CROSS_ETA(C, MA(C, {period}), 5) <= {days}"
    if key == "SLOPE_ETA_DOWN_MA":
        return f"CROSS_ETA(MA(C, {period}), C, 5) <= {days}"
    if key == "TOUCH_PMA_ZONE":
        return f"ABS(C - PMA(C, {period})) / PMA(C, {period}) * 100 <= {pct}"
    if key == "MACD_GOLD_CROSS":
        return "DIF := EMA(C, 12) - EMA(C, 26); DEA := EMA(DIF, 9); CROSS(DIF, DEA)"
    if key == "MACD_DEAD_CROSS":
        return "DIF := EMA(C, 12) - EMA(C, 26); DEA := EMA(DIF, 9); CROSS(DEA, DIF)"
    if key == "MACD_GREEN_SHRINK":
        return "DIF := EMA(C, 12) - EMA(C, 26); DEA := EMA(DIF, 9); HBAR := (DIF - DEA) * 2; HBAR < 0 AND HBAR > REF(HBAR, 1)"
    if key == "MACD_RED_GROW":
        return "DIF := EMA(C, 12) - EMA(C, 26); DEA := EMA(DIF, 9); HBAR := (DIF - DEA) * 2; HBAR > 0 AND HBAR > REF(HBAR, 1)"
    if key == "BOLL_NARROW":
        return "MID := MA(C, 20); W := STD(C, 20) * 4 / MID * 100; W < REF(W, 1)"
    if key == "BOLL_EXPAND":
        return "MID := MA(C, 20); W := STD(C, 20) * 4 / MID * 100; W > REF(W, 1)"
    if key == "BOLL_BREAK_UPPER":
        return "MID := MA(C, 20); UP := MID + 2 * STD(C, 20); CROSS(C, UP)"
    if key == "BOLL_BREAK_LOWER":
        return "MID := MA(C, 20); DN := MID - 2 * STD(C, 20); CROSS(DN, C)"
    if key == "YIELD_ABOVE":
        return f"TTM_YIELD >= {yield_pct}"
    if key == "CUSTOM_FORMULA":
        return custom_expr.strip()
    raise AlertError("UNKNOWN_TEMPLATE", f"未知的预警模板: {template_key}")


ALERT_TEMPLATES_CATALOG: tuple[dict[str, Any], ...] = (
    {"key": "PRICE_REACH_UP", "label": "股价涨到目标价", "params": ["target_price"]},
    {"key": "PRICE_REACH_DOWN", "label": "股价跌到目标价", "params": ["target_price"]},
    {
        "key": "INTRA_UP_PULLBACK_AVGP",
        "label": "日内低吸：回踩分时均价线",
        "params": ["pct"],
    },
    {
        "key": "INTRA_DOWN_REBOUND_AVGP",
        "label": "日内高抛：反抽分时均价线",
        "params": ["pct"],
    },
    {
        "key": "INTRA_CROSS_UP_AVGP_MACD",
        "label": "日内转多：上穿分时均价线共振",
        "params": [],
    },
    {
        "key": "INTRA_CROSS_DOWN_AVGP_MACD",
        "label": "日内转空：跌破分时均价线共振",
        "params": [],
    },
    {"key": "PRICE_CROSS_UP_MA", "label": "股价站上均线", "params": ["period"]},
    {"key": "PRICE_CROSS_DOWN_MA", "label": "股价跌破均线", "params": ["period"]},
    {"key": "PRICE_PROJECTED_UP_MA", "label": "平开即站上均线", "params": ["period"]},
    {"key": "SLOPE_ETA_UP_MA", "label": "预计 N 期内站上均线", "params": ["period", "days"]},
    {"key": "SLOPE_ETA_DOWN_MA", "label": "预计 N 期内跌破均线", "params": ["period", "days"]},
    {"key": "TOUCH_PMA_ZONE", "label": "贴近预测均线", "params": ["period", "pct"]},
    {"key": "MACD_GOLD_CROSS", "label": "MACD 金叉", "params": []},
    {"key": "MACD_DEAD_CROSS", "label": "MACD 死叉", "params": []},
    {"key": "MACD_GREEN_SHRINK", "label": "MACD 绿柱缩短", "params": []},
    {"key": "MACD_RED_GROW", "label": "MACD 红柱放大", "params": []},
    {"key": "BOLL_NARROW", "label": "BOLL 缩口收敛", "params": []},
    {"key": "BOLL_EXPAND", "label": "BOLL 开口扩张", "params": []},
    {"key": "BOLL_BREAK_UPPER", "label": "BOLL 突破上轨", "params": []},
    {"key": "BOLL_BREAK_LOWER", "label": "BOLL 跌破下轨", "params": []},
    {"key": "YIELD_ABOVE", "label": "股息率(TTM) 达标", "params": ["yield_pct"]},
    {"key": "CUSTOM_FORMULA", "label": "自定义公式", "params": []},
)


class AlertService:
    """Manages webhook channels, 3-scope alert rules, dual-stage edge evaluation, and Batch Digest delivery."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        auth_service: AuthService,
        sync_service: SyncService,
        indicator_service: IndicatorService,
        vault: SecretVault,
        notifier: NotificationSender,
        clock: MarketClock,
        events: EventBus,
        *,
        allow_private_webhook: bool = False,
        allowed_private_cidrs_csv: str = "",
    ) -> None:
        self._session_factory = session_factory
        self._auth = auth_service
        self._sync = sync_service
        self._indicators = indicator_service
        self._vault = vault
        self._notifier = notifier
        self._clock = clock
        self._events = events
        self._allow_private_webhook = allow_private_webhook
        self._allowed_private_cidrs_csv = allowed_private_cidrs_csv
        self._min1_session_dates: dict[tuple[int, int], date] = {}

    def _clear_min1_rule_sessions(self, rule_ids: set[int] | list[int]) -> None:
        if not rule_ids or not self._min1_session_dates:
            return
        rset = set(rule_ids)
        for key in [k for k in self._min1_session_dates if k[0] in rset]:
            self._min1_session_dates.pop(key, None)

    # --- Webhook Channel Management ---
    async def list_channels(self, user_id: int) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(WebhookChannel)
                    .where(WebhookChannel.user_id == user_id)
                    .order_by(WebhookChannel.id.asc())
                )
            ).all()
            return [self._serialize_channel(r) for r in rows]

    async def save_channel(
        self,
        actor: AuthenticatedUser,
        *,
        name: str,
        preset_type: str = "FEISHU_CARD",
        url: str | None = None,
        secret: str | None = None,
        clear_secret: bool = False,
        http_method: str = "POST",
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        single_template: str = "",
        batch_template: str = "",
        is_enabled: bool = True,
        channel_id: int | None = None,
    ) -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name or len(clean_name) > 48:
            raise AlertError("INVALID_NAME", "通道名称须在 1~48 个字符之间")
        preset = WebhookPreset(preset_type.strip().upper())

        if preset in _DEDICATED_SECRET_PRESETS:
            method = "POST"
            if clear_secret:
                raise AlertError("SECRET_REQUIRED", f"{preset.value} 渠道必须保留有效密钥，不能清空密钥")
        else:
            method = http_method.upper()
            if method not in ("POST", "PUT", "GET"):
                raise AlertError("INVALID_METHOD", "仅支持 POST / PUT / GET 请求方法")

        incoming_secret = (secret or "").strip()
        if incoming_secret:
            self._validate_channel_secret(preset, incoming_secret)

        clean_headers = {str(k).strip(): str(v) for k, v in (headers or {}).items() if str(k).strip()}
        aad = f"user:{actor.id}:webhook"
        quotas = await self._auth.get_user_quotas()

        async with self._session_factory() as session:
            existing_row: WebhookChannel | None = None
            if channel_id is not None:
                existing_row = await session.scalar(
                    select(WebhookChannel).where(
                        WebhookChannel.id == channel_id, WebhookChannel.user_id == actor.id
                    )
                )
                if existing_row is None:
                    raise AlertError("NOT_FOUND", "通知通道不存在")

            orig_raw_params = dict((existing_row.params_json if existing_row else None) or {})
            orig_secret_masked = str(orig_raw_params.pop("secret_masked", ""))
            orig_preset_str = existing_row.preset_type if existing_row is not None else ""
            same_preset = existing_row is not None and orig_preset_str == preset.value
            orig_is_dedicated = orig_preset_str in {p.value for p in _DEDICATED_SECRET_PRESETS}
            compatible_webhook_family = (
                existing_row is not None
                and (not orig_is_dedicated)
                and (preset not in _DEDICATED_SECRET_PRESETS)
            )
            can_reuse_secret = same_preset or compatible_webhook_family

            if preset != WebhookPreset.CUSTOM_JSON:
                single_template = ""
                batch_template = ""

            # Resolve secret & masked summary (supporting edit-without-retyping and quick toggle)
            if clear_secret and preset not in _DEDICATED_SECRET_PRESETS:
                enc_secret = ""
                has_secret = False
                secret_masked = ""
            elif incoming_secret:
                enc_secret = self._vault.encrypt(incoming_secret, aad=aad)
                has_secret = True
                secret_masked = mask_secret_token(incoming_secret)
            elif clear_secret and preset in _DEDICATED_SECRET_PRESETS:
                raise AlertError("SECRET_REQUIRED", "该渠道类型必须配置有效凭据密钥，不支持清除密钥")
            elif existing_row is not None and can_reuse_secret and existing_row.encrypted_secret:
                enc_secret = existing_row.encrypted_secret
                has_secret = True
                if orig_secret_masked:
                    secret_masked = orig_secret_masked
                else:
                    try:
                        secret_masked = mask_secret_token(
                            self._vault.decrypt(existing_row.encrypted_secret, aad=aad)
                        )
                    except SecretDecryptionError:
                        secret_masked = "***"
            elif preset in _DEDICATED_SECRET_PRESETS:
                label_map = {
                    WebhookPreset.TELEGRAM: "Telegram Bot Token",
                    WebhookPreset.PUSHPLUS: "PushPlus Token",
                    WebhookPreset.BARK: "Bark Device Key",
                }
                raise AlertError("SECRET_REQUIRED", f"请填写有效的 {label_map[preset]}")
            else:
                enc_secret = existing_row.encrypted_secret if (existing_row and can_reuse_secret) else ""
                has_secret = bool(enc_secret)
                secret_masked = orig_secret_masked if has_secret else ""

            if params is None and same_preset:
                candidate_params = orig_raw_params
            else:
                candidate_params = {
                    k: v for k, v in (params or {}).items() if k != "secret_masked"
                }

            clean_params, derived_url, derived_masked = self._prepare_channel_target(
                preset=preset,
                raw_url=url,
                raw_params=candidate_params,
                secret_masked=secret_masked,
                existing_row=existing_row if (same_preset or compatible_webhook_family) else None,
            )

            stored_params = dict(clean_params)
            if secret_masked:
                stored_params["secret_masked"] = secret_masked

            if existing_row is not None:
                existing_row.name = clean_name
                existing_row.preset_type = preset.value
                existing_row.http_method = method
                existing_row.headers_json = clean_headers
                existing_row.params_json = stored_params
                existing_row.single_template = single_template
                existing_row.batch_template = batch_template
                existing_row.is_enabled = is_enabled
                existing_row.encrypted_secret = enc_secret
                existing_row.has_secret = has_secret
                if derived_url is not None:
                    existing_row.encrypted_url = self._vault.encrypt(derived_url, aad=aad)
                if derived_masked is not None:
                    existing_row.url_masked = derived_masked
                row = existing_row
            else:
                assert derived_url is not None and derived_masked is not None
                cnt = int(
                    (
                        await session.scalar(
                            select(func.count())
                            .select_from(WebhookChannel)
                            .where(WebhookChannel.user_id == actor.id)
                        )
                    )
                    or 0
                )
                if actor.role != UserRole.ADMIN and cnt >= quotas["max_webhooks"]:
                    raise AlertError("QUOTA_EXCEEDED", f"通知通道数已达上限（{quotas['max_webhooks']} 个）")

                row = WebhookChannel(
                    user_id=actor.id,
                    name=clean_name,
                    preset_type=preset.value,
                    http_method=method,
                    encrypted_url=self._vault.encrypt(derived_url, aad=aad),
                    url_masked=derived_masked,
                    encrypted_secret=enc_secret,
                    has_secret=has_secret,
                    headers_json=clean_headers,
                    params_json=stored_params,
                    single_template=single_template,
                    batch_template=batch_template,
                    is_enabled=is_enabled,
                    created_at=self._clock.now_utc(),
                )
                session.add(row)

            await session.commit()
            return self._serialize_channel(row)

    @staticmethod
    def _validate_channel_secret(preset: WebhookPreset, raw_secret: str) -> None:
        if preset == WebhookPreset.TELEGRAM:
            if not _TELEGRAM_TOKEN_RE.fullmatch(raw_secret):
                raise AlertError(
                    "INVALID_TELEGRAM_TOKEN",
                    "Telegram Bot Token 格式无效（应形如 123456789:ABCdef...）",
                )
        elif preset == WebhookPreset.PUSHPLUS:
            if not _PUSHPLUS_TOKEN_RE.fullmatch(raw_secret):
                raise AlertError(
                    "INVALID_PUSHPLUS_TOKEN",
                    "PushPlus Token 格式无效（需为 8~128 位字母、数字、下划线或连字符）",
                )
        elif preset == WebhookPreset.BARK:
            if "http://" in raw_secret.lower() or "https://" in raw_secret.lower() or "/" in raw_secret:
                raise AlertError(
                    "INVALID_BARK_KEY",
                    "Bark Device Key 仅需填写设备密钥本身，请勿填入完整 URL 或斜杠",
                )
            if not _BARK_DEVICE_KEY_RE.fullmatch(raw_secret):
                raise AlertError(
                    "INVALID_BARK_KEY",
                    "Bark Device Key 格式无效（需为 6~128 位字母、数字、下划线或连字符）",
                )

    def _prepare_channel_target(
        self,
        *,
        preset: WebhookPreset,
        raw_url: str | None,
        raw_params: dict[str, Any],
        secret_masked: str,
        existing_row: WebhookChannel | None,
    ) -> tuple[dict[str, Any], str | None, str | None]:
        if preset == WebhookPreset.TELEGRAM:
            chat_id = str(raw_params.get("chat_id") or "").strip()
            if not chat_id or not _TELEGRAM_CHAT_ID_RE.fullmatch(chat_id):
                raise AlertError(
                    "INVALID_TELEGRAM_CHAT_ID",
                    "Telegram Chat ID 必填，须为数字 ID（如 -1001234567890）或 @频道名",
                )
            raw_api_base = str(raw_params.get("api_base_url") or "").strip()
            api_base_url = (raw_api_base or "https://api.telegram.org").rstrip("/")
            parsed_api = urlparse(api_base_url)
            if "/bot" in (parsed_api.path or "").lower():
                raise AlertError(
                    "INVALID_TELEGRAM_API_URL",
                    "Telegram API 地址请勿包含 /bot 路径（仅填网关根地址，如 https://api.telegram.org）",
                )
            api_base_url = _validate_webhook_url_syntax(
                api_base_url,
                allow_private=self._allow_private_webhook,
                allowed_cidrs_csv=self._allowed_private_cidrs_csv,
            )

            clean_params: dict[str, Any] = {
                "chat_id": chat_id,
                "api_base_url": api_base_url,
            }
            raw_tid = raw_params.get("message_thread_id")
            if raw_tid is not None and str(raw_tid).strip() != "":
                if isinstance(raw_tid, bool):
                    raise AlertError("INVALID_TELEGRAM_THREAD_ID", "Telegram 话题 ID 必须为正整数")
                try:
                    tid = int(str(raw_tid).strip())
                except ValueError as exc:
                    raise AlertError("INVALID_TELEGRAM_THREAD_ID", "Telegram 话题 ID 必须为正整数") from exc
                if tid <= 0:
                    raise AlertError("INVALID_TELEGRAM_THREAD_ID", "Telegram 话题 ID 必须为正整数")
                clean_params["message_thread_id"] = tid

            masked = f"{api_base_url} · Chat {chat_id} · {secret_masked}"[:128]
            return clean_params, api_base_url, masked

        if preset == WebhookPreset.PUSHPLUS:
            topic = str(raw_params.get("topic") or "").strip()
            if len(topic) > 64:
                raise AlertError("INVALID_PUSHPLUS_TOPIC", "PushPlus 群组编码长度不能超过 64 个字符")
            clean_params = {"topic": topic} if topic else {}
            target_url = "https://www.pushplus.plus/send"
            topic_part = f" · Topic {topic}" if topic else ""
            masked = f"https://www.pushplus.plus{topic_part} · {secret_masked}"[:128]
            return clean_params, target_url, masked

        if preset == WebhookPreset.BARK:
            raw_server = str(raw_params.get("server_url") or "").strip()
            server_url = normalize_bark_server_url(raw_server)
            server_url = _validate_webhook_url_syntax(
                server_url,
                allow_private=self._allow_private_webhook,
                allowed_cidrs_csv=self._allowed_private_cidrs_csv,
            )
            clean_params = {"server_url": server_url}
            target_url = f"{server_url}/push"
            masked = f"{server_url} · Key {secret_masked}"[:128]
            return clean_params, target_url, masked

        clean_url = (
            _validate_webhook_url_syntax(
                raw_url,
                allow_private=self._allow_private_webhook,
                allowed_cidrs_csv=self._allowed_private_cidrs_csv,
            )
            if (raw_url and raw_url.strip())
            else None
        )
        if clean_url is None and existing_row is None:
            raise AlertError("URL_REQUIRED", "新建 Webhook 通道必须提供 URL")
        masked_url = mask_webhook_url(clean_url) if clean_url else None
        return {}, clean_url, masked_url

    async def delete_channel(self, actor: AuthenticatedUser, channel_id: int) -> None:
        async with self._session_factory() as session:
            rules = (
                await session.scalars(select(AlertRule).where(AlertRule.user_id == actor.id))
            ).all()
            for rule in rules:
                cur_cids = list(rule.channel_ids_json or [])
                if any(str(x).lower() == "all" for x in cur_cids):
                    continue
                if channel_id in cur_cids:
                    rule.channel_ids_json = [cid for cid in cur_cids if cid != channel_id]
            await session.execute(
                delete(WebhookChannel).where(
                    WebhookChannel.id == channel_id, WebhookChannel.user_id == actor.id
                )
            )
            await session.commit()

    async def send_test_notification(self, actor: AuthenticatedUser, channel_id: int) -> dict[str, Any]:
        async with self._session_factory() as session:
            row = await session.scalar(
                select(WebhookChannel).where(
                    WebhookChannel.id == channel_id, WebhookChannel.user_id == actor.id
                )
            )
            if row is None:
                raise AlertError("NOT_FOUND", "通知通道不存在")
            try:
                cfg = self._decrypt_channel_config(row)
            except SecretDecryptionError as exc:
                raise AlertError("SECRET_DECRYPT_FAILED", "通道密钥解密失败，请重新编辑填写 Webhook URL 与密钥") from exc

        now_sh = self._clock.market_now(Market.SH).strftime("%Y-%m-%d %H:%M:%S")
        envelope = NotificationEnvelope(
            stage="TEST",
            is_batch_digest=False,
            title="QPanel 通知通道连通性测试",
            summary_text="**SH.600519 贵州茅台** · 现价 `1680.00` (+1.25%)\n触发测试规则：日线站上 MA120（前复权）",
            items=(
                {
                    "security_uid": "SH.600519",
                    "name": "贵州茅台",
                    "price": 1680.0,
                    "rule_name": "测试规则：站上 MA120",
                    "detail": "日线 · qfq",
                    "direction": "up",
                },
            ),
            triggered_at_iso=now_sh,
        )
        try:
            await self._notifier.send(cfg, envelope)
        except NotificationDeliveryError as exc:
            raise AlertError(exc.code, exc.message) from exc
        return {"ok": True, "message": "测试通知发送成功"}

    # --- Alert Rules CRUD & Batch Operations ---
    async def list_rules(
        self, user_id: int, *, security_uid: str | None = None
    ) -> list[dict[str, Any]]:
        norm_uid: str | None = None
        if security_uid:
            try:
                _, _, norm_uid = parse_security_uid(security_uid)
            except ValueError:
                return []

        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(AlertRule, Security, WatchGroup)
                    .outerjoin(Security, Security.id == AlertRule.security_id)
                    .outerjoin(WatchGroup, WatchGroup.id == AlertRule.group_id)
                    .where(AlertRule.user_id == user_id)
                    .order_by(AlertRule.id.desc())
                )
            ).all()

            is_watched = False
            target_group_ids: set[int] = set()
            if norm_uid:
                w_row = await session.scalar(
                    select(WatchItem)
                    .join(Security, Security.id == WatchItem.security_id)
                    .where(WatchItem.user_id == user_id, Security.security_uid == norm_uid)
                )
                if w_row is not None:
                    is_watched = True
                    target_group_ids = set(w_row.group_ids_json or [])

            out: list[dict[str, Any]] = []
            for rule, sec, grp in rows:
                if norm_uid:
                    excluded = set(rule.excluded_uids_json or [])
                    if norm_uid in excluded:
                        continue
                    if rule.scope_type == AlertScope.SINGLE.value and (
                        sec is None or sec.security_uid != norm_uid
                    ):
                        continue
                    if rule.scope_type == AlertScope.GROUP.value and (
                        not is_watched or rule.group_id not in target_group_ids
                    ):
                        continue
                    if rule.scope_type == AlertScope.ALL_WATCHED.value and not is_watched:
                        continue

                out.append(
                    {
                        "id": rule.id,
                        "name": rule.name,
                        "scope_type": rule.scope_type,
                        "security_uid": sec.security_uid if sec else None,
                        "security_name": sec.name if sec else None,
                        "group_id": rule.group_id,
                        "group_name": grp.name if grp else None,
                        "excluded_uids": list(rule.excluded_uids_json or []),
                        "template_key": rule.template_key,
                        "template_params": dict(rule.template_params_json or {}),
                        "condition_expr": rule.condition_expr,
                        "timeframe": rule.timeframe,
                        "adjust_mode": rule.adjust_mode,
                        "trigger_stage": rule.trigger_stage,
                        "rearm_mode": rule.rearm_mode,
                        "channel_ids": list(rule.channel_ids_json or []),
                        "is_enabled": rule.is_enabled,
                        "created_at": rule.created_at.isoformat(),
                    }
                )
            return out

    async def save_rule(
        self,
        actor: AuthenticatedUser,
        *,
        name: str,
        scope_type: str = "SINGLE",
        security_uid: str | None = None,
        group_id: int | None = None,
        excluded_uids: list[str] | None = None,
        template_key: str = "PRICE_CROSS_UP_MA",
        template_params: dict[str, Any] | None = None,
        condition_expr: str = "",
        timeframe: str = "1d",
        adjust_mode: str = "qfq",
        trigger_stage: str = "BOTH",
        rearm_mode: str = "EDGE",
        channel_ids: list[int | str] | None = None,
        is_enabled: bool = True,
        rule_id: int | None = None,
    ) -> dict[str, Any]:
        scope = AlertScope(scope_type.upper())
        tf = Timeframe(timeframe)
        adj = AdjustMode.NONE if tf == Timeframe.MIN1 else AdjustMode(adjust_mode)
        stage = TriggerStage.INTRADAY if tf == Timeframe.MIN1 else TriggerStage(trigger_stage.upper())
        rearm = RearmMode(rearm_mode.upper())

        normalized_excluded: list[str] = []
        if scope != AlertScope.SINGLE and excluded_uids:
            for raw_ex in excluded_uids:
                token = str(raw_ex).strip()
                if not token:
                    continue
                try:
                    _, _, ex_uid = parse_security_uid(token)
                except ValueError as exc:
                    raise AlertError("INVALID_EXCLUDED_SYMBOL", f"排除列表包含无效证券代码: {token}") from exc
                if ex_uid not in normalized_excluded:
                    normalized_excluded.append(ex_uid)

        built_expr = build_expression_from_template(
            template_key, template_params or {}, custom_expr=condition_expr
        )
        try:
            self._indicators.formula_engine.compile(built_expr)
        except FormulaCompileError as exc:
            raise AlertError("FORMULA_ERROR", f"预警公式校验失败: {exc}") from exc

        sec_id: int | None = None
        if scope == AlertScope.SINGLE:
            if not security_uid:
                raise AlertError("SECURITY_REQUIRED", "单股预警规则必须指定证券代码")
            meta = await self._sync.get_or_register_security(security_uid)
            await self._sync.bootstrap_security_if_empty(meta.security_uid)
            async with self._session_factory() as s_tmp:
                sec_row = await s_tmp.scalar(
                    select(Security).where(Security.security_uid == meta.security_uid)
                )
                assert sec_row is not None
                sec_id = sec_row.id

        quotas = await self._auth.get_user_quotas()
        async with self._session_factory() as session:
            if scope == AlertScope.GROUP:
                if group_id is None:
                    raise AlertError("GROUP_REQUIRED", "分组预警规则必须指定目标分组")
                grp = await session.scalar(
                    select(WatchGroup).where(WatchGroup.id == group_id, WatchGroup.user_id == actor.id)
                )
                if grp is None:
                    raise AlertError("GROUP_NOT_FOUND", "指定分组不存在")

            valid_cids = set(
                (
                    await session.scalars(
                        select(WebhookChannel.id).where(WebhookChannel.user_id == actor.id)
                    )
                ).all()
            )
            clean_cids: list[int | str]
            if channel_ids is None:
                clean_cids = ["all"]
            elif any(str(c).strip().lower() == "all" for c in channel_ids):
                clean_cids = ["all"]
            else:
                parsed_ints: list[int] = []
                for c in channel_ids:
                    try:
                        iv = int(c)
                    except (TypeError, ValueError) as exc:
                        raise AlertError("INVALID_CHANNEL_ID", f"无效的通知通道 ID: {c}") from exc
                    if iv in valid_cids and iv not in parsed_ints:
                        parsed_ints.append(iv)
                if channel_ids and not parsed_ints:
                    raise AlertError("CHANNEL_NOT_FOUND", "指定的 Webhook 通知通道不存在")
                clean_cids = parsed_ints

            norm_tpl_key = template_key.strip().upper()
            tpl_label = next(
                (t["label"] for t in ALERT_TEMPLATES_CATALOG if t["key"] == norm_tpl_key),
                norm_tpl_key,
            )
            tf_cn = {"1m": "当日分时", "1d": "日线", "1w": "周线", "1M": "月线"}.get(
                tf.value, tf.value
            )
            clean_name = name.strip() or f"{tpl_label} · {tf_cn}"
            if rule_id is not None:
                row = await session.scalar(
                    select(AlertRule).where(AlertRule.id == rule_id, AlertRule.user_id == actor.id)
                )
                if row is None:
                    raise AlertError("NOT_FOUND", "预警规则不存在")
                reenabled = (not row.is_enabled) and is_enabled
                condition_changed = (
                    row.condition_expr != built_expr
                    or row.timeframe != tf.value
                    or row.adjust_mode != adj.value
                    or row.scope_type != scope.value
                    or row.security_id != sec_id
                    or row.group_id != (group_id if scope == AlertScope.GROUP else None)
                    or row.rearm_mode != rearm.value
                )
                row.name = clean_name[:96]
                row.scope_type = scope.value
                row.security_id = sec_id
                row.group_id = group_id if scope == AlertScope.GROUP else None
                row.excluded_uids_json = normalized_excluded
                row.template_key = norm_tpl_key
                row.template_params_json = template_params or {}
                row.condition_expr = built_expr
                row.timeframe = tf.value
                row.adjust_mode = adj.value
                row.trigger_stage = stage.value
                row.rearm_mode = rearm.value
                row.channel_ids_json = clean_cids
                row.is_enabled = is_enabled
                if condition_changed or (reenabled and rearm == RearmMode.ONCE):
                    await session.execute(delete(AlertState).where(AlertState.rule_id == row.id))
                    self._clear_min1_rule_sessions([row.id])
            else:
                cnt = int(
                    (
                        await session.scalar(
                            select(func.count())
                            .select_from(AlertRule)
                            .where(AlertRule.user_id == actor.id)
                        )
                    )
                    or 0
                )
                if actor.role != UserRole.ADMIN and cnt >= quotas["max_alert_rules"]:
                    raise AlertError("QUOTA_EXCEEDED", f"预警规则数已达上限（{quotas['max_alert_rules']} 条）")

                row = AlertRule(
                    user_id=actor.id,
                    name=clean_name[:96],
                    scope_type=scope.value,
                    security_id=sec_id,
                    group_id=group_id if scope == AlertScope.GROUP else None,
                    excluded_uids_json=normalized_excluded,
                    template_key=norm_tpl_key,
                    template_params_json=template_params or {},
                    condition_expr=built_expr,
                    timeframe=tf.value,
                    adjust_mode=adj.value,
                    trigger_stage=stage.value,
                    rearm_mode=rearm.value,
                    channel_ids_json=clean_cids,
                    is_enabled=is_enabled,
                    created_at=self._clock.now_utc(),
                )
                session.add(row)

            await session.commit()
            rid = row.id

        rules = await self.list_rules(actor.id)
        return next(r for r in rules if r["id"] == rid)

    async def batch_manage_rules(
        self,
        actor: AuthenticatedUser,
        *,
        action: str,  # "enable" | "disable" | "delete"
        rule_ids: list[int] | None = None,
        group_id: int | None = None,
    ) -> int:
        act = action.lower()
        if act not in ("enable", "disable", "delete"):
            raise AlertError("INVALID_ACTION", "不支持的批量操作类型")

        async with self._session_factory() as session:
            stmt = select(AlertRule).where(AlertRule.user_id == actor.id)
            if rule_ids:
                stmt = stmt.where(AlertRule.id.in_([int(x) for x in rule_ids]))
            elif group_id is not None:
                stmt = stmt.where(
                    AlertRule.scope_type == AlertScope.GROUP.value,
                    AlertRule.group_id == group_id,
                )
            else:
                return 0

            rows = (await session.scalars(stmt)).all()
            if act == "delete":
                deleted_ids = [r.id for r in rows]
                for r in rows:
                    await session.delete(r)
                self._clear_min1_rule_sessions(deleted_ids)
            else:
                flag = act == "enable"
                reenabled_once_ids: list[int] = []
                for r in rows:
                    if flag and not r.is_enabled and r.rearm_mode == RearmMode.ONCE.value:
                        reenabled_once_ids.append(r.id)
                    r.is_enabled = flag
                if reenabled_once_ids:
                    await session.execute(
                        delete(AlertState).where(AlertState.rule_id.in_(reenabled_once_ids))
                    )
                    self._clear_min1_rule_sessions(reenabled_once_ids)
            await session.commit()
            return len(rows)

    async def get_all_monitored_security_uids(self) -> set[str]:
        """Deduplicated active security_uids currently in active users' `watch_items` tracking lists."""
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(func.distinct(Security.security_uid))
                    .join(WatchItem, WatchItem.security_id == Security.id)
                    .join(User, User.id == WatchItem.user_id)
                    .where(
                        Security.is_active.is_(True),
                        User.is_active.is_(True),
                    )
                )
            ).all()
            return set(rows)

    # --- Dual-Stage Evaluation & Smart Batch Digest Delivery ---
    async def evaluate_stage(self, stage: TriggerStage) -> int:
        """Evaluate all enabled rules matching `INTRADAY` or `CLOSE`, build Batch Digests (>=3), and dispatch."""
        if stage not in (TriggerStage.INTRADAY, TriggerStage.CLOSE):
            raise ValueError("Evaluation stage must be INTRADAY or CLOSE")

        today_sh = self._clock.market_today(Market.SH)
        now_utc = self._clock.now_utc()
        now_sh_dt = self._clock.market_now(Market.SH)
        now_sh_hhmm = now_sh_dt.strftime("%H:%M")

        if self._min1_session_dates:
            for k, dt_val in list(self._min1_session_dates.items()):
                if dt_val != today_sh:
                    self._min1_session_dates.pop(k, None)

        async with self._session_factory() as session:
            rules = (
                await session.scalars(
                    select(AlertRule)
                    .join(User, User.id == AlertRule.user_id)
                    .where(
                        AlertRule.is_enabled.is_(True),
                        User.is_active.is_(True),
                        AlertRule.trigger_stage.in_([stage.value, TriggerStage.BOTH.value]),
                    )
                )
            ).all()
            if not rules:
                return 0

            active_user_ids = list({r.user_id for r in rules})
            active_rule_ids = [r.id for r in rules]

            all_watch = (
                await session.execute(
                    select(WatchItem, Security)
                    .join(Security, Security.id == WatchItem.security_id)
                    .join(User, User.id == WatchItem.user_id)
                    .where(
                        WatchItem.user_id.in_(active_user_ids),
                        User.is_active.is_(True),
                        Security.is_active.is_(True),
                    )
                )
            ).all()
            watch_by_user: dict[int, list[tuple[WatchItem, Security]]] = defaultdict(list)
            sec_by_id: dict[int, Security] = {}
            for wi, sec in all_watch:
                watch_by_user[wi.user_id].append((wi, sec))
                sec_by_id[sec.id] = sec

            if not sec_by_id:
                return 0

            existing_states = {
                (st.rule_id, st.security_id): st
                for st in (
                    await session.scalars(
                        select(AlertState).where(AlertState.rule_id.in_(active_rule_ids))
                    )
                ).all()
            }
            channels_by_user: dict[int, list[WebhookChannel]] = defaultdict(list)
            for ch in (
                await session.scalars(
                    select(WebhookChannel).where(
                        WebhookChannel.user_id.in_(active_user_ids),
                        WebhookChannel.is_enabled.is_(True),
                    )
                )
            ).all():
                channels_by_user[ch.user_id].append(ch)

        # Batch preload required K-lines & dividends across all active rule targets,
        # strictly separating 1m fenshi targets (`min1_target_uids`) from DB K-line targets (`db_target_uids`).
        is_intraday = stage == TriggerStage.INTRADAY
        rule_plans: list[tuple[AlertRule, Any, Timeframe, AdjustMode, list[Security]]] = []
        db_target_uids: set[str] = set()
        min1_target_uids: set[str] = set()
        db_needed_specs: set[tuple[Timeframe, AdjustMode]] = {
            (Timeframe.DAY, AdjustMode.NONE),
            (Timeframe.DAY, AdjustMode.QFQ),
        }
        db_max_limit = 130
        min1_max_limit = 240

        for rule in rules:
            targets = self._resolve_rule_targets(
                rule, watch_by_user.get(rule.user_id, []), sec_by_id
            )
            if not targets:
                continue
            try:
                compiled = self._indicators.formula_engine.compile(rule.condition_expr)
            except FormulaCompileError:
                continue
            tf = Timeframe(rule.timeframe)
            if stage == TriggerStage.CLOSE and tf == Timeframe.MIN1:
                continue
            adj = AdjustMode.NONE if tf == Timeframe.MIN1 else AdjustMode(rule.adjust_mode)
            if tf == Timeframe.MIN1:
                min1_max_limit = max(min1_max_limit, 240, compiled.required_lookback + 10)
                if is_intraday and now_sh_hhmm >= "09:30":
                    for sec in targets:
                        min1_target_uids.add(sec.security_uid)
                        db_target_uids.add(sec.security_uid)
            else:
                db_needed_specs.add((tf, adj))
                db_max_limit = max(db_max_limit, 130, compiled.required_lookback + 10)
                for sec in targets:
                    db_target_uids.add(sec.security_uid)
            rule_plans.append((rule, compiled, tf, adj, targets))

        if not rule_plans:
            return 0

        all_target_uids = list(db_target_uids | min1_target_uids)
        quotes_by_uid = await self._sync.get_cached_quotes_batch(all_target_uids)
        bars_cache = (
            await self._sync.load_bars_batch_with_intraday(
                list(db_target_uids),
                db_needed_specs,
                limit=db_max_limit,
                include_intraday=is_intraday,
            )
            if db_target_uids
            else {}
        )
        if min1_target_uids and is_intraday and now_sh_hhmm >= "09:30":
            eligible_min1_uids = [
                u
                for u in min1_target_uids
                if (q := quotes_by_uid.get(u)) is not None
                and not q.is_suspended
                and q.trade_date == today_sh
            ]
            if eligible_min1_uids:
                min1_map = await self._sync.load_today_minutes_batch(
                    eligible_min1_uids, limit=min1_max_limit
                )
                for u, pts in min1_map.items():
                    bars_cache[(u, Timeframe.MIN1, AdjustMode.NONE)] = pts[-min1_max_limit:]

        divs_by_uid = await self._sync.get_dividends_batch(all_target_uids)

        hits_by_user: dict[int, list[dict[str, Any]]] = defaultdict(list)
        state_updates: list[tuple[int, int, bool, bool]] = []
        once_rules_to_disable: set[int] = set()
        sh_tz = MARKET_TIMEZONES[Market.SH]

        for rule, compiled, tf, adj, targets in rule_plans:
            # Continuous 1m fenshi series starts at 09:30; never evaluate 1m rules during 09:25~09:29 auction
            if tf == Timeframe.MIN1 and now_sh_hhmm < "09:30":
                continue
            rule_limit = max(240 if tf == Timeframe.MIN1 else 130, compiled.required_lookback + 10)
            for sec in targets:
                uid = sec.security_uid
                quote = quotes_by_uid.get(uid)
                # For INTRADAY stage, strictly require a fresh non-suspended quote for today_sh
                if is_intraday and (
                    quote is None or quote.is_suspended or quote.trade_date != today_sh
                ):
                    continue

                full_bars = bars_cache.get((uid, tf, adj), [])
                bars = full_bars[-rule_limit:]
                if len(bars) < 2:
                    continue
                if tf == Timeframe.MIN1 and bars[-1].bar_date != today_sh:
                    continue

                # For CLOSE stage, strictly require that today's official bar was archived in DB
                if not is_intraday:
                    day_check = bars_cache.get((uid, Timeframe.DAY, adj), [])
                    if not day_check or day_check[-1].bar_date != today_sh:
                        continue
                    if not _same_trading_period(bars[-1].bar_date, today_sh, tf):
                        continue

                none_1d = bars_cache.get((uid, Timeframe.DAY, AdjustMode.NONE), [])[-rule_limit:]
                if is_intraday and quote is not None and not quote.is_suspended:
                    real_price = quote.price
                elif none_1d:
                    real_price = none_1d[-1].close
                else:
                    real_price = bars[-1].close

                ctx = bars_to_eval_context(
                    bars,
                    dividend_events=divs_by_uid.get(uid, []),
                    unadjusted_bars=none_1d,
                    latest_unadjusted_price=real_price,
                )
                try:
                    outputs = self._indicators.formula_engine.evaluate(compiled, ctx)
                except (FormulaCompileError, ValueError):
                    continue

                last_out_arr = list(outputs.values())[-1]
                curr_val = last_out_arr[-1]
                # Preserve 3-valued NaN only while warmup lookback is not yet reached;
                # once warmup is satisfied, NaN (e.g. CROSS_ETA non-converging) represents False.
                if curr_val != curr_val:
                    if ctx.length < compiled.required_lookback:
                        continue
                    curr_satisfied = False
                else:
                    curr_satisfied = bool(abs(float(curr_val)) > FLOAT_EPSILON)

                prev_state = existing_states.get((rule.id, sec.id))
                is_min1_cross_day_first_scan = False
                if stage == TriggerStage.INTRADAY:
                    prior_sat = prev_state.last_intraday_satisfied if prev_state is not None else None
                    last_notif_dt = prev_state.last_intraday_notified_date if prev_state is not None else None
                    # 1m fenshi resets to a brand-new intraday session each trading day; never let yesterday's state suppress today
                    if tf == Timeframe.MIN1:
                        session_key = (rule.id, sec.id)
                        if last_notif_dt == today_sh:
                            self._min1_session_dates[session_key] = today_sh
                        elif self._min1_session_dates.get(session_key) != today_sh:
                            st_upd = getattr(prev_state, "updated_at", None) if prev_state is not None else None
                            st_dt = (
                                (
                                    st_upd.replace(tzinfo=UTC)
                                    if st_upd.tzinfo is None
                                    else st_upd
                                )
                                .astimezone(sh_tz)
                                .date()
                                if st_upd is not None
                                else None
                            )
                            if prev_state is not None and st_dt != today_sh:
                                prior_sat = None
                                is_min1_cross_day_first_scan = True
                            self._min1_session_dates[session_key] = today_sh
                else:
                    prior_sat = prev_state.last_close_satisfied if prev_state is not None else None
                    last_notif_dt = prev_state.last_close_notified_date if prev_state is not None else None

                rearm = RearmMode(rule.rearm_mode)
                should_notify = False
                if last_notif_dt != today_sh:
                    if rearm == RearmMode.EDGE:
                        prev_bar_val = last_out_arr[-2]
                        if prev_bar_val == prev_bar_val:
                            prev_sat_known = True
                            prev_bar_sat = bool(abs(float(prev_bar_val)) > FLOAT_EPSILON)
                        elif ctx.length - 1 >= compiled.required_lookback:
                            prev_sat_known = True
                            prev_bar_sat = False
                        else:
                            prev_sat_known = False
                            prev_bar_sat = False
                        if prior_sat is not None:
                            effective_prior = prior_sat
                        elif prev_sat_known:
                            effective_prior = prev_bar_sat
                        else:
                            # Warmup just reached exact Nth bar today: establish baseline without edge spike
                            effective_prior = curr_satisfied
                        should_notify = curr_satisfied and (not effective_prior)
                    elif rearm == RearmMode.ONCE:
                        if stage == TriggerStage.INTRADAY and last_notif_dt is not None:
                            once_rules_to_disable.add(rule.id)
                            should_notify = False
                        else:
                            should_notify = curr_satisfied
                            if should_notify and (
                                rule.trigger_stage != TriggerStage.BOTH.value
                                or stage == TriggerStage.CLOSE
                            ):
                                once_rules_to_disable.add(rule.id)
                    elif rearm == RearmMode.DAILY:
                        should_notify = curr_satisfied

                # If BOTH + ONCE already triggered intraday, close evaluation completes the one-shot lifecycle
                if (
                    rearm == RearmMode.ONCE
                    and rule.trigger_stage == TriggerStage.BOTH.value
                    and stage == TriggerStage.CLOSE
                    and prev_state is not None
                    and prev_state.last_intraday_notified_date is not None
                ):
                    once_rules_to_disable.add(rule.id)

                if stage == TriggerStage.INTRADAY:
                    needs_state_write = (
                        prev_state is None
                        or prev_state.last_intraday_satisfied is None
                        or prev_state.last_intraday_satisfied != curr_satisfied
                        or should_notify
                        or is_min1_cross_day_first_scan
                    )
                else:
                    needs_state_write = (
                        prev_state is None
                        or prev_state.last_close_satisfied is None
                        or prev_state.last_close_satisfied != curr_satisfied
                        or should_notify
                    )
                if needs_state_write:
                    state_updates.append((rule.id, sec.id, curr_satisfied, should_notify))
                if should_notify:
                    direction = "down" if "DOWN" in rule.template_key or "DEAD" in rule.template_key or "LOWER" in rule.template_key else "up"
                    p_dec = infer_price_decimals(sec.asset_type, none_1d, quote)
                    tf_label = {"1m": "当日分时", "1d": "日线", "1w": "周线", "1M": "月线"}.get(
                        tf.value, tf.value
                    )
                    detail_str = (
                        f"{tf_label} · 均价 {float(bars[-1].avg_price):.{p_dec}f}"
                        if (tf == Timeframe.MIN1 and bars[-1].avg_price is not None)
                        else f"{tf_label} · {adj.value.upper()}"
                    )
                    hits_by_user[rule.user_id].append(
                        {
                            "rule_id": rule.id,
                            "rule_name": rule.name,
                            "channel_ids": list(rule.channel_ids_json or []),
                            "security_uid": uid,
                            "name": sec.name,
                            "price": float(real_price),
                            "price_decimals": p_dec,
                            "detail": detail_str,
                            "direction": direction,
                        }
                    )

        if not state_updates and not once_rules_to_disable and not hits_by_user:
            return 0

        pending_log_ids: list[int] = []
        now_sh_str = self._clock.market_now(Market.SH).strftime("%Y-%m-%d %H:%M:%S")

        async with self._session_factory() as session:
            if state_updates:
                rule_ids_for_state = list({r_id for r_id, _s_id, _sat, _notif in state_updates})
                st_rows = (
                    await session.scalars(
                        select(AlertState).where(AlertState.rule_id.in_(rule_ids_for_state))
                    )
                ).all()
                st_map = {(st.rule_id, st.security_id): st for st in st_rows}
                for r_id, s_id, sat, notified in state_updates:
                    st_row = st_map.get((r_id, s_id))
                    if st_row is None:
                        st_row = AlertState(rule_id=r_id, security_id=s_id)
                        session.add(st_row)
                        st_map[(r_id, s_id)] = st_row
                    st_row.updated_at = self._clock.now_utc()
                    if stage == TriggerStage.INTRADAY:
                        st_row.last_intraday_satisfied = sat
                        if notified:
                            st_row.last_intraday_notified_date = today_sh
                    else:
                        st_row.last_close_satisfied = sat
                        if notified:
                            st_row.last_close_notified_date = today_sh

            for r_id in once_rules_to_disable:
                r_obj = await session.get(AlertRule, r_id)
                if r_obj is not None:
                    r_obj.is_enabled = False

            for user_id, user_hits in hits_by_user.items():
                user_channels = channels_by_user.get(user_id, [])
                by_ch_id = {c.id: c for c in user_channels}

                # `channel_ids == ["all"]` broadcasts to all enabled channels;
                # `channel_ids == [id...]` routes strictly to those channels (if disabled/deleted -> `[]` -> in-app log only).
                routed: dict[int | None, list[dict[str, Any]]] = defaultdict(list)
                for h in user_hits:
                    raw_cids = h["channel_ids"]
                    if any(str(x).lower() == "all" for x in raw_cids):
                        target_cids = [c.id for c in user_channels]
                    else:
                        target_cids = [int(cid) for cid in raw_cids if str(cid).isdigit() and int(cid) in by_ch_id]
                    if not target_cids:
                        routed[None].append(h)
                    else:
                        for cid in target_cids:
                            routed[cid].append(h)

                for cid, ch_hits in routed.items():
                    ch_obj = by_ch_id.get(cid) if cid is not None else None
                    if len(ch_hits) >= 3:
                        lines = [
                            f"- **{it['security_uid']} {it['name']}** · 现价 `{it['price']:.{it.get('price_decimals', 2)}f}` · {it['rule_name']} ({it['detail']})"
                            for it in ch_hits
                        ]
                        log_row = NotificationLog(
                            user_id=user_id,
                            channel_id=cid,
                            channel_name=ch_obj.name if ch_obj else "站内通知中心",
                            stage=stage.value,
                            is_batch_digest=True,
                            item_count=len(ch_hits),
                            title=f"批量触发 {len(ch_hits)} 项监控预警"[:160],
                            summary_text="\n".join(lines),
                            matched_items_json=ch_hits,
                            status="PENDING" if cid is not None else "SENT",
                            created_at=now_utc,
                            sent_at=now_utc if cid is None else None,
                        )
                        session.add(log_row)
                        await session.flush()
                        if cid is not None:
                            pending_log_ids.append(log_row.id)
                    else:
                        for it in ch_hits:
                            raw_title = f"{it['name']} ({it['security_uid']}) 触发：{it['rule_name']}"
                            log_row = NotificationLog(
                                user_id=user_id,
                                channel_id=cid,
                                channel_name=ch_obj.name if ch_obj else "站内通知中心",
                                stage=stage.value,
                                is_batch_digest=False,
                                item_count=1,
                                title=raw_title[:160],
                                summary_text=f"**{it['security_uid']} {it['name']}**\n最新价格：`{it['price']:.{it.get('price_decimals', 2)}f}`\n命中规则：{it['rule_name']}（{it['detail']}）",
                                matched_items_json=[it],
                                status="PENDING" if cid is not None else "SENT",
                                created_at=now_utc,
                                sent_at=now_utc if cid is None else None,
                            )
                            session.add(log_row)
                            await session.flush()
                            if cid is not None:
                                pending_log_ids.append(log_row.id)

            await session.commit()

        for log_id in pending_log_ids:
            await self.deliver_log_by_id(log_id, triggered_at_iso=now_sh_str)

        for user_id, user_hits in hits_by_user.items():
            await self._events.publish(
                AlertTriggeredEvent(user_id=user_id, stage=stage, items=tuple(user_hits))
            )

        return sum(len(v) for v in hits_by_user.values())

    async def deliver_log_by_id(self, log_id: int, *, triggered_at_iso: str | None = None) -> bool:
        sh_tz = MARKET_TIMEZONES[Market.SH]
        async with self._session_factory() as session:
            log_row = await session.get(NotificationLog, log_id)
            if log_row is None or log_row.status == "SENT" or log_row.channel_id is None:
                return False
            ch_row = await session.get(WebhookChannel, log_row.channel_id)
            if ch_row is None or not ch_row.is_enabled:
                log_row.status = "FAILED"
                log_row.error_code = "CHANNEL_DISABLED_OR_REMOVED"
                await session.commit()
                return False

            try:
                cfg = self._decrypt_channel_config(ch_row)
            except SecretDecryptionError:
                log_row.status = "FAILED"
                log_row.error_code = "SECRET_DECRYPT_FAILED"
                log_row.next_retry_at = None
                await session.commit()
                return False

            created_dt = (
                log_row.created_at.replace(tzinfo=UTC)
                if log_row.created_at.tzinfo is None
                else log_row.created_at
            )
            orig_ts = triggered_at_iso or created_dt.astimezone(sh_tz).strftime("%Y-%m-%d %H:%M:%S")
            envelope = NotificationEnvelope(
                stage=log_row.stage,
                is_batch_digest=log_row.is_batch_digest,
                title=log_row.title,
                summary_text=log_row.summary_text,
                items=tuple(log_row.matched_items_json or []),
                triggered_at_iso=orig_ts,
            )

        now = self._clock.now_utc()
        try:
            await self._notifier.send(cfg, envelope)
            async with self._session_factory() as session:
                row = await session.get(NotificationLog, log_id)
                if row is not None:
                    row.status = "SENT"
                    row.sent_at = now
                    row.error_code = ""
                    await session.commit()
            return True
        except NotificationDeliveryError as exc:
            err_code, retryable = exc.code, exc.retryable
        except Exception as exc:
            safe_err = redact_sensitive_text(str(exc), secret=str(cfg.get("secret", "")))
            logger.warning("Unexpected webhook delivery error for log %d: %s", log_id, safe_err)
            err_code, retryable = "DELIVERY_EXCEPTION", False

        backoff_seconds = (30, 120, 600)
        async with self._session_factory() as session:
            row = await session.get(NotificationLog, log_id)
            if row is not None:
                row.retry_count += 1
                row.error_code = err_code[:64]
                if retryable and row.retry_count <= len(backoff_seconds):
                    delay = backoff_seconds[row.retry_count - 1]
                    row.status = "PENDING"
                    row.next_retry_at = now + timedelta(seconds=delay)
                else:
                    row.status = "FAILED"
                    row.next_retry_at = None
                await session.commit()
        return False

    async def retry_pending_notifications(self) -> int:
        now = self._clock.now_utc()
        cutoff = now - timedelta(minutes=60)
        async with self._session_factory() as session:
            # Converge any stale PENDING notifications older than 60m into FAILED
            await session.execute(
                update(NotificationLog)
                .where(NotificationLog.status == "PENDING", NotificationLog.created_at < cutoff)
                .values(status="FAILED", error_code="RETRY_EXPIRED", next_retry_at=None)
            )
            await session.commit()

            ids = (
                await session.scalars(
                    select(NotificationLog.id).where(
                        NotificationLog.status == "PENDING",
                        NotificationLog.created_at >= cutoff,
                    )
                )
            ).all()
        sent = 0
        for lid in ids:
            async with self._session_factory() as session:
                row = await session.get(NotificationLog, lid)
                if row is None:
                    continue
                if row.next_retry_at is not None:
                    nr = row.next_retry_at.replace(tzinfo=UTC) if row.next_retry_at.tzinfo is None else row.next_retry_at
                    if nr > now:
                        continue
            if await self.deliver_log_by_id(lid):
                sent += 1
        return sent

    async def list_notification_logs(self, user_id: int, limit: int = 80) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(NotificationLog)
                    .where(NotificationLog.user_id == user_id)
                    .order_by(NotificationLog.id.desc())
                    .limit(min(200, max(1, limit)))
                )
            ).all()
            return [
                {
                    "id": r.id,
                    "channel_name": r.channel_name,
                    "stage": r.stage,
                    "is_batch_digest": r.is_batch_digest,
                    "item_count": r.item_count,
                    "title": r.title,
                    "summary_text": r.summary_text,
                    "status": r.status,
                    "retry_count": r.retry_count,
                    "error_code": r.error_code,
                    "created_at": r.created_at.isoformat(),
                    "sent_at": r.sent_at.isoformat() if r.sent_at else None,
                }
                for r in rows
            ]

    async def cleanup_old_logs(self, keep_days: int = 90) -> int:
        cutoff = self._clock.now_utc() - timedelta(days=keep_days)
        async with self._session_factory() as session:
            res = await session.execute(
                delete(NotificationLog).where(NotificationLog.created_at < cutoff)
            )
            await session.commit()
            return int(res.rowcount or 0)

    @staticmethod
    def _resolve_rule_targets(
        rule: AlertRule,
        user_watch: list[tuple[WatchItem, Security]],
        sec_by_id: dict[int, Security],
    ) -> list[Security]:
        _ = sec_by_id
        excluded = set(rule.excluded_uids_json or [])
        if rule.scope_type == AlertScope.SINGLE.value:
            if rule.security_id is None:
                return []
            return [
                sec
                for wi, sec in user_watch
                if wi.security_id == rule.security_id
                and sec.is_active
                and sec.security_uid not in excluded
            ]
        if rule.scope_type == AlertScope.GROUP.value:
            return [
                sec
                for wi, sec in user_watch
                if sec.is_active
                and rule.group_id in (wi.group_ids_json or [])
                and sec.security_uid not in excluded
            ]
        return [
            sec
            for _wi, sec in user_watch
            if sec.is_active and sec.security_uid not in excluded
        ]

    def _decrypt_channel_config(self, row: WebhookChannel) -> dict[str, Any]:
        aad = f"user:{row.user_id}:webhook"
        clean_params = {
            k: v for k, v in dict(row.params_json or {}).items() if k != "secret_masked"
        }
        return {
            "url": self._vault.decrypt(row.encrypted_url, aad=aad),
            "secret": self._vault.decrypt(row.encrypted_secret, aad=aad) if row.encrypted_secret else "",
            "preset_type": row.preset_type,
            "http_method": row.http_method,
            "headers": dict(row.headers_json or {}),
            "params": clean_params,
            "single_template": row.single_template,
            "batch_template": row.batch_template,
        }

    @staticmethod
    def _serialize_channel(r: WebhookChannel) -> dict[str, Any]:
        raw_params = dict(r.params_json or {})
        secret_masked = str(raw_params.pop("secret_masked", ""))
        return {
            "id": r.id,
            "name": r.name,
            "preset_type": r.preset_type,
            "http_method": r.http_method,
            "url_masked": r.url_masked,
            "has_secret": r.has_secret,
            "secret_masked": secret_masked,
            "params": raw_params,
            "headers": dict(r.headers_json or {}),
            "single_template": r.single_template,
            "batch_template": r.batch_template,
            "is_enabled": r.is_enabled,
        }
