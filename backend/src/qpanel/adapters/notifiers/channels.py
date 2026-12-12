"""Built-in notification channel plugins and registry (Feishu, Telegram, PushPlus, Bark, Webhook)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import re
import time
from typing import Any

from qpanel.domain.models import WebhookPreset
from qpanel.ports.notifier import (
    NotificationChannelPlugin,
    NotificationDeliveryError,
    NotificationEnvelope,
    PreparedWebhookRequest,
    WebhookHttpResponse,
)

from .safe_client import redact_sensitive_text

STAGE_LABELS: dict[str, str] = {
    "INTRADAY": "盘中实时预警",
    "CLOSE": "收盘正式确认",
    "TEST": "通道连通性测试",
}

TELEGRAM_HTML_WATERMARK = 3800
BARK_BODY_WATERMARK = 1200
PUSHPLUS_CONTENT_MAX_BYTES = 16000


def _esc_html(val: Any) -> str:
    return html.escape(str(val), quote=False)


def _format_item_price(item: dict[str, Any]) -> str:
    raw_p = item.get("price", "--")
    if isinstance(raw_p, (int, float)):
        dec = int(item.get("price_decimals", 2))
        return f"{float(raw_p):.{max(2, min(4, dec))}f}"
    return str(raw_p)


def normalize_bark_server_url(raw_url: str | None) -> str:
    """Normalize Bark server base URL by stripping trailing `/` and trailing `/push`."""
    cleaned = (raw_url or "").strip() or "https://api.day.app"
    cleaned = cleaned.rstrip("/")
    while cleaned.lower().endswith("/push"):
        cleaned = cleaned[:-5].rstrip("/")
    return cleaned or "https://api.day.app"


def strip_markdown_to_plain_text(text: str) -> str:
    """Strip Markdown bold/code markers (`**`, `` ` ``) for plain-text push channels like Bark."""
    cleaned = text.replace("**", "").replace("`", "")
    lines = [re.sub(r"^\s*-\s+", "• ", ln) for ln in cleaned.splitlines()]
    return "\n".join(lines).strip()


def compute_feishu_hmac_sign(timestamp: int, secret: str) -> str:
    """Official Feishu custom bot signature: base64(HMAC-SHA256(key=f'{timestamp}\\n{secret}', msg=b''))."""
    string_to_sign = f"{timestamp}\n{secret}".encode()
    digest = hmac.new(string_to_sign, b"", digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def render_template_vars(template_str: str, variables: dict[str, Any]) -> str:
    def _repl(match: re.Match[str]) -> str:
        k = match.group(1)
        if k not in variables:
            return match.group(0)
        return json.dumps(str(variables[k]), ensure_ascii=False)[1:-1]

    return re.sub(r"\{\{(\w+)\}\}", _repl, template_str)


def build_webhook_payload(
    preset_type: str,
    envelope: NotificationEnvelope,
    *,
    secret: str = "",
    single_template: str = "",
    batch_template: str = "",
) -> dict[str, Any]:
    """Build JSON payload for Feishu (`FEISHU_CARD`/`FEISHU_TEXT`) and Generic (`MARKDOWN`/`CUSTOM_JSON`)."""
    stage_tag = STAGE_LABELS.get(envelope.stage, envelope.stage)
    first = envelope.items[0] if envelope.items else {}
    vars_map = {
        "title": envelope.title,
        "stage_label": stage_tag,
        "count": len(envelope.items),
        "summary": envelope.summary_text,
        "symbol": first.get("security_uid", ""),
        "name": first.get("name", ""),
        "price": first.get("price", "--"),
        "rule_name": first.get("rule_name", ""),
        "detail": first.get("detail", ""),
        "triggered_at": envelope.triggered_at_iso,
    }

    preset = preset_type.upper()
    if preset == WebhookPreset.CUSTOM_JSON.value:
        chosen_tpl = (
            batch_template if (envelope.is_batch_digest and batch_template.strip()) else single_template
        )
        if chosen_tpl.strip():
            rendered = render_template_vars(chosen_tpl, vars_map)
            try:
                payload = json.loads(rendered)
                if isinstance(payload, dict):
                    return payload
            except json.JSONDecodeError as exc:
                raise NotificationDeliveryError(
                    "INVALID_TEMPLATE_JSON", "自定义 Webhook JSON 模板语法错误", retryable=False
                ) from exc
        return {
            "event": "qpanel.alert",
            "stage": envelope.stage,
            "stage_label": stage_tag,
            "is_batch_digest": envelope.is_batch_digest,
            "title": envelope.title,
            "summary": envelope.summary_text,
            "items": list(envelope.items),
            "triggered_at": envelope.triggered_at_iso,
        }

    if preset == WebhookPreset.MARKDOWN.value:
        return {
            "msgtype": "markdown",
            "markdown": {
                "title": envelope.title,
                "text": f"### {envelope.title}\n\n{envelope.summary_text}\n\n> 时间：{envelope.triggered_at_iso}",
            },
        }

    sign_fields: dict[str, str] = {}
    if secret:
        ts = int(time.time())
        sign_fields = {"timestamp": str(ts), "sign": compute_feishu_hmac_sign(ts, secret)}

    if preset == WebhookPreset.FEISHU_TEXT.value:
        return {
            **sign_fields,
            "msg_type": "text",
            "content": {"text": f"{envelope.title}\n{envelope.summary_text}\n时间：{envelope.triggered_at_iso}"},
        }

    # Default: FEISHU_CARD (Interactive Colored Card)
    header_color = "blue" if envelope.stage == "TEST" else ("orange" if envelope.is_batch_digest else "red")
    if not envelope.is_batch_digest and first.get("direction") == "down":
        header_color = "green"

    return {
        **sign_fields,
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": header_color,
                "title": {"tag": "plain_text", "content": f"[{stage_tag}] {envelope.title}"},
            },
            "elements": [
                {"tag": "markdown", "content": envelope.summary_text},
                {
                    "tag": "note",
                    "elements": [
                        {"tag": "plain_text", "content": f"QPanel 监控引擎 · {envelope.triggered_at_iso}"}
                    ],
                },
            ],
        },
    }


def _verify_standard_webhook_response(response: WebhookHttpResponse) -> None:
    status = response.status_code
    if status == 429 or status >= 500:
        raise NotificationDeliveryError(f"HTTP_{status}", f"上游返回临时错误 HTTP {status}", retryable=True)
    if status >= 300:
        raise NotificationDeliveryError(f"HTTP_{status}", f"Webhook 请求被拒绝 HTTP {status}", retryable=False)

    body_text = response.body_text.strip()
    if body_text.startswith("{"):
        try:
            parsed_json = json.loads(body_text)
            if isinstance(parsed_json, dict):
                code_val = parsed_json.get("code")
                if code_val not in (None, 0, 200, "0", "200", "ok", "OK"):
                    raise NotificationDeliveryError(
                        f"UPSTREAM_CODE_{code_val}",
                        f"接收端返回业务错误 code={code_val}",
                        retryable=False,
                    )
                errcode_val = parsed_json.get("errcode")
                if errcode_val not in (None, 0, "0"):
                    raise NotificationDeliveryError(
                        f"UPSTREAM_ERRCODE_{errcode_val}",
                        f"接收端返回业务错误 errcode={errcode_val}",
                        retryable=False,
                    )
        except json.JSONDecodeError:
            pass


def _extract_headers(channel_config: dict[str, Any]) -> dict[str, str]:
    extra = channel_config.get("headers") or {}
    if not isinstance(extra, dict):
        return {}
    return {str(k): str(v) for k, v in extra.items() if k and v is not None}


class FeishuChannelPlugin:
    preset_types: tuple[str, ...] = (
        WebhookPreset.FEISHU_CARD.value,
        WebhookPreset.FEISHU_TEXT.value,
    )

    def build_request(
        self, channel_config: dict[str, Any], envelope: NotificationEnvelope
    ) -> PreparedWebhookRequest:
        url = str(channel_config.get("url", "")).strip()
        method = str(channel_config.get("http_method", "POST")).upper()
        payload = build_webhook_payload(
            str(channel_config.get("preset_type", WebhookPreset.FEISHU_CARD.value)),
            envelope,
            secret=str(channel_config.get("secret", "")),
        )
        return PreparedWebhookRequest(
            url=url,
            method=method,
            headers=_extract_headers(channel_config),
            json_body=payload if method != "GET" else None,
        )

    def verify_response(self, response: WebhookHttpResponse) -> None:
        _verify_standard_webhook_response(response)


class GenericWebhookChannelPlugin:
    preset_types: tuple[str, ...] = (
        WebhookPreset.MARKDOWN.value,
        WebhookPreset.CUSTOM_JSON.value,
    )

    def build_request(
        self, channel_config: dict[str, Any], envelope: NotificationEnvelope
    ) -> PreparedWebhookRequest:
        url = str(channel_config.get("url", "")).strip()
        method = str(channel_config.get("http_method", "POST")).upper()
        payload = build_webhook_payload(
            str(channel_config.get("preset_type", WebhookPreset.MARKDOWN.value)),
            envelope,
            secret=str(channel_config.get("secret", "")),
            single_template=str(channel_config.get("single_template", "")),
            batch_template=str(channel_config.get("batch_template", "")),
        )
        return PreparedWebhookRequest(
            url=url,
            method=method,
            headers=_extract_headers(channel_config),
            json_body=payload if method != "GET" else None,
        )

    def verify_response(self, response: WebhookHttpResponse) -> None:
        _verify_standard_webhook_response(response)


def build_telegram_html_message(
    envelope: NotificationEnvelope, *, watermark: int = TELEGRAM_HTML_WATERMARK
) -> str:
    """Render structured Telegram HTML (`&`, `<`, `>` escaped) with line-level truncation at 3800 chars."""
    stage_tag = STAGE_LABELS.get(envelope.stage, envelope.stage)
    header = f"<b>[{_esc_html(stage_tag)}] {_esc_html(envelope.title)}</b>"
    footer = f"时间：{_esc_html(envelope.triggered_at_iso)}"

    candidate_lines: list[str] = []
    if envelope.items:
        if envelope.is_batch_digest or len(envelope.items) >= 3:
            for it in envelope.items:
                uid = _esc_html(it.get("security_uid", ""))
                name = _esc_html(it.get("name", ""))
                p_str = _esc_html(_format_item_price(it))
                rule_name = _esc_html(it.get("rule_name", ""))
                detail = _esc_html(it.get("detail", ""))
                candidate_lines.append(
                    f"• <b>{uid} {name}</b> · 现价 <code>{p_str}</code> · {rule_name} ({detail})"
                )
        else:
            for idx, it in enumerate(envelope.items):
                if idx > 0:
                    candidate_lines.append("")
                uid = _esc_html(it.get("security_uid", ""))
                name = _esc_html(it.get("name", ""))
                p_str = _esc_html(_format_item_price(it))
                rule_name = _esc_html(it.get("rule_name", ""))
                detail = _esc_html(it.get("detail", ""))
                candidate_lines.append(f"标的：<b>{uid} {name}</b>")
                candidate_lines.append(f"现价：<code>{p_str}</code>")
                candidate_lines.append(f"规则：{rule_name}（{detail}）")
    else:
        raw_summary = strip_markdown_to_plain_text(envelope.summary_text)
        for raw_ln in raw_summary.splitlines():
            candidate_lines.append(_esc_html(raw_ln))

    lines: list[str] = [header, ""]
    current_len = len(header) + 2
    included_body_lines = 0
    truncated = False

    for ln in candidate_lines:
        projected = current_len + len(ln) + 1
        if projected > watermark:
            if included_body_lines == 0:
                raw_fallback = strip_markdown_to_plain_text(envelope.summary_text or envelope.title)[:500]
                safe_chunk = _esc_html(raw_fallback) + "…"
                lines.append(safe_chunk)
                current_len += len(safe_chunk) + 1
            truncated = True
            break
        lines.append(ln)
        current_len = projected
        included_body_lines += 1

    if truncated:
        if envelope.items and (envelope.is_batch_digest or len(envelope.items) >= 3):
            omitted = max(1, len(envelope.items) - included_body_lines)
            lines.append(f"<i>… 共 {len(envelope.items)} 项，其余 {omitted} 项已省略</i>")
        else:
            lines.append("<i>… 内容过长，后续已省略</i>")

    lines.append("")
    lines.append(footer)
    return "\n".join(lines)


class TelegramChannelPlugin:
    preset_types: tuple[str, ...] = (WebhookPreset.TELEGRAM.value,)

    def build_request(
        self, channel_config: dict[str, Any], envelope: NotificationEnvelope
    ) -> PreparedWebhookRequest:
        secret = str(channel_config.get("secret", "")).strip()
        if not secret:
            raise NotificationDeliveryError(
                "MISSING_TELEGRAM_TOKEN", "Telegram 通道缺少 Bot Token", retryable=False
            )
        params = channel_config.get("params") or {}
        chat_id = str(params.get("chat_id", "")).strip()
        if not chat_id:
            raise NotificationDeliveryError(
                "MISSING_TELEGRAM_CHAT_ID", "Telegram 通道缺少 Chat ID", retryable=False
            )

        base_url = str(
            params.get("api_base_url") or channel_config.get("url") or "https://api.telegram.org"
        ).strip().rstrip("/")
        request_url = f"{base_url}/bot{secret}/sendMessage"

        html_text = build_telegram_html_message(envelope)
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": html_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        raw_thread_id = params.get("message_thread_id")
        if raw_thread_id is not None and str(raw_thread_id).strip() != "":
            try:
                tid = int(raw_thread_id)
                if tid > 0:
                    payload["message_thread_id"] = tid
            except (TypeError, ValueError):
                pass

        return PreparedWebhookRequest(
            url=request_url,
            method="POST",
            headers=_extract_headers(channel_config),
            json_body=payload,
        )

    def verify_response(self, response: WebhookHttpResponse) -> None:
        status = response.status_code
        if status == 429 or status >= 500:
            raise NotificationDeliveryError(
                f"HTTP_{status}", f"Telegram 服务临时错误 HTTP {status}", retryable=True
            )

        parsed: Any = None
        if response.body_text.strip():
            try:
                parsed = json.loads(response.body_text)
            except json.JSONDecodeError:
                parsed = None

        if 200 <= status < 300:
            if isinstance(parsed, dict) and parsed.get("ok") is True:
                return
            # Telegram echoes the full sent Message + entities in HTTP 200 JSON (> 8KB for batch digests),
            # which is capped at 4096B by SafeWebhookClient; accept valid `"ok": true` JSON prefix when truncated.
            if (
                parsed is None
                and response.truncated
                and re.match(r'^\s*\{\s*"ok"\s*:\s*true\s*,', response.body_text)
            ):
                return

        desc = ""
        if isinstance(parsed, dict) and parsed.get("description"):
            desc = redact_sensitive_text(str(parsed["description"]).strip())
        detail_msg = f"Telegram 推送失败: {desc}" if desc else f"Telegram 推送被拒绝 (HTTP {status})"
        raise NotificationDeliveryError("TELEGRAM_API_ERROR", detail_msg, retryable=False)


def _build_pushplus_markdown(envelope: NotificationEnvelope) -> str:
    stage_tag = STAGE_LABELS.get(envelope.stage, envelope.stage)
    header = f"### [{stage_tag}] {envelope.title}"
    footer = f"> 时间：{envelope.triggered_at_iso}"
    lines = [header, ""]
    used_bytes = len(header.encode("utf-8")) + len(footer.encode("utf-8")) + 16
    truncated = False

    for ln in envelope.summary_text.splitlines():
        ln_bytes = len(ln.encode("utf-8")) + 1
        if used_bytes + ln_bytes > PUSHPLUS_CONTENT_MAX_BYTES:
            truncated = True
            break
        lines.append(ln)
        used_bytes += ln_bytes

    if truncated:
        lines.append("\n*… 命中项较多，部分内容已省略*")
    lines.append("")
    lines.append(footer)
    return "\n".join(lines)


class PushPlusChannelPlugin:
    preset_types: tuple[str, ...] = (WebhookPreset.PUSHPLUS.value,)

    def build_request(
        self, channel_config: dict[str, Any], envelope: NotificationEnvelope
    ) -> PreparedWebhookRequest:
        secret = str(channel_config.get("secret", "")).strip()
        if not secret:
            raise NotificationDeliveryError(
                "MISSING_PUSHPLUS_TOKEN", "PushPlus 通道缺少 Token", retryable=False
            )
        params = channel_config.get("params") or {}
        url = str(channel_config.get("url") or "https://www.pushplus.plus/send").strip()
        if not url:
            url = "https://www.pushplus.plus/send"

        stage_tag = STAGE_LABELS.get(envelope.stage, envelope.stage)
        title = f"[{stage_tag}] {envelope.title}"[:100]
        payload: dict[str, Any] = {
            "token": secret,
            "title": title,
            "content": _build_pushplus_markdown(envelope),
            "template": "markdown",
        }
        topic = str(params.get("topic", "")).strip()
        if topic:
            payload["topic"] = topic

        return PreparedWebhookRequest(
            url=url,
            method="POST",
            headers=_extract_headers(channel_config),
            json_body=payload,
        )

    def verify_response(self, response: WebhookHttpResponse) -> None:
        status = response.status_code
        if status == 429 or status >= 500:
            raise NotificationDeliveryError(
                f"HTTP_{status}", f"PushPlus 服务临时错误 HTTP {status}", retryable=True
            )
        if status < 200 or status >= 300:
            raise NotificationDeliveryError(
                f"HTTP_{status}", f"PushPlus 请求被拒绝 HTTP {status}", retryable=False
            )

        try:
            parsed = json.loads(response.body_text)
        except json.JSONDecodeError:
            raise NotificationDeliveryError(
                "PUSHPLUS_INVALID_RESPONSE", "PushPlus 返回非 JSON 响应", retryable=False
            ) from None

        if not isinstance(parsed, dict):
            raise NotificationDeliveryError(
                "PUSHPLUS_INVALID_RESPONSE", "PushPlus 响应结构异常", retryable=False
            )

        code_val = parsed.get("code")
        if code_val in (200, "200"):
            return

        msg_val = redact_sensitive_text(str(parsed.get("msg") or "").strip())
        if code_val in (500, "500"):
            raise NotificationDeliveryError(
                "PUSHPLUS_CODE_500",
                f"PushPlus 服务端临时繁忙{f': {msg_val}' if msg_val else ''}",
                retryable=True,
            )
        raise NotificationDeliveryError(
            f"PUSHPLUS_CODE_{code_val}",
            f"PushPlus 推送失败 (code={code_val}){f': {msg_val}' if msg_val else ''}",
            retryable=False,
        )


def build_bark_plain_body(
    envelope: NotificationEnvelope, *, watermark: int = BARK_BODY_WATERMARK
) -> str:
    """Clean Markdown markers and truncate whole lines at 1200 chars to stay within APNs 4KB limit."""
    plain = strip_markdown_to_plain_text(envelope.summary_text)
    lines: list[str] = []
    current_len = 0
    truncated = False

    for ln in plain.splitlines():
        if current_len + len(ln) + 1 > watermark:
            if not lines:
                lines.append(ln[: max(100, watermark - 60)] + "…")
            truncated = True
            break
        lines.append(ln)
        current_len += len(ln) + 1

    if truncated:
        if envelope.items and len(envelope.items) >= 3:
            lines.append(f"… 共 {len(envelope.items)} 项，其余已省略")
        else:
            lines.append("… 内容过长已省略")

    lines.append(f"时间：{envelope.triggered_at_iso}")
    return "\n".join(lines)


class BarkChannelPlugin:
    preset_types: tuple[str, ...] = (WebhookPreset.BARK.value,)

    def build_request(
        self, channel_config: dict[str, Any], envelope: NotificationEnvelope
    ) -> PreparedWebhookRequest:
        secret = str(channel_config.get("secret", "")).strip()
        if not secret:
            raise NotificationDeliveryError(
                "MISSING_BARK_KEY", "Bark 通道缺少 Device Key", retryable=False
            )
        params = channel_config.get("params") or {}
        raw_server = str(params.get("server_url") or channel_config.get("url") or "https://api.day.app")
        base_server = normalize_bark_server_url(raw_server)
        request_url = f"{base_server}/push"

        stage_tag = STAGE_LABELS.get(envelope.stage, envelope.stage)
        payload: dict[str, Any] = {
            "device_key": secret,
            "title": f"[{stage_tag}] {envelope.title}",
            "body": build_bark_plain_body(envelope),
            "group": "QPanel",
        }
        return PreparedWebhookRequest(
            url=request_url,
            method="POST",
            headers=_extract_headers(channel_config),
            json_body=payload,
        )

    def verify_response(self, response: WebhookHttpResponse) -> None:
        status = response.status_code
        if status == 429 or status >= 500:
            raise NotificationDeliveryError(
                f"HTTP_{status}", f"Bark 服务临时错误 HTTP {status}", retryable=True
            )
        if status < 200 or status >= 300:
            raise NotificationDeliveryError(
                f"HTTP_{status}", f"Bark 请求被拒绝 HTTP {status}", retryable=False
            )

        try:
            parsed = json.loads(response.body_text)
        except json.JSONDecodeError:
            raise NotificationDeliveryError(
                "BARK_INVALID_RESPONSE", "Bark 返回非 JSON 响应", retryable=False
            ) from None

        if isinstance(parsed, dict) and parsed.get("code") in (200, "200"):
            return

        code_val = parsed.get("code") if isinstance(parsed, dict) else "UNKNOWN"
        msg_val = (
            redact_sensitive_text(str(parsed.get("message") or "").strip())
            if isinstance(parsed, dict)
            else ""
        )
        raise NotificationDeliveryError(
            f"BARK_CODE_{code_val}",
            f"Bark 推送失败 (code={code_val}){f': {msg_val}' if msg_val else ''}",
            retryable=False,
        )


class NotificationChannelRegistry:
    """Pluggable registry mapping `WebhookPreset` identifiers to `NotificationChannelPlugin` instances."""

    def __init__(self) -> None:
        self._plugins: dict[str, NotificationChannelPlugin] = {}

    def register(self, plugin: NotificationChannelPlugin) -> None:
        for preset in plugin.preset_types:
            self._plugins[preset.upper()] = plugin

    def get(self, preset_type: str) -> NotificationChannelPlugin:
        key = (preset_type or "").strip().upper()
        plugin = self._plugins.get(key)
        if plugin is None:
            raise NotificationDeliveryError(
                "UNSUPPORTED_CHANNEL_PRESET",
                f"不支持的通知渠道类型: {preset_type}",
                retryable=False,
            )
        return plugin


def build_default_channel_registry() -> NotificationChannelRegistry:
    registry = NotificationChannelRegistry()
    registry.register(FeishuChannelPlugin())
    registry.register(GenericWebhookChannelPlugin())
    registry.register(TelegramChannelPlugin())
    registry.register(PushPlusChannelPlugin())
    registry.register(BarkChannelPlugin())
    return registry
