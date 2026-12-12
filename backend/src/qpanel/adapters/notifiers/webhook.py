"""Pluggable notification sender composing `SafeWebhookClient` and `NotificationChannelRegistry`."""

from __future__ import annotations

from typing import Any

import httpx

from qpanel.ports.notifier import NotificationDeliveryError, NotificationEnvelope

from .channels import (
    BarkChannelPlugin,
    FeishuChannelPlugin,
    GenericWebhookChannelPlugin,
    NotificationChannelRegistry,
    PushPlusChannelPlugin,
    TelegramChannelPlugin,
    build_default_channel_registry,
    build_webhook_payload,
    compute_feishu_hmac_sign,
    render_template_vars,
)
from .safe_client import SafeWebhookClient, redact_sensitive_text, validate_webhook_url_ssrf


class UniversalWebhookSender:
    """Delivers notifications across all registered channel plugins via SSRF-hardened `SafeWebhookClient`."""

    def __init__(
        self,
        *,
        allow_private_webhook: bool = False,
        allowed_private_cidrs_csv: str = "",
        require_https: bool = False,
        timeout_sec: float = 5.0,
        max_response_bytes: int = 4096,
        transport: httpx.AsyncBaseTransport | None = None,
        registry: NotificationChannelRegistry | None = None,
    ) -> None:
        self._client = SafeWebhookClient(
            allow_private_webhook=allow_private_webhook,
            allowed_private_cidrs_csv=allowed_private_cidrs_csv,
            require_https=require_https,
            timeout_sec=timeout_sec,
            max_response_bytes=max_response_bytes,
            transport=transport,
        )
        self._registry = registry or build_default_channel_registry()

    async def send(self, channel_config: dict[str, Any], envelope: NotificationEnvelope) -> None:
        preset_type = str(channel_config.get("preset_type", "FEISHU_CARD")).upper()
        secret = str(channel_config.get("secret", "")).strip()
        plugin = self._registry.get(preset_type)
        try:
            prepared = plugin.build_request(channel_config, envelope)
            response = await self._client.execute(prepared)
            plugin.verify_response(response)
        except NotificationDeliveryError as exc:
            safe_msg = redact_sensitive_text(exc.message, secret=secret) if secret else exc.message
            if safe_msg != exc.message:
                raise NotificationDeliveryError(exc.code, safe_msg, retryable=exc.retryable) from None
            raise


__all__ = [
    "BarkChannelPlugin",
    "FeishuChannelPlugin",
    "GenericWebhookChannelPlugin",
    "NotificationChannelRegistry",
    "PushPlusChannelPlugin",
    "SafeWebhookClient",
    "TelegramChannelPlugin",
    "UniversalWebhookSender",
    "build_default_channel_registry",
    "build_webhook_payload",
    "compute_feishu_hmac_sign",
    "render_template_vars",
    "validate_webhook_url_ssrf",
]
