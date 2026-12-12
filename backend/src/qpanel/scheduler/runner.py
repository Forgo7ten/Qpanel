"""Modular async background scheduler mounted in Lifespan (`all` mode) or standalone `worker` mode."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import date, datetime

from qpanel.core.clock import CN_AFTERNOON_START, CN_MORNING_START, MarketClock
from qpanel.core.config import QPanelSettings
from qpanel.domain.models import Market, TriggerStage
from qpanel.services.alert_service import AlertService
from qpanel.services.auth_service import AuthService
from qpanel.services.sync_service import SyncService

logger = logging.getLogger(__name__)

NON_TRADING_IDLE_SLEEP_SEC = 15.0
NOTIF_RETRY_INTERVAL_SEC = 30.0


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
        self._last_retry_notif_mono: float = 0.0
        self._current_interval_sec: int = max(3, int(settings.intraday_sync_interval_sec))
        self._consecutive_failures: int = 0
        self._backoff_delay_sec: float = 0.0
        self._last_backoff_log_mono: float = 0.0
        self._last_eod_date: date | None = None
        self._last_evening_review_date: date | None = None
        self._last_housekeeping_date: date | None = None

    @property
    def backoff_delay_sec(self) -> float:
        return self._backoff_delay_sec

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    def _record_upstream_failure(self, interval: int) -> None:
        self._consecutive_failures += 1
        self._backoff_delay_sec = min(
            60.0, float(interval) * (2 ** min(self._consecutive_failures, 4))
        )
        now_mono = time.monotonic()
        if self._consecutive_failures == 1 or (now_mono - self._last_backoff_log_mono) >= 30.0:
            self._last_backoff_log_mono = now_mono
            logger.warning(
                "Intraday quote sync upstream unavailable (consecutive_failures=%d, backoff=%.1fs)",
                self._consecutive_failures,
                self._backoff_delay_sec,
            )

    def _reset_backoff(self) -> None:
        if self._consecutive_failures > 0:
            logger.info(
                "Intraday quote sync upstream recovered after %d consecutive failures",
                self._consecutive_failures,
            )
        self._consecutive_failures = 0
        self._backoff_delay_sec = 0.0

    @staticmethod
    def _compute_non_trading_sleep_sec(now_sh: datetime, is_open_day: bool) -> float:
        sleep_sec = NON_TRADING_IDLE_SLEEP_SEC
        if is_open_day:
            for open_t in (CN_MORNING_START, CN_AFTERNOON_START):
                target_dt = datetime.combine(now_sh.date(), open_t, tzinfo=now_sh.tzinfo)
                delta = (target_dt - now_sh).total_seconds()
                if 0.0 < delta < sleep_sec:
                    sleep_sec = max(0.05, delta)
        return sleep_sec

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
            cycle_started_mono = time.monotonic()
            uids = sorted(await self._alerts.get_all_monitored_security_uids())
            if not uids:
                self._last_intraday_mono = cycle_started_mono
                return {"quotes": 0, "alerts": 0}
            today_sh = self._clock.market_today(Market.SH)
            is_open_day = await self._sync.is_cn_trading_day(today_sh)
            in_window = is_open_day and self._clock.is_cn_intraday_window()

            quotes = await self._sync.sync_intraday_quotes(uids, force=force)
            self._last_intraday_mono = cycle_started_mono

            if (in_window or force) and not quotes and self._sync.last_sync_all_failed:
                self._record_upstream_failure(self._current_interval_sec)
            elif quotes or (in_window and not self._sync.last_sync_all_failed):
                self._reset_backoff()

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
            self._last_retry_notif_mono = time.monotonic()
            await self._alerts.retry_pending_notifications()
        except Exception:
            logger.exception("Startup pending notification recovery failed")

        while not self._stop_event.is_set():
            sleep_sec = NON_TRADING_IDLE_SLEEP_SEC
            try:
                now_sh = self._clock.market_now(Market.SH)
                today_sh = now_sh.date()
                sys_cfg = await self._auth.get_system_settings()
                interval = max(
                    3,
                    int(
                        sys_cfg.get(
                            "intraday_sync_interval_sec",
                            self._settings.intraday_sync_interval_sec,
                        )
                    ),
                )
                self._current_interval_sec = interval
                is_open_day = await self._sync.is_cn_trading_day(today_sh)
                in_intraday = is_open_day and self._clock.is_cn_intraday_window()
                effective_interval = max(float(interval), self._backoff_delay_sec)

                if in_intraday:
                    if not self._cycle_lock.locked() and (
                        self._last_intraday_mono == 0.0
                        or (time.monotonic() - self._last_intraday_mono) >= effective_interval
                    ):
                        await self.run_intraday_cycle(force=False)
                        effective_interval = max(float(interval), self._backoff_delay_sec)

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

                if (time.monotonic() - self._last_retry_notif_mono) >= NOTIF_RETRY_INTERVAL_SEC:
                    self._last_retry_notif_mono = time.monotonic()
                    await self._alerts.retry_pending_notifications()

                if self._last_housekeeping_date != today_sh and now_sh.hour == 3:
                    await self._alerts.cleanup_old_logs(keep_days=90)
                    await self._auth.cleanup_expired_sessions()
                    await self._sync.sync_annual_calendar(today_sh.year)
                    self._last_housekeeping_date = today_sh

                if in_intraday:
                    elapsed = (
                        (time.monotonic() - self._last_intraday_mono)
                        if self._last_intraday_mono > 0.0
                        else 0.0
                    )
                    remaining = effective_interval - elapsed
                    sleep_sec = min(NON_TRADING_IDLE_SLEEP_SEC, max(0.05, remaining))
                else:
                    sleep_sec = self._compute_non_trading_sleep_sec(
                        self._clock.market_now(Market.SH), is_open_day
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Scheduler iteration encountered an unexpected error")

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_sec)
            except TimeoutError:
                continue
