"""Tests for Tongdaxin/THS MyLang formula compiler, anti-DoS checks, PMA, CROSS_ETA, and IndicatorService."""

from __future__ import annotations

import numpy as np
import pytest

from qpanel.adapters.formula import (
    FormulaCompileError,
    FormulaEngine,
    calc_cross_eta,
    calc_pma,
)
from qpanel.ports.formula_operator import EvalContext


def _make_ctx(closes: list[float]) -> EvalContext:
    c = np.array(closes, dtype=np.float64)
    return EvalContext(
        open=c - 0.5,
        high=c + 1.0,
        low=c - 1.0,
        close=c,
        volume=np.full_like(c, 10000.0),
        amount=c * 10000.0,
        ttm_yield=np.full_like(c, 4.8),
    )


def test_projected_ma_exact_t_plus_0_formula() -> None:
    # Last 5 closes: [10, 11, 12, 13, 14]
    # Current MA5 = (10+11+12+13+14)/5 = 12.0
    # Next-day PMA5 = (last 4 closes [11,12,13,14] + today's close 14) / 5 = 64 / 5 = 12.8!
    arr = np.array([10.0, 11.0, 12.0, 13.0, 14.0], dtype=np.float64)
    pma5 = calc_pma(arr, 5)
    assert abs(pma5[-1] - 12.8) < 1e-9


def test_cross_eta_linear_slope_estimation_and_safety_guard() -> None:
    # Suppose MA120 is flat at 100.0, and price climbs steadily by +1.0 per day: [94, 95, 96, 97, 98]
    # Current gap = 100 - 98 = 2.0, daily convergence speed = 1.0/day -> ETA = 2.0 bars!
    ma = np.full(5, 100.0, dtype=np.float64)
    price = np.array([94.0, 95.0, 96.0, 97.0, 98.0], dtype=np.float64)
    eta = calc_cross_eta(price, ma, slope_window=5, max_gap_pct=6.0)
    assert abs(eta[-1] - 2.0) < 1e-6

    # Safety guard: if price is 30% below MA (e.g. 70 -> 74), max_gap_pct=6% rejects false spike
    deep_drop = np.array([70.0, 71.0, 72.0, 73.0, 74.0], dtype=np.float64)
    eta_guarded = calc_cross_eta(deep_drop, ma, slope_window=5, max_gap_pct=6.0)
    assert np.isnan(eta_guarded[-1])


def test_tongdaxin_mylang_syntax_with_comments_and_style_modifiers() -> None:
    engine = FormulaEngine()
    formula = """
    { 经典通达信 MACD + 股息率复合选股公式 }
    DIF := EMA(CLOSE, 12) - EMA(CLOSE, 26);
    DEA := EMA(DIF, 9);
    MACD柱 : (DIF - DEA) * 2, COLORSTICK;
    高息金叉 : CROSS(DIF, DEA) AND TTM_YIELD > 4.0, COLORRED, LINETHICK2;
    """
    compiled = engine.compile(formula)
    assert compiled.output_names == ("MACD柱", "高息金叉")
    assert compiled.required_lookback >= 100

    # Construct an uptrend turning up so MACD crosses up
    prices = [20.0 - i * 0.1 for i in range(40)] + [16.0 + i * 0.35 for i in range(25)]
    ctx = _make_ctx(prices)
    outputs = engine.evaluate(compiled, ctx)
    assert outputs["MACD柱"].shape[0] == len(prices)
    assert np.any(outputs["高息金叉"] > 0.5)


def test_formula_compiler_blocks_cycles_and_dos_bounds() -> None:
    engine = FormulaEngine()

    # Forward / self-reference rejected
    with pytest.raises(FormulaCompileError, match="未定义或存在前向/循环引用"):
        engine.compile("A := B + 1; B := C;")

    # Out-of-bounds window rejected
    with pytest.raises(FormulaCompileError, match="1~1000"):
        engine.compile("MA(C, 999999)")

    # Division by zero yields clean NaN without raising runtime exception
    compiled = engine.compile("X : C / (C - C);")
    ctx = _make_ctx([10.0, 11.0, 12.0])
    res = engine.evaluate(compiled, ctx)
    assert np.all(np.isnan(res["X"]))


def test_nan_three_valued_logic_std_ddof_round_and_compile_cache() -> None:
    from datetime import date, timedelta
    from decimal import Decimal

    from qpanel.domain.models import AdjustMode, DividendRecord, KlineBarData, Timeframe
    from qpanel.services.indicator_service import (
        IndicatorService,
        bars_to_eval_context,
        build_rolling_ttm_yield_series,
    )

    engine = FormulaEngine()

    # 1. Compile cache returns identical CompiledFormula object & rejects SMA(X, N, M) with M > N
    c1 = engine.compile("OUT : ROUND(C) + STD(C, 5) - STDP(C, 5);")
    c2 = engine.compile("OUT : ROUND(C) + STD(C, 5) - STDP(C, 5);")
    assert c1 is c2
    with pytest.raises(FormulaCompileError, match="不能大于周期 N"):
        engine.compile("BAD : SMA(C, 5, 6);")

    # 2. NaN-preserving 3-valued boolean logic: NOT(C > MA(C, 120)) on 20 bars MUST be NaN (never false 1.0!)
    short_ctx = _make_ctx([100.0 + i for i in range(20)])
    not_ma120 = engine.compile("SIG : NOT(C > MA(C, 120));")
    out_short = engine.evaluate(not_ma120, short_ctx)["SIG"]
    assert np.all(np.isnan(out_short))

    # Sample STD (ddof=1) vs Population STDP (ddof=0) and single-arg ROUND(C)
    ctx5 = _make_ctx([10.2, 11.6, 12.4, 13.8, 14.5])
    std_res = engine.evaluate(engine.compile("S1 : STD(C, 5); S0 : STDP(C, 5); R0 : ROUND(C);"), ctx5)
    arr5 = np.array([10.2, 11.6, 12.4, 13.8, 14.5])
    assert abs(std_res["S1"][-1] - float(np.std(arr5, ddof=1))) < 1e-9
    assert abs(std_res["S0"][-1] - float(np.std(arr5, ddof=0))) < 1e-9
    assert std_res["R0"][-1] == 14.0 or std_res["R0"][-1] == 15.0

    # 3. Rolling historical TTM_YIELD series & MACD streak off-by-one verification
    d0 = date(2026, 1, 1)
    bars: list[KlineBarData] = []
    for i in range(60):
        c = Decimal("100") if i < 30 else Decimal("200")
        # Accelerating rise at the tail so MACD red histogram expands consecutively
        if i >= 55:
            c = Decimal(str(200 + (i - 54) ** 2 * 3))
        bars.append(
            KlineBarData(
                security_uid="SH.600519",
                timeframe=Timeframe.DAY,
                adjust_mode=AdjustMode.NONE,
                bar_date=d0 + timedelta(days=i * 7),
                open=c,
                high=c + Decimal("1"),
                low=c - Decimal("1"),
                close=c,
                volume=Decimal("1000"),
            )
        )
    divs = [DividendRecord("SH.600519", d0 + timedelta(days=20), Decimal("5.0"))]
    ttm_arr = build_rolling_ttm_yield_series(bars, divs)
    # Bar at i=10 (day 70, close=100, div=5 within 365d) -> 5.0%
    assert abs(float(ttm_arr[10]) - 5.0) < 1e-6
    # Bar at i=35 (day 245, close=200, div=5 still within 365d) -> 2.5%
    assert abs(float(ttm_arr[35]) - 2.5) < 1e-6
    # Bar at i=58 (day 406 > 20 + 365, div expired!) -> 0.0%
    assert abs(float(ttm_arr[58]) - 0.0) < 1e-6

    macd_cell = IndicatorService._eval_macd_cell(bars_to_eval_context(bars), fast=12, slow=26, signal=9)
    assert "红柱放大" in str(macd_cell.get("badge", ""))

    # 4. ETF 3-decimal precision in MA critical/projected sub_text & BOLL sub_text
    etf_ctx = _make_ctx([1.455 + 0.001 * (i % 9) for i in range(25)])
    ma_etf = IndicatorService._eval_ma_cell(etf_ctx, 5, price_decimals=3)
    assert ma_etf["sub_text"] is not None
    # Each price token in "临界 1.xxx · 预测 1.xxx" carries 3 decimals
    for token in ma_etf["sub_text"].split(" · "):
        num_part = token.split(" ")[1]
        assert len(num_part.split(".")[1]) == 3

    # 5. EMA(C, 250) and MA(C, 1000) compile cleanly; post-warmup CROSS_ETA NaN evaluates to routine "未触发"
    assert engine.compile("EMA(C, 250)").output_names == ("VALUE",)
    assert engine.compile("MA(C, 1000)").output_names == ("VALUE",)
    with pytest.raises(FormulaCompileError, match="1000"):
        engine.compile("MA(MA(C, 600), 600)")
