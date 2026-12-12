"""Explicit pluggable contract (`Port`) for external notification delivery channels."""

from __future__ import annotations

from dataclasses import dataclass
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


class NotificationSender(Protocol):
    """Pluggable sender contract (implemented by UniversalWebhookSender; extensible to Telegram, etc.)."""

    async def send(self, channel_config: dict[str, Any], envelope: NotificationEnvelope) -> None: ...
