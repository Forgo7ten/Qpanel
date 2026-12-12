"""Unified SSRF-hardened HTTP client for all external notification channels."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from typing import Any
from urllib.parse import urlparse

import httpx

from qpanel.ports.notifier import (
    NotificationDeliveryError,
    PreparedWebhookRequest,
    WebhookHttpResponse,
)

FORBIDDEN_HEADERS = frozenset({"host", "content-length", "transfer-encoding"})
_BOT_TOKEN_PATTERN = re.compile(r"(?:bot)?\d{5,}:[A-Za-z0-9_-]{15,}")
_URL_PATTERN = re.compile(r"https?://\S+")


def redact_sensitive_text(text: str, *, secret: str = "") -> str:
    """Scrub Telegram bot tokens, explicit channel secrets, and full URLs from error texts."""
    if not text:
        return ""
    cleaned = text
    if secret:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = _BOT_TOKEN_PATTERN.sub("[REDACTED_TOKEN]", cleaned)
    cleaned = _URL_PATTERN.sub("[REDACTED_URL]", cleaned)
    return cleaned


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
    """Resolve target hostname and block loopback, private LAN/Docker, CGNAT, and cloud metadata IPs.

    Security invariant: never echo the full URL (which may contain `/bot<token>/sendMessage`) in errors.
    """
    try:
        parsed = urlparse(url.strip())
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise NotificationDeliveryError(
            "INVALID_URL", "通知目标 URL 格式或端口非法", retryable=False
        ) from None

    if parsed.scheme not in ("https", "http"):
        raise NotificationDeliveryError(
            "INVALID_SCHEME", "通知目标 URL 仅支持 http 或 https 协议", retryable=False
        )
    if require_https and parsed.scheme != "https":
        raise NotificationDeliveryError(
            "HTTPS_REQUIRED", "生产环境要求通知目标 URL 使用 https 协议", retryable=False
        )
    if parsed.username or parsed.password:
        raise NotificationDeliveryError(
            "FORBIDDEN_USERINFO", "通知目标 URL 不允许包含认证用户名密码段", retryable=False
        )
    host = parsed.hostname
    if not host:
        raise NotificationDeliveryError("INVALID_HOST", "通知目标 URL 缺少有效主机名", retryable=False)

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
    except socket.gaierror:
        raise NotificationDeliveryError(
            "DNS_RESOLUTION_FAILED", f"无法解析域名 {host}", retryable=True
        ) from None

    if not infos:
        raise NotificationDeliveryError("DNS_EMPTY", f"域名 {host} 无有效解析记录", retryable=True)

    resolved_ips: list[str] = []
    for info in infos:
        ip_str = info[4][0]
        if _is_forbidden_ip(ip_str, allowed_nets):
            raise NotificationDeliveryError(
                "SSRF_BLOCKED_PRIVATE_IP",
                f"安全策略已拦截指向内网/回环/保留地址的请求 ({ip_str})",
                retryable=False,
            )
        if ip_str not in resolved_ips:
            resolved_ips.append(ip_str)
    return resolved_ips


class SafeWebhookClient:
    """Executes outbound notification HTTP requests with live DNS SSRF checks and token-safe errors."""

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

    async def execute(self, request: PreparedWebhookRequest) -> WebhookHttpResponse:
        target_url = request.url.strip()
        await validate_webhook_url_ssrf(
            target_url,
            allow_private=self._allow_private,
            allowed_cidrs_csv=self._allowed_cidrs,
            require_https=self._require_https,
        )

        safe_host = urlparse(target_url).hostname or "upstream"
        method = (request.method or "POST").upper()
        headers = {"Content-Type": "application/json; charset=utf-8"}
        for k, v in (request.headers or {}).items():
            if k and v is not None and str(k).strip().lower() not in FORBIDDEN_HEADERS:
                headers[str(k).strip()] = str(v)

        try:
            async with httpx.AsyncClient(
                follow_redirects=False,
                trust_env=False,
                timeout=self._timeout,
                transport=self._transport,
            ) as client:
                req_kwargs: dict[str, Any] = {"headers": headers}
                if method != "GET" and request.json_body is not None:
                    req_kwargs["json"] = request.json_body
                async with client.stream(method, target_url, **req_kwargs) as resp:
                    body_chunks: list[bytes] = []
                    read_len = 0
                    truncated = False
                    async for chunk in resp.aiter_bytes():
                        if not chunk:
                            continue
                        if read_len >= self._max_bytes:
                            truncated = True
                            break
                        remaining = self._max_bytes - read_len
                        if len(chunk) > remaining:
                            body_chunks.append(chunk[:remaining])
                            read_len += remaining
                            truncated = True
                            break
                        body_chunks.append(chunk)
                        read_len += len(chunk)
                    status = resp.status_code
                    body_text = b"".join(body_chunks).decode("utf-8", errors="ignore")
        except httpx.TimeoutException:
            # `from None` prevents chaining httpx exceptions whose str/request carries `/bot<token>/...`
            raise NotificationDeliveryError(
                "WEBHOOK_TIMEOUT", f"请求通知服务 ({safe_host}) 超时", retryable=True
            ) from None
        except httpx.HTTPError:
            raise NotificationDeliveryError(
                "WEBHOOK_NETWORK_ERROR", f"连接通知服务 ({safe_host}) 网络异常", retryable=True
            ) from None

        return WebhookHttpResponse(status_code=status, body_text=body_text, truncated=truncated)
