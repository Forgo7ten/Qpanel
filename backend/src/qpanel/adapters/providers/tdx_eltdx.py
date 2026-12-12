"""Tongdaxin (TDX TCP 7709) raw feed (`eltdx`) + translated MarketDataProvider assembly."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from typing import Any

from qpanel.adapters.providers.translator import (
    CORE_CN_INDICES,
    TIMEFRAME_TO_TDX_PERIOD,
    CanonicalMarketTranslator,
    make_pinyin_abbr,
    to_tdx_full_code,
)
from qpanel.core.clock import MarketClock
from qpanel.domain.models import Market
from qpanel.ports.market_data import (
    InvalidProviderDataError,
    ProviderUnavailableError,
    TdxCanonicalBar,
    TdxCanonicalCapitalChange,
    TdxCanonicalMinutePoint,
    TdxCanonicalQuote,
    TdxCanonicalSecurity,
)

logger = logging.getLogger(__name__)


def _pick_attr(obj: Any, *names: str, default: Any = None) -> Any:
    """Return the first non-None attribute among `names` (preserves numeric `0` / `0.0`)."""
    for name in names:
        val = getattr(obj, name, None)
        if val is not None:
            return val
    return default


def _parse_date_field(raw: Any) -> date | None:
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str) and len(raw.strip()) >= 10:
        try:
            return date.fromisoformat(raw.strip()[:10])
        except ValueError:
            return None
    if isinstance(raw, int) and 19900101 <= raw <= 21001231:
        s = str(raw)
        try:
            return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
        except ValueError:
            return None
    return None


class TdxEltdxFeed:
    """Low-level `RawMarketFeedPort` backed by `eltdx.TdxClient` with auto-reconnect on broken sockets."""

    name = "tdx_eltdx"

    def __init__(
        self,
        *,
        client_factory: Callable[[], Any] | None = None,
        max_workers: int = 4,
        timeout_sec: float = 15.0,
        bar_page_size: int = 800,
        hosts_csv: str = "",
        bad_code_ttl_sec: float = 3600.0,
    ) -> None:
        self._client_factory = client_factory
        self._client: Any | None = None
        self._client_lock = asyncio.Lock()
        self._max_workers = max(1, max_workers)
        self._executor = ThreadPoolExecutor(max_workers=self._max_workers, thread_name_prefix="tdx")
        self._timeout_sec = timeout_sec
        self._bar_page_size = min(800, max(50, bar_page_size))
        self._hosts_csv = hosts_csv.strip()
        self._bad_code_ttl_sec = max(1.0, float(bad_code_ttl_sec))
        self._bad_quote_codes: dict[str, float] = {}
        self._consecutive_transport_failures = 0
        self._closed = False

    async def _ensure_client(self) -> Any:
        if self._closed:
            raise ProviderUnavailableError("TDX feed is closed")
        if self._client is not None:
            return self._client
        async with self._client_lock:
            if self._client is not None:
                return self._client
            loop = asyncio.get_running_loop()
            try:
                self._client = await asyncio.wait_for(
                    loop.run_in_executor(self._executor, self._build_client_sync),
                    timeout=self._timeout_sec,
                )
            except TimeoutError as exc:
                raise ProviderUnavailableError("TDX connection handshake timed out") from exc
            return self._client

    async def _reset_broken_client(self, failed_client: Any | None) -> None:
        async with self._client_lock:
            if self._client is None or (failed_client is not None and self._client is not failed_client):
                return
            stale = self._client
            self._client = None
            close_fn = getattr(stale, "close", None)
            if callable(close_fn):
                try:
                    await asyncio.wait_for(asyncio.to_thread(close_fn), timeout=2.0)
                except Exception:
                    pass

    def _build_client_sync(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory()
        try:
            from eltdx import TdxClient  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ProviderUnavailableError(
                "eltdx SDK is not installed in current Python runtime"
            ) from exc

        kwargs: dict[str, Any] = {
            "pool_size": self._max_workers,
            "timeout": min(self._timeout_sec, 10.0),
        }
        if self._hosts_csv:
            hosts = [item.strip() for item in self._hosts_csv.split(",") if item.strip()]
            if hosts:
                kwargs["hosts"] = hosts
        client = TdxClient(**kwargs)
        connect = getattr(client, "connect", None)
        if callable(connect):
            connect()
        return client

    @staticmethod
    def _is_protocol_or_data_error(exc: BaseException) -> bool:
        if isinstance(exc, (InvalidProviderDataError, ValueError)):
            return True
        return type(exc).__name__ in (
            "ProtocolError",
            "ResourceFormatError",
            "TdxStatsDateError",
            "UnsupportedCommandError",
        )

    @staticmethod
    def _is_client_pool_dead(client: Any) -> bool:
        transport = getattr(client, "transport", None)
        diag = (
            getattr(transport, "diagnostics", None)
            if transport is not None
            else getattr(client, "diagnostics", None)
        )
        if diag is None:
            return False
        state_obj = getattr(diag, "state", None)
        raw_state = str(getattr(state_obj, "name", state_obj) or "").upper()
        clean_state = raw_state.split(".")[-1]
        return clean_state == "STOPPED" or clean_state.startswith("FAILED")

    async def _run_blocking(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        client = await self._ensure_client()
        loop = asyncio.get_running_loop()
        try:
            result = await asyncio.wait_for(
                loop.run_in_executor(self._executor, lambda: fn(*args, **kwargs)),
                timeout=self._timeout_sec,
            )
            self._consecutive_transport_failures = 0
            return result
        except (InvalidProviderDataError, ProviderUnavailableError):
            raise
        except TimeoutError as exc:
            self._consecutive_transport_failures += 1
            if self._is_client_pool_dead(client) or self._consecutive_transport_failures >= 3:
                self._consecutive_transport_failures = 0
                await self._reset_broken_client(client)
            raise ProviderUnavailableError("TDX request timed out") from exc
        except Exception as exc:
            if self._is_protocol_or_data_error(exc):
                raise InvalidProviderDataError(
                    f"TDX protocol/symbol data error ({type(exc).__name__}): {exc}"
                ) from exc
            self._consecutive_transport_failures += 1
            if self._is_client_pool_dead(client) or self._consecutive_transport_failures >= 3:
                self._consecutive_transport_failures = 0
                await self._reset_broken_client(client)
            raise ProviderUnavailableError(f"TDX transport error: {type(exc).__name__}") from exc

    async def fetch_raw_catalog(self) -> Sequence[TdxCanonicalSecurity]:
        client = await self._ensure_client()

        def _load() -> list[TdxCanonicalSecurity]:
            out: list[TdxCanonicalSecurity] = []
            for mkt_str in ("sh", "sz", "bj"):
                try:
                    rows = client.codes.all(mkt_str)
                except Exception:
                    if mkt_str in ("sh", "sz"):
                        raise
                    rows = ()
                if not rows and mkt_str in ("sh", "sz"):
                    raise ProviderUnavailableError(f"TDX code table empty for {mkt_str}")
                for row in rows or ():
                    category = str(getattr(row, "category", "")).lower()
                    if category not in ("a_share", "etf", "index"):
                        continue
                    code = str(getattr(row, "code", "")).strip()
                    name = str(getattr(row, "name", "")).strip()
                    raw_dec = getattr(row, "decimal", None)
                    dec_val = int(raw_dec) if isinstance(raw_dec, int) and 0 <= raw_dec <= 6 else None
                    if code and name:
                        out.append(
                            TdxCanonicalSecurity(
                                exchange=mkt_str,
                                code=code,
                                name=name,
                                category=category,
                                price_decimals=dec_val,
                            )
                        )
            return out

        return await self._run_blocking(_load)

    def _mark_bad_quote_code(self, code: str, exc: BaseException) -> None:
        now_mono = time.monotonic()
        already_cached = self._bad_quote_codes.get(code, 0.0) > now_mono
        self._bad_quote_codes[code] = now_mono + self._bad_code_ttl_sec
        if not already_cached:
            logger.warning(
                "Isolated invalid TDX quote code %s for %ds: %s",
                code,
                int(self._bad_code_ttl_sec),
                exc,
            )

    @staticmethod
    def _extract_bad_codes_from_error(chunk: Sequence[str], err_msg: str) -> set[str]:
        msg_low = err_msg.lower()
        chunk_set = set(chunk)
        matched = {m for m in re.findall(r"(?:sh|sz|bj)\d{6}", msg_low) if m in chunk_set}
        if matched:
            return matched
        for d6 in re.findall(r"\b\d{6}\b", msg_low):
            cands = [c for c in chunk if c[2:] == d6]
            if len(cands) == 1:
                matched.add(cands[0])
        return matched

    async def _fetch_quote_shard_isolated(self, client: Any, chunk: list[str]) -> list[Any]:
        if not chunk:
            return []
        try:
            part = await self._run_blocking(client.quotes.get_snapshots, chunk)
            return list(part) if isinstance(part, Sequence) else []
        except InvalidProviderDataError as exc:
            if len(chunk) == 1:
                self._mark_bad_quote_code(chunk[0], exc)
                return []
            extracted = self._extract_bad_codes_from_error(chunk, str(exc))
            if extracted and len(extracted) < len(chunk):
                for bad in extracted:
                    self._mark_bad_quote_code(bad, exc)
                remaining = [c for c in chunk if c not in extracted]
                return await self._fetch_quote_shard_isolated(client, remaining)
            mid = len(chunk) // 2
            left, right = await asyncio.gather(
                self._fetch_quote_shard_isolated(client, chunk[:mid]),
                self._fetch_quote_shard_isolated(client, chunk[mid:]),
            )
            return left + right

    async def fetch_raw_quotes(
        self, tdx_full_codes: Sequence[str]
    ) -> Sequence[TdxCanonicalQuote]:
        if not tdx_full_codes:
            return ()
        now_mono = time.monotonic()
        if self._bad_quote_codes:
            for code_key, exp in list(self._bad_quote_codes.items()):
                if now_mono >= exp:
                    self._bad_quote_codes.pop(code_key, None)

        dedup_codes = [c.strip().lower() for c in dict.fromkeys(tdx_full_codes) if c and c.strip()]
        active_codes = [c for c in dedup_codes if self._bad_quote_codes.get(c, 0.0) <= now_mono]
        if not active_codes:
            return ()

        client = await self._ensure_client()
        chunks = [active_codes[idx : idx + 80] for idx in range(0, len(active_codes), 80)]
        shard_results = await asyncio.gather(
            *(self._fetch_quote_shard_isolated(client, chunk) for chunk in chunks),
            return_exceptions=True,
        )

        rows: list[Any] = []
        first_err: BaseException | None = None
        succeeded_shards = 0
        for res in shard_results:
            if isinstance(res, BaseException):
                if isinstance(res, asyncio.CancelledError):
                    raise res
                if first_err is None:
                    first_err = res
                logger.warning("TDX quote shard fetch degraded: %s", res)
            else:
                succeeded_shards += 1
                rows.extend(res)

        if first_err is not None and succeeded_shards == 0:
            raise first_err
        if not rows:
            return ()

        out: list[TdxCanonicalQuote] = []
        for row in rows:
            raw_code = str(_pick_attr(row, "code", "full_code", default="")).strip()
            exch = str(_pick_attr(row, "exchange", default="")).strip().lower()
            if not exch and raw_code.lower().startswith(("sh", "sz", "bj")):
                exch = raw_code[:2].lower()
                raw_code = raw_code[2:]

            last_p = _pick_attr(row, "last_price", "price", default=0)
            open_p = _pick_attr(row, "open_price", "open", default=last_p)
            high_p = _pick_attr(row, "high_price", "high", default=last_p)
            low_p = _pick_attr(row, "low_price", "low", default=last_p)
            pre_close = _pick_attr(row, "pre_close_price", "last_close_price", "pre_close", "last_close")
            if pre_close is None:
                chg = getattr(row, "change", None)
                if chg is not None and float(last_p or 0) > 0:
                    pre_close = float(last_p) - float(chg)
            # `eltdx.QuoteSnapshot` uses `total_hand` (board lots); keep fallbacks for custom test stubs
            total_hand = _pick_attr(row, "total_hand", "volume_hand", "volume_lots", "volume", default=0)
            amt = _pick_attr(row, "amount")
            trade_dt = _parse_date_field(_pick_attr(row, "trade_date", "trading_date", "server_date"))

            out.append(
                TdxCanonicalQuote(
                    exchange=exch,
                    code=raw_code,
                    last_price=last_p,
                    pre_close_price=pre_close,
                    open_price=open_p,
                    high_price=high_p,
                    low_price=low_p,
                    total_hand=total_hand,
                    amount=amt,
                    trade_date=trade_dt,
                )
            )
        return out

    async def fetch_raw_klines(
        self,
        tdx_full_codes: Sequence[str],
        *,
        period: str,
        adjust: str,
        count: int,
    ) -> dict[str, Sequence[TdxCanonicalBar]]:
        if not tdx_full_codes or count <= 0:
            return {}
        client = await self._ensure_client()
        page_size = min(count, self._bar_page_size)
        max_pages = max(1, (count + page_size - 1) // page_size + 1)

        pending_tdx = [c.strip().lower() for c in dict.fromkeys(tdx_full_codes)]
        collected: dict[str, dict[date, TdxCanonicalBar]] = {c: {} for c in pending_tdx}
        offsets: dict[str, int] = {c: 0 for c in pending_tdx}
        final: dict[str, Sequence[TdxCanonicalBar]] = {}

        for _page in range(max_pages):
            if not pending_tdx:
                break
            by_start: dict[int, list[str]] = {}
            for c in pending_tdx:
                by_start.setdefault(offsets[c], []).append(c)
            series_by_tdx: dict[str, Any] = {}
            for start_offset, grp_codes in by_start.items():
                resp = await self._run_blocking(
                    client.bars.get,
                    grp_codes,
                    period=period,
                    adjust=adjust,
                    count=page_size,
                    start=start_offset,
                )
                if isinstance(resp, dict):
                    for k, v in resp.items():
                        series_by_tdx[str(k).lower()] = v
                elif isinstance(resp, Sequence) and not isinstance(resp, (str, bytes)):
                    for v in resp:
                        c = str(_pick_attr(v, "code", "symbol", default="")).lower()
                        exch = str(_pick_attr(v, "exchange", default="")).lower()
                        key = c if c.startswith(("sh", "sz", "bj")) else f"{exch}{c}"
                        series_by_tdx[key] = v
                elif len(grp_codes) == 1:
                    series_by_tdx[grp_codes[0]] = resp

            next_pending: list[str] = []
            for tdx_code in pending_tdx:
                series = series_by_tdx.get(tdx_code) or series_by_tdx.get(tdx_code[2:])
                if series is None:
                    collected.pop(tdx_code, None)
                    continue
                bars = tuple(getattr(series, "bars", ()) or ())
                exch = tdx_code[:2]
                bare = tdx_code[2:]
                has_invalid_bar = False
                for b in bars:
                    bar_dt = _parse_date_field(_pick_attr(b, "time", "bar_date", "date"))
                    if bar_dt is None:
                        has_invalid_bar = True
                        break
                    vol = _pick_attr(b, "volume_lots", "total_hand", "volume", default=0)
                    collected[tdx_code][bar_dt] = TdxCanonicalBar(
                        exchange=exch,
                        code=bare,
                        bar_date=bar_dt,
                        open_price=_pick_attr(b, "open", "open_price", default=0),
                        high_price=_pick_attr(b, "high", "high_price", default=0),
                        low_price=_pick_attr(b, "low", "low_price", default=0),
                        close_price=_pick_attr(b, "close", "close_price", default=0),
                        volume_lots=vol,
                        amount=_pick_attr(b, "amount"),
                    )
                if has_invalid_bar:
                    collected.pop(tdx_code, None)
                    continue
                offsets[tdx_code] += len(bars)
                if len(collected[tdx_code]) >= count or len(bars) == 0:
                    ordered = sorted(collected[tdx_code].values(), key=lambda item: item.bar_date)
                    final[tdx_code] = tuple(ordered[-count:])
                else:
                    next_pending.append(tdx_code)
            pending_tdx = next_pending

        for tdx_code in pending_tdx:
            rem = collected.get(tdx_code)
            if rem:
                ordered = sorted(rem.values(), key=lambda item: item.bar_date)
                final[tdx_code] = tuple(ordered[-count:])
        return final

    async def fetch_raw_today_minutes(
        self, tdx_full_codes: Sequence[str]
    ) -> dict[str, Sequence[TdxCanonicalMinutePoint]]:
        if not tdx_full_codes:
            return {}
        client = await self._ensure_client()
        codes = [c.strip().lower() for c in dict.fromkeys(tdx_full_codes)]
        minutes_api = getattr(client, "minutes", None)
        if minutes_api is None:
            return {}
        series_map: dict[str, Any] = {}
        for idx in range(0, len(codes), 40):
            chunk = codes[idx : idx + 40]
            resp = await self._run_blocking(minutes_api.today, chunk)
            if isinstance(resp, dict):
                for k, v in resp.items():
                    series_map[str(k).strip().lower()] = v
            elif resp is not None and len(chunk) == 1:
                series_map[chunk[0]] = resp

        out: dict[str, Sequence[TdxCanonicalMinutePoint]] = {}
        for tdx_code in codes:
            m_series = series_map.get(tdx_code) or series_map.get(tdx_code[2:])
            if m_series is None:
                continue
            exch = tdx_code[:2]
            bare = tdx_code[2:]
            tr_dt = _parse_date_field(_pick_attr(m_series, "trading_date", "trade_date"))
            raw_pts = getattr(m_series, "points", ()) or ()
            pts_out: list[TdxCanonicalMinutePoint] = []
            for idx, pt in enumerate(raw_pts):
                p_val = _pick_attr(pt, "price", default=0)
                avg_val = _pick_attr(pt, "avg_price", default=None)
                try:
                    if float(p_val or 0) <= 0:
                        continue
                    if avg_val is None or float(avg_val) <= 0:
                        avg_val = p_val
                except (TypeError, ValueError):
                    continue
                t_lbl = str(_pick_attr(pt, "time_label", default=f"#{idx + 1}")).strip()
                vol_lots = _pick_attr(pt, "volume", "volume_lots", default=0)
                pts_out.append(
                    TdxCanonicalMinutePoint(
                        exchange=exch,
                        code=bare,
                        time_label=t_lbl,
                        price=p_val,
                        avg_price=avg_val,
                        volume_lots=vol_lots,
                        trade_date=tr_dt,
                    )
                )
            if pts_out:
                out[tdx_code] = tuple(pts_out)
        return out

    async def fetch_raw_capital_changes(
        self, tdx_full_code: str
    ) -> Sequence[TdxCanonicalCapitalChange]:
        client = await self._ensure_client()
        code_norm = tdx_full_code.strip().lower()
        resp = await self._run_blocking(client.corporate.capital_changes, code_norm)
        records = getattr(resp, "records", ()) or ()
        exch = code_norm[:2]
        bare = code_norm[2:]

        out: list[TdxCanonicalCapitalChange] = []
        for rec in records:
            cat_val = _pick_attr(rec, "category_raw", "category", default=-1)
            try:
                cat_int = int(cat_val)
            except (TypeError, ValueError):
                cat_int = -1
            ev_dt = _parse_date_field(_pick_attr(rec, "date", "date_raw"))
            out.append(
                TdxCanonicalCapitalChange(
                    exchange=exch,
                    code=bare,
                    event_date=ev_dt,
                    category=cat_int,
                    c1_cash_per_10=_pick_attr(rec, "c1_value", "c1_float", default=0),
                    c2_pei_price=_pick_attr(rec, "c2_value", "c2_float", default=0),
                    c3_song_per_10=_pick_attr(rec, "c3_value", "c3_float", default=0),
                    c4_pei_per_10=_pick_attr(rec, "c4_value", "c4_float", default=0),
                )
            )
        return out

    async def check_raw_trading_day(self, exchange: str, cal_date: date) -> bool | None:
        if exchange not in ("sh", "sz", "bj"):
            return None
        try:
            client = await self._ensure_client()
            workdays = getattr(client, "workdays", None)
            checker = getattr(workdays, "is_workday", None) if workdays is not None else None
            if not callable(checker):
                return None
            return bool(await self._run_blocking(checker, cal_date))
        except Exception:
            return None

    async def aclose(self) -> None:
        self._closed = True
        if self._client is not None:
            close_fn = getattr(self._client, "close", None)
            if callable(close_fn):
                loop = asyncio.get_running_loop()
                try:
                    await loop.run_in_executor(self._executor, close_fn)
                except Exception:
                    pass
            self._client = None
        self._executor.shutdown(wait=False)


class TdxEltdxAdapter(CanonicalMarketTranslator):
    """Default CN `MarketDataProvider` assembling `TdxEltdxFeed` with `CanonicalMarketTranslator`."""

    def __init__(
        self,
        *,
        client_factory: Callable[[], Any] | None = None,
        clock: MarketClock | None = None,
        max_workers: int = 4,
        timeout_sec: float = 15.0,
        bar_page_size: int = 800,
        hosts_csv: str = "",
    ) -> None:
        feed = TdxEltdxFeed(
            client_factory=client_factory,
            max_workers=max_workers,
            timeout_sec=timeout_sec,
            bar_page_size=bar_page_size,
            hosts_csv=hosts_csv,
        )
        super().__init__(
            feed,
            clock=clock,
            supported_markets=(Market.SH, Market.SZ, Market.BJ),
            include_cn_core_indices=True,
        )
        self.name = "tdx_eltdx"


__all__ = [
    "CORE_CN_INDICES",
    "TIMEFRAME_TO_TDX_PERIOD",
    "TdxEltdxAdapter",
    "TdxEltdxFeed",
    "make_pinyin_abbr",
    "to_tdx_full_code",
]
