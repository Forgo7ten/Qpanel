"""Central Dependency Injection (DI) assembly container — the Seam-Ready hub of QPanel."""

from __future__ import annotations

import logging
from typing import Any

from qpanel.adapters.formula import FormulaEngine
from qpanel.adapters.notifiers import UniversalWebhookSender
from qpanel.adapters.providers import AkshareAuxAdapter, MarketDataRouter, TdxEltdxAdapter
from qpanel.core.cache import CacheBackend, MemoryCacheBackend, RedisCacheBackend
from qpanel.core.clock import MarketClock
from qpanel.core.config import QPanelSettings
from qpanel.core.events import EventBus
from qpanel.core.security import SecretVault
from qpanel.db.session import build_async_engine, build_session_factory, init_schema
from qpanel.domain.models import (
    AlertTriggeredEvent,
    BarsArchivedEvent,
    Market,
    QuotesSyncedEvent,
)
from qpanel.ports.market_data import MarketDataProvider
from qpanel.ports.notifier import NotificationSender
from qpanel.scheduler import SchedulerModule
from qpanel.services.alert_service import AlertService
from qpanel.services.auth_service import AuthService
from qpanel.services.indicator_service import IndicatorService
from qpanel.services.sync_service import SyncService
from qpanel.services.watchlist_service import WatchlistService

logger = logging.getLogger(__name__)


class AppContainer:
    """Wires concrete ports, adapters, and services in one place for effortless future extensibility."""

    def __init__(
        self,
        settings: QPanelSettings | None = None,
        *,
        clock: MarketClock | None = None,
        cache: CacheBackend | None = None,
        cn_provider: MarketDataProvider | None = None,
        notifier: NotificationSender | None = None,
    ) -> None:
        self.settings = settings or QPanelSettings()
        self.clock = clock or MarketClock()
        self.events = EventBus()

        self.engine = build_async_engine(self.settings.database_url)
        self.session_factory = build_session_factory(self.engine)

        cur_ver, keyring = self.settings.decoded_secret_keyring()
        self.vault = SecretVault(cur_ver, keyring)

        self.cache: CacheBackend = cache or self._build_cache_backend()

        # 1. Market Data Router & Adapters
        aux = AkshareAuxAdapter(enabled=self.settings.enable_akshare_aux)
        self.market_router = MarketDataRouter(aux_provider=aux)
        primary_cn = cn_provider or TdxEltdxAdapter(
            clock=self.clock,
            max_workers=self.settings.tdx_pool_workers,
            timeout_sec=self.settings.tdx_timeout_sec,
            hosts_csv=self.settings.tdx_hosts_csv,
        )
        self.market_router.register_provider([Market.SH, Market.SZ, Market.BJ], primary_cn)

        # 2. Formula Engine & Pluggable Operators
        self.formula_engine = FormulaEngine()

        # 3. Universal Webhook Notifier (with SSRF protection)
        self.notifier: NotificationSender = notifier or UniversalWebhookSender(
            allow_private_webhook=self.settings.allow_private_webhook,
            allowed_private_cidrs_csv=self.settings.allowed_private_cidrs_csv,
            require_https=(
                self.settings.app_env == "production"
                and not self.settings.allow_private_webhook
                and not self.settings.allowed_private_cidrs_csv.strip()
            ),
            timeout_sec=self.settings.webhook_timeout_sec,
            max_response_bytes=self.settings.webhook_max_response_bytes,
        )

        # 4. Seam-Ready Business Services
        self.auth_service = AuthService(self.session_factory, self.settings, self.clock)
        self.sync_service = SyncService(
            self.session_factory, self.market_router, self.cache, self.clock, self.events
        )
        self.indicator_service = IndicatorService(
            self.sync_service, self.formula_engine, self.cache
        )
        self.watchlist_service = WatchlistService(
            self.session_factory, self.auth_service, self.sync_service, self.indicator_service
        )
        self.alert_service = AlertService(
            self.session_factory,
            self.auth_service,
            self.sync_service,
            self.indicator_service,
            self.vault,
            self.notifier,
            self.clock,
            self.events,
            allow_private_webhook=self.settings.allow_private_webhook,
            allowed_private_cidrs_csv=self.settings.allowed_private_cidrs_csv,
        )
        self.scheduler = SchedulerModule(
            self.settings,
            self.clock,
            self.sync_service,
            self.alert_service,
            self.auth_service,
        )

        self._wire_domain_event_subscribers()

    def _build_cache_backend(self) -> CacheBackend:
        if not self.settings.enable_redis or self.settings.app_env == "test":
            return MemoryCacheBackend()
        try:
            import redis.asyncio as aioredis

            client = aioredis.from_url(
                self.settings.redis_url,
                decode_responses=True,
                socket_connect_timeout=2.0,
                socket_timeout=2.0,
            )
            return RedisCacheBackend(client)
        except Exception as exc:
            logger.warning("Falling back to MemoryCacheBackend: %s", exc)
            return MemoryCacheBackend()

    def _wire_domain_event_subscribers(self) -> None:
        async def _on_quotes_synced(ev: QuotesSyncedEvent) -> None:
            self.events.broadcast_sse(
                "market_updated",
                {"count": len(ev.security_uids), "observed_at": ev.observed_at.isoformat()},
            )

        async def _on_bars_archived(ev: BarsArchivedEvent) -> None:
            self.events.broadcast_sse(
                "eod_archived",
                {"count": len(ev.security_uids), "trade_date": ev.trade_date.isoformat()},
            )

        async def _on_alert_triggered(ev: AlertTriggeredEvent) -> None:
            self.events.broadcast_sse(
                "alert_triggered",
                {"stage": ev.stage.value, "items": list(ev.items)},
                user_id=ev.user_id,
            )

        self.events.subscribe(QuotesSyncedEvent, _on_quotes_synced)
        self.events.subscribe(BarsArchivedEvent, _on_bars_archived)
        self.events.subscribe(AlertTriggeredEvent, _on_alert_triggered)

    async def startup(self) -> None:
        await init_schema(self.engine)
        await self.auth_service.bootstrap_preset_admin_if_configured()
        await self.sync_service.ensure_seed_catalog()
        if self.settings.run_mode in ("all", "worker") and self.settings.app_env != "test":
            self.scheduler.start()

    async def shutdown(self) -> None:
        await self.scheduler.stop()
        await self.market_router.aclose()
        await self.cache.aclose()
        await self.engine.dispose()

    async def health_snapshot(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "run_mode": self.settings.run_mode,
            "sync": self.sync_service.sync_status,
        }
