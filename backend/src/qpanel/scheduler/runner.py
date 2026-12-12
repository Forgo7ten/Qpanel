"""Modular async background scheduler mounted in Lifespan (`all` mode) or standalone `worker` mode."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import date

from qpanel.core.clock import MarketClock
from qpanel.core.config import QPanelSettings
from qpanel.domain.models import Market, TriggerStage
from qpanel.services.alert_service import AlertService
from qpanel.services.auth_service import AuthService
from qpanel.services.sync_service import SyncService

logger = logging.getLogger(__name__)


class SchedulerModule:
    """Coordinates intraday snapshots + alerts, EOD archive (15:20 + 20:00 review), Outbox retries, and cleanup."""

    def __init__(
        self,
        settings: QPanelSettings,
        clock: MarketClock,
        sync_service: SyncService,
        alert_service: AlertService,
        auth_service: AuthService,
    ) -> None:
        self._settings = settings
        self._clock = clock
        self._sync = sync_service
        self._alerts = alert_service
        self._auth = auth_service
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._cycle_lock = asyncio.Lock()
        self._last_intraday_mono: float = 0.0
        self._last_eod_date: date | None = None
        self._last_evening_review_date: date | None = None
        self._last_housekeeping_date: date | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop(), name="qpanel-scheduler")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def run_intraday_cycle(self, *, force: bool = False) -> dict[str, int]:
        async with self._cycle_lock:
            uids = sorted(await self._alerts.get_all_monitored_security_uids())
            if not uids:
                return {"quotes": 0, "alerts": 0}
            today_sh = self._clock.market_today(Market.SH)
            is_open_day = await self._sync.is_cn_trading_day(today_sh)
            in_window = is_open_day and self._clock.is_cn_intraday_window()

            quotes = await self._sync.sync_intraday_quotes(uids, force=force)
            self._last_intraday_mono = time.monotonic()
            triggered = 0
            # Never fire INTRADAY alerts outside an active trading day's intraday window
            if quotes and in_window:
                triggered = await self._alerts.evaluate_stage(TriggerStage.INTRADAY)
            return {"quotes": len(quotes), "alerts": triggered}

    async def run_eod_cycle(self) -> dict[str, int]:
        async with self._cycle_lock:
            uids = sorted(await self._alerts.get_all_monitored_security_uids())
            if not uids:
                return {"archived": 0, "alerts": 0}
            today_sh = self._clock.market_today(Market.SH)
            if not await self._sync.is_cn_trading_day(today_sh):
                return {"archived": 0, "alerts": 0}
            archived = await self._sync.sync_eod_batch(uids)
            triggered = 0
            if archived > 0:
                triggered = await self._alerts.evaluate_stage(TriggerStage.CLOSE)
            return {"archived": archived, "alerts": triggered}

    async def _run_loop(self) -> None:
        try:
            await self._alerts.retry_pending_notifications()
        except Exception:
            logger.exception("Startup pending notification recovery failed")

        while not self._stop_event.is_set():
            try:
                now_sh = self._clock.market_now(Market.SH)
                today_sh = now_sh.date()
                sys_cfg = await self._auth.get_system_settings()
                interval = max(30, int(sys_cfg.get("intraday_sync_interval_sec", self._settings.intraday_sync_interval_sec)))
                is_open_day = await self._sync.is_cn_trading_day(today_sh)

                if (
                    is_open_day
                    and self._clock.is_cn_intraday_window()
                    and (time.monotonic() - self._last_intraday_mono) >= interval
                ):
                    await self.run_intraday_cycle(force=False)

                # Evening review (20:00+) catches late corporate actions & delayed upstream EOD adjustments;
                # if process starts after 20:00, run once and mark both 15:20 EOD and 20:00 review done.
                if is_open_day and self._clock.is_cn_evening_review():
                    if self._last_evening_review_date != today_sh:
                        monitored = await self._alerts.get_all_monitored_security_uids()
                        res = await self.run_eod_cycle()
                        if not monitored or res["archived"] > 0:
                            self._last_evening_review_date = today_sh
                            self._last_eod_date = today_sh
                elif is_open_day and self._clock.is_cn_after_close() and self._last_eod_date != today_sh:
                    monitored = await self._alerts.get_all_monitored_security_uids()
                    res = await self.run_eod_cycle()
                    if not monitored or res["archived"] > 0:
                        self._last_eod_date = today_sh

                await self._alerts.retry_pending_notifications()

                if self._last_housekeeping_date != today_sh and now_sh.hour == 3:
                    await self._alerts.cleanup_old_logs(keep_days=90)
                    await self._auth.cleanup_expired_sessions()
                    await self._sync.sync_annual_calendar(today_sh.year)
                    self._last_housekeeping_date = today_sh
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Scheduler iteration encountered an unexpected error")

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=30.0)
            except TimeoutError:
                continue
