"""Vectorized indicator & custom formula orchestration with cross-section caching and chart series output."""

from __future__ import annotations

import hashlib
import json
from bisect import bisect_right
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import numpy as np

from qpanel.adapters.formula import (
    FormulaCompileError,
    FormulaEngine,
    calc_cross_eta,
    calc_ema,
    calc_pma,
    calc_sma_simple,
    calc_tdx_sma,
)
from qpanel.adapters.formula.operators import calc_sample_std
from qpanel.core.cache import CacheBackend
from qpanel.core.clock import FLOAT_EPSILON, finite_or_none, sanitize_json_payload
from qpanel.domain.models import (
    AdjustMode,
    AssetType,
    DividendRecord,
    KlineBarData,
    Market,
    Timeframe,
    infer_cn_asset_type,
    infer_price_decimals,
    parse_security_uid,
)
from qpanel.ports.formula_operator import EvalContext
from qpanel.services.sync_service import SyncService


def build_rolling_ttm_yield_series(
    bars: Sequence[KlineBarData],
    dividend_events: Sequence[DividendRecord],
    unadjusted_bars: Sequence[KlineBarData] | None = None,
    latest_unadjusted_price: Decimal | None = None,
) -> np.ndarray:
    """Compute true per-bar 365-day rolling TTM dividend yield (%) using unadjusted real prices."""
    n = len(bars)
    if n == 0:
        return np.zeros(0, dtype=np.float64)
    if not dividend_events:
        return np.zeros(n, dtype=np.float64)

    unadj_dates: list[date] = []
    unadj_closes: list[float] = []
    if unadjusted_bars:
        for ub in unadjusted_bars:
            unadj_dates.append(ub.bar_date)
            unadj_closes.append(float(ub.close))

    yields = np.full(n, np.nan, dtype=np.float64)
    for idx, b in enumerate(bars):
        b_dt = b.bar_date
        cutoff = b_dt - timedelta(days=365)
        ttm_cash = sum(
            (float(ev.cash_per_share) for ev in dividend_events if cutoff < ev.ex_date <= b_dt),
            0.0,
        )
        ref_p: float | None = None
        if idx == n - 1 and latest_unadjusted_price is not None and latest_unadjusted_price > 0:
            ref_p = float(latest_unadjusted_price)
        elif b.adjust_mode == AdjustMode.NONE and b.close > 0:
            ref_p = float(b.close)
        elif unadj_dates:
            pos = bisect_right(unadj_dates, b_dt) - 1
            if pos >= 0 and unadj_closes[pos] > 0:
                ref_p = unadj_closes[pos]
        if ref_p is None and b.close > 0:
            ref_p = float(b.close)
        if ref_p is not None and ref_p > 0:
            yields[idx] = (ttm_cash / ref_p) * 100.0
    return yields


def bars_to_eval_context(
    bars: Sequence[KlineBarData],
    ttm_yield_pct: float | None = None,
    *,
    dividend_events: Sequence[DividendRecord] | None = None,
    unadjusted_bars: Sequence[KlineBarData] | None = None,
    latest_unadjusted_price: Decimal | None = None,
) -> EvalContext:
    n = len(bars)
    if n == 0:
        empty = np.zeros(0, dtype=np.float64)
        return EvalContext(empty, empty, empty, empty, empty, empty, empty, empty)

    opens = np.array([float(b.open) for b in bars], dtype=np.float64)
    highs = np.array([float(b.high) for b in bars], dtype=np.float64)
    lows = np.array([float(b.low) for b in bars], dtype=np.float64)
    closes = np.array([float(b.close) for b in bars], dtype=np.float64)
    vols = np.array([float(b.volume) for b in bars], dtype=np.float64)
    amts = np.array([float(b.amount) if b.amount is not None else np.nan for b in bars], dtype=np.float64)
    avg_list: list[float] = []
    for b in bars:
        lo_f, hi_f = float(b.low), float(b.high)
        ohlc4 = (float(b.open) + hi_f + lo_f + float(b.close)) / 4.0
        if b.avg_price is not None and b.avg_price > 0:
            avg_list.append(float(b.avg_price))
        elif (
            b.adjust_mode == AdjustMode.NONE
            and b.amount is not None
            and b.amount > 0
            and b.volume > 0
        ):
            amt_f, vol_f = float(b.amount), float(b.volume)
            lot_ratio = amt_f / (vol_f * 100.0)
            raw_ratio = amt_f / vol_f
            if lo_f * 0.995 <= lot_ratio <= hi_f * 1.005:
                avg_list.append(lot_ratio)
            elif lo_f * 0.995 <= raw_ratio <= hi_f * 1.005:
                avg_list.append(raw_ratio)
            else:
                avg_list.append(ohlc4)
        else:
            avg_list.append(ohlc4)
    avg_prices = np.array(avg_list, dtype=np.float64)
    if dividend_events is not None:
        yields = build_rolling_ttm_yield_series(
            bars,
            dividend_events,
            unadjusted_bars=unadjusted_bars,
            latest_unadjusted_price=latest_unadjusted_price,
        )
    else:
        y_val = float(ttm_yield_pct) if ttm_yield_pct is not None else np.nan
        yields = np.full(n, y_val, dtype=np.float64)
    return EvalContext(
        open=opens,
        high=highs,
        low=lows,
        close=closes,
        volume=vols,
        amount=amts,
        ttm_yield=yields,
        avg_price=avg_prices,
    )


class IndicatorService:
    """Seam-ready indicator & MyLang formula evaluation engine (reusable for watchlists, alerts & future screeners)."""

    def __init__(
        self,
        sync_service: SyncService,
        formula_engine: FormulaEngine,
        cache: CacheBackend,
    ) -> None:
        self._sync = sync_service
        self._engine = formula_engine
        self._cache = cache

    @property
    def formula_engine(self) -> FormulaEngine:
        return self._engine

    def required_bars_for_column(self, column_spec: dict[str, Any]) -> int:
        col_type = str(column_spec.get("column_type", "BUILTIN")).upper()
        if col_type == "FORMULA":
            expr = str(column_spec.get("expression_text", ""))
            try:
                return max(500, self._engine.compile(expr).required_lookback + 10)
            except FormulaCompileError:
                return 500
        params = column_spec.get("params") or {}
        ind_key = str(column_spec.get("indicator_key", "")).upper()
        if ind_key in ("MA", "PMA", "BOLL", "RSI"):
            return max(500, int(params.get("period", 20)) + 20)
        if ind_key == "MACD":
            return max(500, int(params.get("slow", 26)) * 4 + 20)
        if ind_key == "KDJ":
            return max(500, int(params.get("n", 9)) * 4 + 20)
        return 500

    async def validate_and_preview_formula(
        self,
        *,
        expression_text: str,
        security_uid: str,
        timeframe: Timeframe = Timeframe.DAY,
        adjust_mode: AdjustMode = AdjustMode.QFQ,
        preview_rows: int = 5,
    ) -> dict[str, Any]:
        _, _, uid = parse_security_uid(security_uid)
        compiled = self._engine.compile(expression_text)
        req_limit = max(240 if timeframe == Timeframe.MIN1 else 120, compiled.required_lookback + preview_rows)
        bars = await self._sync.load_bars_with_intraday(
            uid,
            timeframe=timeframe,
            adjust_mode=adjust_mode,
            limit=req_limit,
        )
        if not bars:
            return {
                "valid": True,
                "output_names": list(compiled.output_names),
                "required_lookback": compiled.required_lookback,
                "preview": [],
            }
        if timeframe == Timeframe.MIN1:
            none_bars = bars
            real_price = bars[-1].close
        else:
            none_bars = (
                bars
                if (timeframe == Timeframe.DAY and adjust_mode == AdjustMode.NONE)
                else await self._sync.load_bars_with_intraday(
                    uid,
                    timeframe=Timeframe.DAY,
                    adjust_mode=AdjustMode.NONE,
                    limit=req_limit,
                )
            )
            quote = await self._sync.get_cached_quote(uid)
            real_price = (
                quote.price
                if (
                    quote is not None
                    and not quote.is_suspended
                    and none_bars
                    and quote.trade_date >= none_bars[-1].bar_date
                    and none_bars[-1].is_intraday_dynamic
                )
                else (none_bars[-1].close if none_bars else bars[-1].close)
            )
        div_map = await self._sync.get_dividends_batch([uid])
        div_events = next(iter(div_map.values()), [])
        ctx = bars_to_eval_context(
            bars,
            dividend_events=div_events,
            unadjusted_bars=none_bars,
            latest_unadjusted_price=real_price,
        )
        bar_dates = [b.bar_label or b.bar_date.isoformat() for b in bars]
        res = self._engine.evaluate_latest_preview(
            compiled, ctx, bar_dates, preview_rows=preview_rows
        )
        res["valid"] = True
        return sanitize_json_payload(res)

    async def evaluate_column_cell(
        self,
        *,
        security_uid: str,
        data_version: int,
        column_spec: dict[str, Any],
        global_adjust: AdjustMode,
        unadjusted_price: Decimal | None,
        ttm_info: dict[str, Any],
        bars_memo: dict[tuple[str, Timeframe, AdjustMode], list[KlineBarData]],
        dividend_events: Sequence[DividendRecord] | None = None,
        asset_type: str = "STOCK",
        price_decimals: int | None = None,
    ) -> dict[str, Any]:
        """Compute a single table cell payload with caching keyed by (uid, tf, adj, spec_hash, version, last_bar_sig)."""
        col_type = str(column_spec.get("column_type", "BUILTIN")).upper()
        ind_key = str(column_spec.get("indicator_key", "")).upper()
        none_1d = bars_memo.get((security_uid, Timeframe.DAY, AdjustMode.NONE))
        eff_decimals = (
            price_decimals
            if price_decimals is not None
            else infer_price_decimals(asset_type, none_1d or ())
        )

        if ind_key == "TTM_YIELD":
            ttm_cash_val = finite_or_none(ttm_info.get("ttm_cash"), 4)
            cash_str = f"{ttm_cash_val:.4f}".rstrip("0").rstrip(".") if ttm_cash_val else ""
            badge_str = f"派息 {cash_str}" if cash_str and ttm_cash_val else "无派息"
            is_high_yield = (ttm_info.get("ttm_yield_pct") or 0) >= 4.0
            return sanitize_json_payload(
                {
                    "primary": finite_or_none(ttm_info.get("ttm_yield_pct"), 2),
                    "unit": "%",
                    "badge": badge_str,
                    "emphasis": "routine",
                    "secondary_text": badge_str,
                    "event_tag": None,
                    "tone": "positive" if is_high_yield else "neutral",
                }
            )

        tf = Timeframe(column_spec.get("timeframe", "1d"))
        policy = str(column_spec.get("adjust_policy", "INHERIT"))
        adj = global_adjust if policy == "INHERIT" else AdjustMode(policy)
        req_limit = self.required_bars_for_column(column_spec)

        memo_key = (security_uid, tf, adj)
        if memo_key not in bars_memo or len(bars_memo[memo_key]) < req_limit:
            bars_memo[memo_key] = await self._sync.load_bars_with_intraday(
                security_uid, timeframe=tf, adjust_mode=adj, limit=req_limit
            )
        bars = bars_memo[memo_key]
        if not bars:
            return {"primary": None, "badge": "--", "tone": "neutral"}

        last_b = bars[-1]
        prev_c = bars[-2].close if len(bars) >= 2 else ""
        lbl = last_b.bar_label or last_b.bar_date.isoformat()
        ttm_sig = finite_or_none(ttm_info.get("ttm_yield_pct"), 4)
        bar_sig = (
            f"{lbl}:{len(bars)}:{prev_c}:{last_b.open}:{last_b.high}:{last_b.low}:"
            f"{last_b.close}:{last_b.volume}:{last_b.amount}:{last_b.avg_price}:"
            f"{int(last_b.is_intraday_dynamic)}:{ttm_sig}"
        )
        spec_sig = hashlib.md5(
            json.dumps(column_spec, sort_keys=True, ensure_ascii=True).encode("utf-8")
        ).hexdigest()[:12]
        cache_key = f"ind:{security_uid}:{tf.value}:{adj.value}:{spec_sig}:v{data_version}"

        cached = await self._cache.get_json(cache_key)
        if (
            isinstance(cached, dict)
            and cached.get("sig") == bar_sig
            and isinstance(cached.get("cell"), dict)
        ):
            return cached["cell"]

        none_1d = bars_memo.get((security_uid, Timeframe.DAY, AdjustMode.NONE))
        ctx = bars_to_eval_context(
            bars,
            ttm_info.get("ttm_yield_pct"),
            dividend_events=dividend_events,
            unadjusted_bars=none_1d,
            latest_unadjusted_price=unadjusted_price,
        )
        params = column_spec.get("params") or {}

        if col_type == "FORMULA":
            expr_text = str(column_spec.get("expression_text", ""))
            cell = self._eval_custom_formula_cell(
                expr_text,
                ctx,
                output_format=str(column_spec.get("output_format", "number")),
                decimals=int(column_spec.get("decimals", 2)),
            )
        elif ind_key == "MA":
            cell = self._eval_ma_cell(ctx, int(params.get("period", 5)), price_decimals=eff_decimals)
        elif ind_key == "PMA":
            cell = self._eval_pma_cell(ctx, int(params.get("period", 5)), price_decimals=eff_decimals)
        elif ind_key == "MACD":
            cell = self._eval_macd_cell(
                ctx,
                fast=int(params.get("fast", 12)),
                slow=int(params.get("slow", 26)),
                signal=int(params.get("signal", 9)),
                price_decimals=eff_decimals,
            )
        elif ind_key == "BOLL":
            cell = self._eval_boll_cell(
                ctx,
                period=int(params.get("period", 20)),
                mult=float(params.get("mult", 2.0)),
                price_decimals=eff_decimals,
            )
        elif ind_key == "RSI":
            cell = self._eval_rsi_cell(ctx, period=int(params.get("period", 14)))
        elif ind_key == "KDJ":
            cell = self._eval_kdj_cell(
                ctx,
                n=int(params.get("n", 9)),
                m1=int(params.get("m1", 3)),
                m2=int(params.get("m2", 3)),
            )
        else:
            cell = {"primary": None, "badge": "未知指标", "tone": "neutral"}

        clean_cell = sanitize_json_payload(cell)
        await self._cache.set_json(
            cache_key, {"sig": bar_sig, "cell": clean_cell}, ttl_sec=600
        )
        return clean_cell

    async def build_chart_bundle(
        self,
        security_uid: str,
        *,
        timeframe: Timeframe,
        adjust_mode: AdjustMode,
        limit: int = 450,
        asset_type: AssetType | str | None = None,
        price_decimals: int | None = None,
    ) -> dict[str, Any]:
        """Return chart bars + overlays (`AVGP` for 1m, `MA`/`BOLL` for 1d/1w/1M) + `MACD`/`KDJ`/`RSI`."""
        mkt, code, uid = parse_security_uid(security_uid)
        eff_asset_type = (
            asset_type
            if asset_type is not None
            else (
                infer_cn_asset_type(mkt, code)
                if mkt in (Market.SH, Market.SZ, Market.BJ)
                else AssetType.STOCK
            )
        )

        if timeframe == Timeframe.MIN1:
            raw_min_bars = await self._sync.load_bars_with_intraday(
                uid, timeframe=Timeframe.MIN1, adjust_mode=AdjustMode.NONE, limit=240
            )
            if not raw_min_bars:
                return {
                    "bars": [],
                    "overlays": {},
                    "sub_indicators": {},
                    "projected_lines": [],
                    "prev_close": None,
                    "session_date": None,
                    "session_status": None,
                }
            persisted_1d_none = await self._sync.load_persisted_bars(
                uid, timeframe=Timeframe.DAY, adjust_mode=AdjustMode.NONE, limit=30
            )
            persisted_1d_qfq = await self._sync.load_persisted_bars(
                uid, timeframe=Timeframe.DAY, adjust_mode=AdjustMode.QFQ, limit=30
            )
            divs_map = await self._sync.get_dividends_batch([uid])
            quote = await self._sync.get_cached_quote(uid)
            calibrated_bars, session_dt, session_status, prev_close_dec = (
                await self._sync.calibrate_fenshi_session(
                    raw_min_bars,
                    unadjusted_1d_bars=persisted_1d_none,
                    qfq_1d_bars=persisted_1d_qfq,
                    dividend_events=divs_map.get(uid, ()),
                    quote=quote,
                )
            )
            if not calibrated_bars:
                return {
                    "bars": [],
                    "overlays": {},
                    "sub_indicators": {},
                    "projected_lines": [],
                    "prev_close": None,
                    "session_date": None,
                    "session_status": None,
                }

            eff_decimals = (
                price_decimals
                if price_decimals is not None
                else infer_price_decimals(eff_asset_type, persisted_1d_none, quote)
            )
            avg_prec = max(4, eff_decimals)
            macd_prec = max(3, eff_decimals + 1) if eff_decimals >= 3 else 3

            ctx = bars_to_eval_context(calibrated_bars)
            eff_limit = min(max(1, limit), 240)
            slice_idx = max(0, len(calibrated_bars) - eff_limit)
            sliced_bars = calibrated_bars[slice_idx:]

            avgp_overlay: list[float | None] = []
            for b in sliced_bars:
                c_f = float(b.close)
                if b.avg_price is None or b.avg_price <= 0 or c_f <= FLOAT_EPSILON:
                    avgp_overlay.append(None)
                    continue
                avg_f = float(b.avg_price)
                if abs(avg_f - c_f) / c_f > 0.35:
                    avgp_overlay.append(None)
                else:
                    avgp_overlay.append(finite_or_none(avg_f, avg_prec))

            dif = calc_ema(ctx.close, 12) - calc_ema(ctx.close, 26)
            dea = calc_ema(dif, 9)
            hist = (dif - dea) * 2.0

            rsv = np.full(ctx.length, np.nan, dtype=np.float64)
            if ctx.length >= 9:
                w_l = np.lib.stride_tricks.sliding_window_view(ctx.low, 9)
                w_h = np.lib.stride_tricks.sliding_window_view(ctx.high, 9)
                llv = np.min(w_l, axis=-1)
                hhv = np.max(w_h, axis=-1)
                span = hhv - llv
                with np.errstate(divide="ignore", invalid="ignore"):
                    rsv[8:] = np.where(span > FLOAT_EPSILON, (ctx.close[8:] - llv) / span * 100.0, 50.0)
            k_arr = calc_tdx_sma(rsv, 3, 1)
            d_arr = calc_tdx_sma(k_arr, 3, 1)
            j_arr = 3.0 * k_arr - 2.0 * d_arr
            rsi_arr = self._compute_rsi_series(ctx.close, 14)

            return sanitize_json_payload(
                {
                    "bars": [
                        {
                            "date": b.bar_label or b.bar_date.isoformat(),
                            "open": float(b.open),
                            "high": float(b.high),
                            "low": float(b.low),
                            "close": float(b.close),
                            "volume": float(b.volume),
                            "is_dynamic": b.is_intraday_dynamic,
                        }
                        for b in sliced_bars
                    ],
                    "overlays": {"AVGP": avgp_overlay},
                    "sub_indicators": {
                        "MACD": {
                            "dif": [finite_or_none(v, macd_prec) for v in dif[slice_idx:]],
                            "dea": [finite_or_none(v, macd_prec) for v in dea[slice_idx:]],
                            "hist": [finite_or_none(v, macd_prec) for v in hist[slice_idx:]],
                        },
                        "KDJ": {
                            "k": [finite_or_none(v, 2) for v in k_arr[slice_idx:]],
                            "d": [finite_or_none(v, 2) for v in d_arr[slice_idx:]],
                            "j": [finite_or_none(v, 2) for v in j_arr[slice_idx:]],
                        },
                        "RSI": {
                            "rsi14": [finite_or_none(v, 2) for v in rsi_arr[slice_idx:]],
                        },
                    },
                    "projected_lines": [],
                    "prev_close": (
                        finite_or_none(float(prev_close_dec), eff_decimals)
                        if prev_close_dec is not None
                        else None
                    ),
                    "session_date": session_dt.isoformat() if session_dt is not None else None,
                    "session_status": session_status,
                }
            )

        bars = await self._sync.load_bars_with_intraday(
            uid, timeframe=timeframe, adjust_mode=adjust_mode, limit=max(limit + 260, 520)
        )
        if not bars:
            return {
                "bars": [],
                "overlays": {},
                "sub_indicators": {},
                "projected_lines": [],
                "prev_close": None,
                "session_date": None,
                "session_status": None,
            }

        ctx = bars_to_eval_context(bars)
        slice_idx = max(0, len(bars) - limit)
        sliced_bars = bars[slice_idx:]

        ma_periods = (5, 10, 20, 30, 60, 120, 250)
        ma_overlays: dict[str, list[float | None]] = {}
        projected_lines: list[dict[str, Any]] = []
        for p in ma_periods:
            arr = calc_sma_simple(ctx.close, p)[slice_idx:]
            ma_overlays[f"MA{p}"] = [finite_or_none(v, 3) for v in arr]

        # BOLL(20, 2) using Tongdaxin sample std (ddof=1)
        boll_mid = calc_sma_simple(ctx.close, 20)
        boll_std = calc_sample_std(ctx.close, 20, ddof=1)
        boll_up = boll_mid + 2.0 * boll_std
        boll_low = boll_mid - 2.0 * boll_std

        # MACD(12, 26, 9)
        dif = calc_ema(ctx.close, 12) - calc_ema(ctx.close, 26)
        dea = calc_ema(dif, 9)
        hist = (dif - dea) * 2.0

        # KDJ(9, 3, 3)
        rsv = np.full(ctx.length, np.nan, dtype=np.float64)
        if ctx.length >= 9:
            w_l = np.lib.stride_tricks.sliding_window_view(ctx.low, 9)
            w_h = np.lib.stride_tricks.sliding_window_view(ctx.high, 9)
            llv = np.min(w_l, axis=-1)
            hhv = np.max(w_h, axis=-1)
            span = hhv - llv
            with np.errstate(divide="ignore", invalid="ignore"):
                rsv[8:] = np.where(span > FLOAT_EPSILON, (ctx.close[8:] - llv) / span * 100.0, 50.0)
        k_arr = calc_tdx_sma(rsv, 3, 1)
        d_arr = calc_tdx_sma(k_arr, 3, 1)
        j_arr = 3.0 * k_arr - 2.0 * d_arr

        # RSI(14)
        rsi_arr = self._compute_rsi_series(ctx.close, 14)

        return sanitize_json_payload(
            {
                "bars": [
                    {
                        "date": b.bar_date.isoformat(),
                        "open": float(b.open),
                        "high": float(b.high),
                        "low": float(b.low),
                        "close": float(b.close),
                        "volume": float(b.volume),
                        "is_dynamic": b.is_intraday_dynamic,
                    }
                    for b in sliced_bars
                ],
                "overlays": {
                    **ma_overlays,
                    "BOLL_UPPER": [finite_or_none(v, 3) for v in boll_up[slice_idx:]],
                    "BOLL_MID": [finite_or_none(v, 3) for v in boll_mid[slice_idx:]],
                    "BOLL_LOWER": [finite_or_none(v, 3) for v in boll_low[slice_idx:]],
                },
                "sub_indicators": {
                    "MACD": {
                        "dif": [finite_or_none(v, 3) for v in dif[slice_idx:]],
                        "dea": [finite_or_none(v, 3) for v in dea[slice_idx:]],
                        "hist": [finite_or_none(v, 3) for v in hist[slice_idx:]],
                    },
                    "KDJ": {
                        "k": [finite_or_none(v, 2) for v in k_arr[slice_idx:]],
                        "d": [finite_or_none(v, 2) for v in d_arr[slice_idx:]],
                        "j": [finite_or_none(v, 2) for v in j_arr[slice_idx:]],
                    },
                    "RSI": {
                        "rsi14": [finite_or_none(v, 2) for v in rsi_arr[slice_idx:]],
                    },
                },
                "projected_lines": projected_lines,
                "prev_close": None,
                "session_date": None,
                "session_status": None,
            }
        )

    @staticmethod
    def _eval_ma_cell(ctx: EvalContext, period: int, *, price_decimals: int = 2) -> dict[str, Any]:
        ma_arr = calc_sma_simple(ctx.close, period)
        if not ma_arr.size or not np.isfinite(ma_arr[-1]):
            return {"primary": None, "badge": "--", "tone": "neutral"}

        raw_ma = float(ma_arr[-1])
        cur_ma = finite_or_none(raw_ma, max(3, price_decimals))
        c_now = float(ctx.close[-1])
        diff_pct = ((c_now - raw_ma) / raw_ma * 100.0) if abs(raw_ma) > FLOAT_EPSILON else 0.0
        pma_arr = calc_pma(ctx.close, period)
        raw_pma = float(pma_arr[-1]) if (pma_arr.size and np.isfinite(pma_arr[-1])) else None
        pma_val = finite_or_none(raw_pma, max(3, price_decimals)) if raw_pma is not None else None
        crit_arr = calc_sma_simple(ctx.close, max(1, period - 1))
        crit_val = finite_or_none(crit_arr[-1], max(3, price_decimals)) if crit_arr.size else None

        crossed_up = (
            ctx.length >= 2
            and np.isfinite(ma_arr[-2])
            and (ctx.close[-2] - ma_arr[-2]) <= FLOAT_EPSILON
            and (c_now - raw_ma) > FLOAT_EPSILON
        )
        crossed_down = (
            ctx.length >= 2
            and np.isfinite(ma_arr[-2])
            and (ctx.close[-2] - ma_arr[-2]) >= -FLOAT_EPSILON
            and (c_now - raw_ma) < -FLOAT_EPSILON
        )

        eta_up_arr = calc_cross_eta(ctx.close, ma_arr, slope_window=5, max_gap_pct=6.0)
        eta_up = finite_or_none(eta_up_arr[-1], 1) if eta_up_arr.size else None

        sign_pct = f"+{diff_pct:.2f}%" if diff_pct > 0 else f"{diff_pct:.2f}%"
        event_tag: str | None = None
        emphasis = "routine"
        if crossed_up:
            event_tag = "新站上"
            badge = f"+{diff_pct:.2f}% 新站上"
            tone = "positive"
            emphasis = "event"
        elif crossed_down:
            event_tag = "刚跌破"
            badge = f"{diff_pct:.2f}% 刚跌破"
            tone = "negative"
            emphasis = "event"
        elif (
            period > 1
            and (c_now - raw_ma) < -FLOAT_EPSILON
            and raw_pma is not None
            and (c_now - raw_pma) >= -FLOAT_EPSILON
        ):
            event_tag = "平开即站上"
            badge = f"{diff_pct:.2f}% 平开即站上"
            tone = "warning"
            emphasis = "event"
        elif eta_up is not None and eta_up <= 5.0:
            eta_n = max(1, round(eta_up))
            event_tag = f"预计{eta_n}期上"
            badge = f"{diff_pct:.2f}% 预计{eta_n}期上"
            tone = "warning"
            emphasis = "event"
        elif (c_now - raw_ma) > FLOAT_EPSILON:
            badge = f"+{diff_pct:.2f}% 线上"
            tone = "positive"
        else:
            badge = f"{diff_pct:.2f}% 线下"
            tone = "negative"

        sub_parts: list[str] = []
        if crit_val is not None:
            sub_parts.append(f"临界 {crit_val:.{price_decimals}f}")
        if pma_val is not None:
            sub_parts.append(f"预测 {pma_val:.{price_decimals}f}")

        return {
            "primary": cur_ma,
            "diff_pct": round(diff_pct, 2),
            "pma": pma_val,
            "critical_price": crit_val,
            "sub_text": " · ".join(sub_parts) if sub_parts else None,
            "badge": badge,
            "emphasis": emphasis,
            "secondary_text": sign_pct,
            "event_tag": event_tag,
            "tone": tone,
        }

    @staticmethod
    def _eval_pma_cell(ctx: EvalContext, period: int, *, price_decimals: int = 2) -> dict[str, Any]:
        pma_arr = calc_pma(ctx.close, period)
        if not pma_arr.size or not np.isfinite(pma_arr[-1]):
            return {"primary": None, "badge": "--", "tone": "neutral"}
        raw_pma = float(pma_arr[-1])
        pma_val = finite_or_none(raw_pma, max(3, price_decimals))
        c_now = float(ctx.close[-1])
        gap_pct = ((c_now - raw_pma) / raw_pma * 100.0) if abs(raw_pma) > FLOAT_EPSILON else 0.0
        tone = "positive" if gap_pct >= -FLOAT_EPSILON else "negative"
        sign = "+" if gap_pct >= 0 else ""
        return {
            "primary": pma_val,
            "diff_pct": round(gap_pct, 2),
            "badge": f"现价偏离 {sign}{gap_pct:.2f}%",
            "emphasis": "routine",
            "secondary_text": f"偏离 {sign}{gap_pct:.2f}%",
            "event_tag": None,
            "tone": tone,
        }

    @staticmethod
    def _eval_macd_cell(
        ctx: EvalContext, *, fast: int, slow: int, signal: int, price_decimals: int = 2
    ) -> dict[str, Any]:
        if ctx.length < slow + 5:
            return {"primary": None, "badge": "--", "tone": "neutral"}
        dif = calc_ema(ctx.close, fast) - calc_ema(ctx.close, slow)
        dea = calc_ema(dif, signal)
        hist = (dif - dea) * 2.0

        cur_h = hist[-1]
        prev_h = hist[-2] if hist.size >= 2 else np.nan
        if not (np.isfinite(cur_h) and np.isfinite(prev_h)):
            return {"primary": None, "badge": "--", "tone": "neutral"}

        # Count exact streak of consecutive growing or shrinking bars on the same sign
        streak = 0
        if cur_h > FLOAT_EPSILON and prev_h > FLOAT_EPSILON:
            is_up = cur_h >= prev_h - FLOAT_EPSILON
            for idx in range(hist.size - 1, 0, -1):
                if hist[idx] > FLOAT_EPSILON and hist[idx - 1] > FLOAT_EPSILON:
                    step_up = hist[idx] >= hist[idx - 1] - FLOAT_EPSILON
                    step_dn = hist[idx] < hist[idx - 1] - FLOAT_EPSILON
                    if (is_up and step_up) or ((not is_up) and step_dn):
                        streak += 1
                    else:
                        break
                else:
                    break
        elif cur_h < -FLOAT_EPSILON and prev_h < -FLOAT_EPSILON:
            is_shrinking_green = cur_h > prev_h + FLOAT_EPSILON
            for idx in range(hist.size - 1, 0, -1):
                if hist[idx] < -FLOAT_EPSILON and hist[idx - 1] < -FLOAT_EPSILON:
                    step_sh = hist[idx] > hist[idx - 1] + FLOAT_EPSILON
                    step_gr = hist[idx] <= hist[idx - 1] + FLOAT_EPSILON
                    if (is_shrinking_green and step_sh) or ((not is_shrinking_green) and step_gr):
                        streak += 1
                    else:
                        break
                else:
                    break

        cross_up = (dif[-2] - dea[-2]) <= FLOAT_EPSILON and (dif[-1] - dea[-1]) > FLOAT_EPSILON
        cross_down = (dif[-2] - dea[-2]) >= -FLOAT_EPSILON and (dif[-1] - dea[-1]) < -FLOAT_EPSILON

        emphasis = "routine"
        if cross_up:
            label = "水上金叉" if dif[-1] > 0 else "金叉(绿转红)"
            tone = "positive"
            emphasis = "event"
        elif cross_down:
            label = "死叉(红转绿)"
            tone = "negative"
            emphasis = "event"
        elif abs(cur_h) <= FLOAT_EPSILON:
            label = "零轴粘合"
            tone = "neutral"
        elif cur_h > FLOAT_EPSILON:
            if cur_h >= prev_h - FLOAT_EPSILON:
                label = f"红柱放大 ×{streak}" if streak >= 2 else "红柱放大"
                tone = "positive"
            else:
                label = f"红柱缩短 ×{streak}" if streak >= 2 else "红柱缩短"
                tone = "warning"
        else:
            if cur_h > prev_h + FLOAT_EPSILON:
                label = f"绿柱缩短 ×{streak}" if streak >= 2 else "绿柱缩短"
                tone = "warning"
            else:
                label = f"绿柱放大 ×{streak}" if streak >= 2 else "绿柱放大"
                tone = "negative"

        dif_dec = max(price_decimals, 3 if max(abs(float(dif[-1])), abs(float(dea[-1]))) < 1.0 else 2)
        return {
            "primary": finite_or_none(cur_h, 3),
            "badge": label,
            "emphasis": emphasis,
            "secondary_text": "" if emphasis == "event" else label,
            "event_tag": label if emphasis == "event" else None,
            "sub_text": f"DIF {dif[-1]:.{dif_dec}f} / DEA {dea[-1]:.{dif_dec}f}",
            "tone": tone,
        }

    @staticmethod
    def _eval_boll_cell(
        ctx: EvalContext, *, period: int, mult: float, price_decimals: int = 2
    ) -> dict[str, Any]:
        if ctx.length < period + 1:
            return {"primary": None, "badge": "--", "tone": "neutral"}
        mid = calc_sma_simple(ctx.close, period)
        std = calc_sample_std(ctx.close, period, ddof=1)
        upper = mid + mult * std
        lower = mid - mult * std
        with np.errstate(divide="ignore", invalid="ignore"):
            width_pct = np.where(np.abs(mid) > FLOAT_EPSILON, (upper - lower) / mid * 100.0, 0.0)

        c_now = ctx.close[-1]
        w_now = width_pct[-1]
        w_prev = width_pct[-2]
        if not (np.isfinite(upper[-1]) and np.isfinite(lower[-1]) and np.isfinite(w_now) and np.isfinite(w_prev)):
            return {"primary": None, "badge": "--", "tone": "neutral"}

        emphasis = "event"
        if c_now > upper[-1] + FLOAT_EPSILON:
            badge = "突破上轨"
            tone = "positive"
        elif c_now < lower[-1] - FLOAT_EPSILON:
            badge = "跌破下轨"
            tone = "negative"
        elif w_now < w_prev - FLOAT_EPSILON:
            badge = "缩口收敛"
            tone = "warning"
            emphasis = "routine"
        else:
            badge = "开口扩张"
            tone = "neutral"
            emphasis = "routine"

        return {
            "primary": finite_or_none(w_now, 2),
            "unit": "%",
            "badge": badge,
            "emphasis": emphasis,
            "secondary_text": "" if emphasis == "event" else badge,
            "event_tag": badge if emphasis == "event" else None,
            "sub_text": f"上{upper[-1]:.{price_decimals}f} 中{mid[-1]:.{price_decimals}f} 下{lower[-1]:.{price_decimals}f}",
            "tone": tone,
        }

    @classmethod
    def _compute_rsi_series(cls, closes: np.ndarray, period: int) -> np.ndarray:
        if closes.shape[0] < period + 1:
            return np.full(closes.shape[0], np.nan, dtype=np.float64)
        delta = np.zeros(closes.shape[0], dtype=np.float64)
        delta[1:] = closes[1:] - closes[:-1]
        gains = np.maximum(delta, 0.0)
        total_abs = np.abs(delta)
        avg_gain = calc_tdx_sma(gains[1:], period, 1)
        avg_abs = calc_tdx_sma(total_abs[1:], period, 1)
        out = np.full(closes.shape[0], np.nan, dtype=np.float64)
        with np.errstate(divide="ignore", invalid="ignore"):
            out[1:] = np.where(avg_abs > FLOAT_EPSILON, avg_gain / avg_abs * 100.0, 50.0)
        return out

    @classmethod
    def _eval_rsi_cell(cls, ctx: EvalContext, *, period: int) -> dict[str, Any]:
        arr = cls._compute_rsi_series(ctx.close, period)
        val = finite_or_none(arr[-1], 2) if arr.size else None
        if val is None:
            return {"primary": None, "badge": "--", "tone": "neutral"}
        if val >= 75:
            badge, tone, emphasis = "超买区", "warning", "event"
        elif val <= 25:
            badge, tone, emphasis = "超卖区", "positive", "event"
        elif val >= 50:
            badge, tone, emphasis = "偏强", "positive", "routine"
        else:
            badge, tone, emphasis = "偏弱", "negative", "routine"
        return {
            "primary": val,
            "badge": badge,
            "emphasis": emphasis,
            "secondary_text": "" if emphasis == "event" else badge,
            "event_tag": badge if emphasis == "event" else None,
            "tone": tone,
        }

    @staticmethod
    def _eval_kdj_cell(ctx: EvalContext, *, n: int, m1: int, m2: int) -> dict[str, Any]:
        if ctx.length < n + 2:
            return {"primary": None, "badge": "--", "tone": "neutral"}
        rsv = np.full(ctx.length, np.nan, dtype=np.float64)
        w_l = np.lib.stride_tricks.sliding_window_view(ctx.low, n)
        w_h = np.lib.stride_tricks.sliding_window_view(ctx.high, n)
        llv = np.min(w_l, axis=-1)
        hhv = np.max(w_h, axis=-1)
        span = hhv - llv
        with np.errstate(divide="ignore", invalid="ignore"):
            rsv[n - 1 :] = np.where(span > FLOAT_EPSILON, (ctx.close[n - 1 :] - llv) / span * 100.0, 50.0)
        k_arr = calc_tdx_sma(rsv, m1, 1)
        d_arr = calc_tdx_sma(k_arr, m2, 1)
        j_arr = 3.0 * k_arr - 2.0 * d_arr

        if not (np.isfinite(k_arr[-1]) and np.isfinite(d_arr[-1]) and np.isfinite(j_arr[-1]) and np.isfinite(k_arr[-2]) and np.isfinite(d_arr[-2])):
            return {"primary": None, "badge": "--", "tone": "neutral"}

        emphasis = "event"
        if (k_arr[-2] - d_arr[-2]) <= FLOAT_EPSILON and (k_arr[-1] - d_arr[-1]) > FLOAT_EPSILON:
            badge, tone = "KDJ金叉", "positive"
        elif (k_arr[-2] - d_arr[-2]) >= -FLOAT_EPSILON and (k_arr[-1] - d_arr[-1]) < -FLOAT_EPSILON:
            badge, tone = "KDJ死叉", "negative"
        elif j_arr[-1] >= 90:
            badge, tone = "超买钝化", "warning"
        elif j_arr[-1] <= 10:
            badge, tone = "超卖反弹区", "positive"
        else:
            badge = "多头排列" if k_arr[-1] >= d_arr[-1] else "空头排列"
            tone = "positive" if k_arr[-1] >= d_arr[-1] else "negative"
            emphasis = "routine"

        return {
            "primary": finite_or_none(j_arr[-1], 2),
            "badge": badge,
            "emphasis": emphasis,
            "secondary_text": "" if emphasis == "event" else badge,
            "event_tag": badge if emphasis == "event" else None,
            "sub_text": f"K {k_arr[-1]:.1f} / D {d_arr[-1]:.1f}",
            "tone": tone,
        }

    def _eval_custom_formula_cell(
        self,
        expr_text: str,
        ctx: EvalContext,
        *,
        output_format: str = "number",
        decimals: int = 2,
    ) -> dict[str, Any]:
        try:
            compiled = self._engine.compile(expr_text)
            outputs = self._engine.evaluate(compiled, ctx)
        except FormulaCompileError as exc:
            return {"primary": None, "badge": f"公式错误: {exc}", "tone": "negative"}

        names = list(outputs.keys())
        if output_format == "boolean":
            # Align 100% with AlertService: test raw finite value against FLOAT_EPSILON directly;
            # once warmup lookback is satisfied, NaN (e.g. CROSS_ETA non-converging) means condition is False.
            sig_arr = outputs[names[-1]]
            if not sig_arr.size:
                return {"primary": None, "badge": "--", "tone": "neutral"}
            if not np.isfinite(sig_arr[-1]):
                if ctx.length < compiled.required_lookback:
                    return {"primary": None, "badge": "--", "tone": "neutral"}
                matched = False
            else:
                matched = abs(float(sig_arr[-1])) > FLOAT_EPSILON
            return {
                "primary": 1 if matched else 0,
                "badge": "触发成立" if matched else "未触发",
                "emphasis": "event" if matched else "routine",
                "secondary_text": "" if matched else "未触发",
                "event_tag": "触发成立" if matched else None,
                "tone": "positive" if matched else "neutral",
            }

        first_arr = outputs[names[0]]
        raw_val = finite_or_none(first_arr[-1], decimals) if first_arr.size else None
        if raw_val is None:
            return {"primary": None, "badge": "--", "tone": "neutral"}

        sub_parts = []
        for extra_name in names[1:3]:
            v = finite_or_none(outputs[extra_name][-1], decimals)
            if v is not None:
                sub_parts.append(f"{extra_name}:{v}")
        badge_txt = " / ".join(sub_parts) if sub_parts else names[0]

        return {
            "primary": raw_val,
            "unit": "%" if output_format == "percent" else "",
            "badge": badge_txt,
            "emphasis": "routine",
            "secondary_text": badge_txt,
            "event_tag": None,
            "tone": "positive" if raw_val > 0 else ("negative" if raw_val < 0 else "neutral"),
        }
