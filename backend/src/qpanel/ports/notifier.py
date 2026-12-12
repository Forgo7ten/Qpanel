"""Explicit pluggable contract (`Port`) for external notification delivery channels."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class NotificationEnvelope:
    stage: str  # "INTRADAY" | "CLOSE" | "TEST"
    is_batch_digest: bool
    title: str
    summary_text: str
    items: tuple[dict[str, Any], ...]
    triggered_at_iso: str


class NotificationDeliveryError(RuntimeError):
    def __init__(self, code: str, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class PreparedWebhookRequest:
    url: str
    method: str = "POST"
    headers: dict[str, str] = field(default_factory=dict)
    json_body: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class WebhookHttpResponse:
    status_code: int
    body_text: str
    truncated: bool = False


class NotificationChannelPlugin(Protocol):
    """Pluggable channel protocol covering request construction and upstream response verification."""

    preset_types: tuple[str, ...]

    def build_request(
        self, channel_config: dict[str, Any], envelope: NotificationEnvelope
    ) -> PreparedWebhookRequest: ...

    def verify_response(self, response: WebhookHttpResponse) -> None: ...


class NotificationSender(Protocol):
    """Pluggable sender contract (implemented by UniversalWebhookSender)."""

    async def send(self, channel_config: dict[str, Any], envelope: NotificationEnvelope) -> None: ...
