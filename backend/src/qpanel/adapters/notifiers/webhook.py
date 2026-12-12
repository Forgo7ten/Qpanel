"""SSRF-protected Universal Webhook sender with native Feishu Interactive Card & HMAC-SHA256 signing."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import socket
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from qpanel.domain.models import WebhookPreset
from qpanel.ports.notifier import NotificationDeliveryError, NotificationEnvelope


def _is_forbidden_ip(
    ip_str: str, allowed_networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network]
) -> bool:
    ip = ipaddress.ip_address(ip_str)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    for net in allowed_networks:
        if ip in net:
            return False
    # `not ip.is_global` blocks loopback, RFC1918 LAN, RFC6598 CGNAT (100.64.0.0/10 / Aliyun IMDS),
    # link-local (169.254.169.254), multicast, unspecified, and reserved blocks in one check.
    return not ip.is_global


async def validate_webhook_url_ssrf(
    url: str,
    *,
    allow_private: bool = False,
    allowed_cidrs_csv: str = "",
    require_https: bool = False,
) -> list[str]:
    """Resolve target hostname and block loopback, private LAN/Docker, CGNAT, and cloud metadata IPs."""
    try:
        parsed = urlparse(url.strip())
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise NotificationDeliveryError(
            "INVALID_URL", f"Webhook URL 格式或端口非法: {exc}", retryable=False
        ) from exc

    if parsed.scheme not in ("https", "http"):
        raise NotificationDeliveryError(
            "INVALID_SCHEME", "Webhook URL 仅支持 http 或 https 协议", retryable=False
        )
    if require_https and parsed.scheme != "https":
        raise NotificationDeliveryError(
            "HTTPS_REQUIRED", "生产环境要求 Webhook URL 使用 https 协议", retryable=False
        )
    if parsed.username or parsed.password:
        raise NotificationDeliveryError(
            "FORBIDDEN_USERINFO", "Webhook URL 不允许包含认证用户名密码段", retryable=False
        )
    host = parsed.hostname
    if not host:
        raise NotificationDeliveryError("INVALID_HOST", "Webhook URL 缺少有效主机名", retryable=False)

    if allow_private:
        return []

    allowed_nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for raw_cidr in (allowed_cidrs_csv or "").split(","):
        cidr = raw_cidr.strip()
        if cidr:
            try:
                allowed_nets.append(ipaddress.ip_network(cidr, strict=False))
            except ValueError:
                continue

    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise NotificationDeliveryError("DNS_RESOLUTION_FAILED", f"无法解析域名 {host}", retryable=True) from exc

    if not infos:
        raise NotificationDeliveryError("DNS_EMPTY", f"域名 {host} 无有效解析记录", retryable=True)

    resolved_ips: list[str] = []
    for info in infos:
        ip_str = info[4][0]
        if _is_forbidden_ip(ip_str, allowed_nets):
            raise NotificationDeliveryError(
                "SSRF_BLOCKED_PRIVATE_IP",
                f"安全策略已拦截指向内网/回环/保留地址的 Webhook 请求 ({ip_str})",
                retryable=False,
            )
        if ip_str not in resolved_ips:
            resolved_ips.append(ip_str)
    return resolved_ips


def compute_feishu_hmac_sign(timestamp: int, secret: str) -> str:
    """Official Feishu custom bot signature: base64(HMAC-SHA256(key=f'{timestamp}\\n{secret}', msg=b''))."""
    string_to_sign = f"{timestamp}\n{secret}".encode()
    digest = hmac.new(string_to_sign, b"", digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def render_template_vars(template_str: str, variables: dict[str, Any]) -> str:
    import re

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
    stage_tag = {
        "INTRADAY": "盘中实时预警",
        "CLOSE": "收盘正式确认",
        "TEST": "通道连通性测试",
    }.get(envelope.stage, envelope.stage)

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
        chosen_tpl = batch_template if (envelope.is_batch_digest and batch_template.strip()) else single_template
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

    # Feishu signing metadata if secret is configured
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


class UniversalWebhookSender:
    """Delivers notifications to Feishu or arbitrary Webhooks with SSRF defense & bounded response reads."""

    def __init__(
        self,
        *,
        allow_private_webhook: bool = False,
        allowed_private_cidrs_csv: str = "",
        require_https: bool = False,
        timeout_sec: float = 5.0,
        max_response_bytes: int = 4096,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._allow_private = allow_private_webhook
        self._allowed_cidrs = allowed_private_cidrs_csv
        self._require_https = require_https
        self._timeout = timeout_sec
        self._max_bytes = max_response_bytes
        self._transport = transport

    async def send(self, channel_config: dict[str, Any], envelope: NotificationEnvelope) -> None:
        url = str(channel_config["url"]).strip()
        await validate_webhook_url_ssrf(
            url,
            allow_private=self._allow_private,
            allowed_cidrs_csv=self._allowed_cidrs,
            require_https=self._require_https,
        )

        payload = build_webhook_payload(
            str(channel_config.get("preset_type", "FEISHU_CARD")),
            envelope,
            secret=str(channel_config.get("secret", "")),
            single_template=str(channel_config.get("single_template", "")),
            batch_template=str(channel_config.get("batch_template", "")),
        )
        method = str(channel_config.get("http_method", "POST")).upper()
        headers = {"Content-Type": "application/json; charset=utf-8"}
        forbidden_headers = {"host", "content-length", "transfer-encoding"}
        extra_headers = channel_config.get("headers") or {}
        if isinstance(extra_headers, dict):
            for k, v in extra_headers.items():
                if k and v is not None and str(k).strip().lower() not in forbidden_headers:
                    headers[str(k)] = str(v)

        try:
            async with httpx.AsyncClient(
                follow_redirects=False,
                trust_env=False,
                timeout=self._timeout,
                transport=self._transport,
            ) as client:
                req_kwargs: dict[str, Any] = {"headers": headers}
                if method != "GET":
                    req_kwargs["json"] = payload
                async with client.stream(method, url, **req_kwargs) as resp:
                    body_chunks: list[bytes] = []
                    read_len = 0
                    async for chunk in resp.aiter_bytes():
                        take = chunk[: max(0, self._max_bytes - read_len)]
                        body_chunks.append(take)
                        read_len += len(take)
                        if read_len >= self._max_bytes:
                            break
                    status = resp.status_code
                    body_text = b"".join(body_chunks).decode("utf-8", errors="ignore")
        except httpx.TimeoutException as exc:
            raise NotificationDeliveryError("WEBHOOK_TIMEOUT", "Webhook 请求超时", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise NotificationDeliveryError("WEBHOOK_NETWORK_ERROR", "Webhook 网络连接异常", retryable=True) from exc

        if status == 429 or status >= 500:
            raise NotificationDeliveryError(f"HTTP_{status}", f"上游返回临时错误 HTTP {status}", retryable=True)
        if status >= 300:
            raise NotificationDeliveryError(f"HTTP_{status}", f"Webhook 请求被拒绝 HTTP {status}", retryable=False)

        # Feishu returns HTTP 200 on signature error with {"code": 19021}; Bark returns {"code": 200} on success;
        # WeCom/DingTalk return {"errcode": 310000} on error.
        if body_text.strip().startswith("{"):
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
