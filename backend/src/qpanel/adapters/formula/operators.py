"""Modular NumPy vectorized operators for Tongdaxin/Tonghuashun MyLang, including PMA and CROSS_ETA."""

from __future__ import annotations

import numpy as np

from qpanel.core.clock import FLOAT_EPSILON
from qpanel.ports.formula_operator import EvalContext, FloatArray, FormulaOperator


def _scalar_int(arr: FloatArray, name: str, *, min_val: int = 1, max_val: int = 1000) -> int:
    if arr.size == 0:
        return min_val
    val = float(arr[-1])
    if not np.isfinite(val):
        raise ValueError(f"算子 {name} 的周期参数无效")
    ival = int(round(val))
    if ival < min_val or ival > max_val:
        raise ValueError(f"算子 {name} 的周期参数须在 {min_val}~{max_val} 之间（当前为 {ival}）")
    return ival


def _scalar_float(arr: FloatArray, default: float) -> float:
    if arr.size == 0 or not np.isfinite(arr[-1]):
        return default
    return float(arr[-1])


def calc_sma_simple(x: FloatArray, n: int) -> FloatArray:
    """Tongdaxin MA(X, N): simple moving average over window N."""
    length = x.shape[0]
    out = np.full(length, np.nan, dtype=np.float64)
    if length < n or n <= 0:
        return out
    if n == 1:
        return x.copy()
    with np.errstate(divide="ignore", invalid="ignore"):
        windows = np.lib.stride_tricks.sliding_window_view(x, n)
        out[n - 1 :] = np.mean(windows, axis=-1)
    return out


def calc_pma(x: FloatArray, n: int) -> FloatArray:
    """Projected next-period MA assuming next close equals current close: (SUM(X, N-1) + X) / N."""
    length = x.shape[0]
    out = np.full(length, np.nan, dtype=np.float64)
    if length < max(1, n - 1) or n <= 0:
        return out
    if n == 1:
        return x.copy()
    with np.errstate(divide="ignore", invalid="ignore"):
        windows = np.lib.stride_tricks.sliding_window_view(x, n - 1)
        sums = np.sum(windows, axis=-1)
        out[n - 2 :] = (sums + x[n - 2 :]) / float(n)
    return out


def calc_ema(x: FloatArray, n: int) -> FloatArray:
    """Tongdaxin EMA(X, N): alpha = 2 / (N + 1), seeded at first finite value."""
    length = x.shape[0]
    out = np.full(length, np.nan, dtype=np.float64)
    if n <= 0:
        return out
    alpha = 2.0 / (n + 1.0)
    prev = np.nan
    for i in range(length):
        v = x[i]
        if not np.isfinite(v):
            continue
        if not np.isfinite(prev):
            prev = v
        else:
            prev = alpha * v + (1.0 - alpha) * prev
        out[i] = prev
    return out


def calc_tdx_sma(x: FloatArray, n: int, m: int) -> FloatArray:
    """Tongdaxin SMA(X, N, M): Y = (M*X + (N-M)*Y') / N, requiring 1 <= M <= N."""
    if m > n:
        raise ValueError(f"算子 SMA 的权重参数 M({m}) 不能大于周期 N({n})")
    length = x.shape[0]
    out = np.full(length, np.nan, dtype=np.float64)
    if n <= 0 or m <= 0:
        return out
    weight = float(m) / float(n)
    prev = np.nan
    for i in range(length):
        v = x[i]
        if not np.isfinite(v):
            continue
        if not np.isfinite(prev):
            prev = v
        else:
            prev = weight * v + (1.0 - weight) * prev
        out[i] = prev
    return out


def calc_wma(x: FloatArray, n: int) -> FloatArray:
    length = x.shape[0]
    out = np.full(length, np.nan, dtype=np.float64)
    if length < n or n <= 0:
        return out
    weights = np.arange(1, n + 1, dtype=np.float64)
    denom = float(weights.sum())
    windows = np.lib.stride_tricks.sliding_window_view(x, n)
    out[n - 1 :] = np.dot(windows, weights) / denom
    return out


def calc_sample_std(x: FloatArray, n: int, *, ddof: int = 1) -> FloatArray:
    """Tongdaxin STD(X, N) uses sample standard deviation (ddof=1); STDP uses ddof=0."""
    length = x.shape[0]
    out = np.full(length, np.nan, dtype=np.float64)
    if length < n or n <= 0:
        return out
    if n == 1:
        return np.where(np.isfinite(x), 0.0, np.nan)
    with np.errstate(divide="ignore", invalid="ignore"):
        windows = np.lib.stride_tricks.sliding_window_view(x, n)
        out[n - 1 :] = np.std(windows, axis=-1, ddof=ddof)
    return out


def calc_slope(x: FloatArray, n: int) -> FloatArray:
    """Tongdaxin SLOPE(X, N): ordinary least-squares linear regression slope over N bars."""
    length = x.shape[0]
    out = np.full(length, np.nan, dtype=np.float64)
    if n < 2 or length < n:
        return out
    t = np.arange(n, dtype=np.float64)
    t_centered = t - t.mean()
    denom = float(np.dot(t_centered, t_centered))
    if denom <= FLOAT_EPSILON:
        return out
    windows = np.lib.stride_tricks.sliding_window_view(x, n)
    out[n - 1 :] = np.dot(windows, t_centered) / denom
    return out


def calc_cross_eta(
    series_a: FloatArray,
    series_b: FloatArray,
    slope_window: int = 5,
    max_gap_pct: float = 6.0,
) -> FloatArray:
    """Pluggable linear-convergence estimator: bars needed for A to cross above B at recent M-bar slope."""
    with np.errstate(divide="ignore", invalid="ignore"):
        gap = series_b - series_a
        speed = -calc_slope(gap, max(2, slope_window))
        b_abs = np.abs(series_b)
        rel_ok = np.where(
            b_abs > FLOAT_EPSILON,
            (gap / b_abs) * 100.0 <= (max_gap_pct + FLOAT_EPSILON),
            True,
        )
        valid = (
            np.isfinite(gap)
            & np.isfinite(speed)
            & (gap > FLOAT_EPSILON)
            & (speed > FLOAT_EPSILON)
            & rel_ok
        )
        eta = np.where(valid, gap / speed, np.nan)
    return eta


class _FnOperator:
    def __init__(
        self,
        name: str,
        fn,
        *,
        min_args: int,
        max_args: int,
        aliases: tuple[str, ...] = (),
        lookback_fn=None,
    ) -> None:
        self.name = name
        self.aliases = aliases
        self.min_args = min_args
        self.max_args = max_args
        self._fn = fn
        self._lookback_fn = lookback_fn

    def estimate_lookback(
        self, child_lookbacks: tuple[int, ...], literal_args: tuple[float | None, ...]
    ) -> int:
        base = max(child_lookbacks, default=2)
        if self._lookback_fn is not None:
            return int(self._lookback_fn(base, literal_args))
        return base

    def evaluate(self, ctx: EvalContext, *args: FloatArray) -> FloatArray:
        return self._fn(ctx, *args)


def _op_ref(_ctx: EvalContext, x: FloatArray, n_arr: FloatArray) -> FloatArray:
    n = _scalar_int(n_arr, "REF", min_val=0, max_val=1000)
    if n == 0:
        return x.copy()
    out = np.full(x.shape[0], np.nan, dtype=np.float64)
    if n < x.shape[0]:
        out[n:] = x[:-n]
    return out


def _op_hhv(_ctx: EvalContext, x: FloatArray, n_arr: FloatArray) -> FloatArray:
    n = _scalar_int(n_arr, "HHV")
    out = np.full(x.shape[0], np.nan, dtype=np.float64)
    if x.shape[0] >= n:
        windows = np.lib.stride_tricks.sliding_window_view(x, n)
        out[n - 1 :] = np.max(windows, axis=-1)
    return out


def _op_llv(_ctx: EvalContext, x: FloatArray, n_arr: FloatArray) -> FloatArray:
    n = _scalar_int(n_arr, "LLV")
    out = np.full(x.shape[0], np.nan, dtype=np.float64)
    if x.shape[0] >= n:
        windows = np.lib.stride_tricks.sliding_window_view(x, n)
        out[n - 1 :] = np.min(windows, axis=-1)
    return out


def _op_sum(_ctx: EvalContext, x: FloatArray, n_arr: FloatArray) -> FloatArray:
    n = _scalar_int(n_arr, "SUM", min_val=0, max_val=1000)
    if n == 0:
        finite_mask = np.isfinite(x)
        if not np.any(finite_mask):
            return np.full(x.shape[0], np.nan, dtype=np.float64)
        first_valid = int(np.argmax(finite_mask))
        out = np.nancumsum(x)
        out[:first_valid] = np.nan
        return out
    out = np.full(x.shape[0], np.nan, dtype=np.float64)
    if x.shape[0] >= n:
        windows = np.lib.stride_tricks.sliding_window_view(x, n)
        out[n - 1 :] = np.sum(windows, axis=-1)
    return out


def _op_std(_ctx: EvalContext, x: FloatArray, n_arr: FloatArray) -> FloatArray:
    n = _scalar_int(n_arr, "STD")
    return calc_sample_std(x, n, ddof=1)


def _op_stdp(_ctx: EvalContext, x: FloatArray, n_arr: FloatArray) -> FloatArray:
    n = _scalar_int(n_arr, "STDP")
    return calc_sample_std(x, n, ddof=0)


def _op_avedev(_ctx: EvalContext, x: FloatArray, n_arr: FloatArray) -> FloatArray:
    n = _scalar_int(n_arr, "AVEDEV")
    out = np.full(x.shape[0], np.nan, dtype=np.float64)
    if x.shape[0] >= n:
        windows = np.lib.stride_tricks.sliding_window_view(x, n)
        means = np.mean(windows, axis=-1, keepdims=True)
        out[n - 1 :] = np.mean(np.abs(windows - means), axis=-1)
    return out


def _op_cross(_ctx: EvalContext, a: FloatArray, b: FloatArray) -> FloatArray:
    """Tongdaxin CROSS(A, B): previous A <= B (with epsilon) and current A > B + epsilon."""
    out = np.full(a.shape[0], np.nan, dtype=np.float64)
    if a.shape[0] < 2:
        return out
    prev_le = (a[:-1] - b[:-1]) <= FLOAT_EPSILON
    curr_gt = (a[1:] - b[1:]) > FLOAT_EPSILON
    valid = np.isfinite(a[:-1]) & np.isfinite(b[:-1]) & np.isfinite(a[1:]) & np.isfinite(b[1:])
    out[1:] = np.where(valid, np.where(prev_le & curr_gt, 1.0, 0.0), np.nan)
    return out


def _op_longcross(_ctx: EvalContext, a: FloatArray, b: FloatArray, n_arr: FloatArray) -> FloatArray:
    n = _scalar_int(n_arr, "LONGCROSS")
    out = np.full(a.shape[0], np.nan, dtype=np.float64)
    if a.shape[0] <= n:
        return out
    valid_pair = np.isfinite(a) & np.isfinite(b)
    below = np.where(valid_pair, ((a - b) <= FLOAT_EPSILON).astype(np.float64), np.nan)
    windows = np.lib.stride_tricks.sliding_window_view(below[:-1], n)
    win_valid = np.all(np.isfinite(windows), axis=-1) & valid_pair[n:]
    all_below = np.all(windows > 0.5, axis=-1)
    curr_gt = (a[n:] - b[n:]) > FLOAT_EPSILON
    out[n:] = np.where(win_valid, np.where(all_below & curr_gt, 1.0, 0.0), np.nan)
    return out


def _op_if(_ctx: EvalContext, cond: FloatArray, t_val: FloatArray, f_val: FloatArray) -> FloatArray:
    valid = np.isfinite(cond)
    truthy = valid & (np.abs(cond) > FLOAT_EPSILON)
    return np.where(valid, np.where(truthy, t_val, f_val), np.nan)


def _op_count(_ctx: EvalContext, cond: FloatArray, n_arr: FloatArray) -> FloatArray:
    n = _scalar_int(n_arr, "COUNT")
    flags = np.where(np.isfinite(cond), (np.abs(cond) > FLOAT_EPSILON).astype(np.float64), np.nan)
    out = np.full(cond.shape[0], np.nan, dtype=np.float64)
    if cond.shape[0] >= n:
        windows = np.lib.stride_tricks.sliding_window_view(flags, n)
        out[n - 1 :] = np.sum(windows, axis=-1)
    return out


def _op_every(_ctx: EvalContext, cond: FloatArray, n_arr: FloatArray) -> FloatArray:
    n = _scalar_int(n_arr, "EVERY")
    cnt = _op_count(_ctx, cond, n_arr)
    return np.where(np.isfinite(cnt), np.where(cnt >= n - 0.5, 1.0, 0.0), np.nan)


def _op_exist(_ctx: EvalContext, cond: FloatArray, n_arr: FloatArray) -> FloatArray:
    cnt = _op_count(_ctx, cond, n_arr)
    return np.where(np.isfinite(cnt), np.where(cnt >= 1.0 - FLOAT_EPSILON, 1.0, 0.0), np.nan)


def _op_barslast(_ctx: EvalContext, cond: FloatArray) -> FloatArray:
    out = np.full(cond.shape[0], np.nan, dtype=np.float64)
    last_idx = -1
    for i in range(cond.shape[0]):
        if np.isfinite(cond[i]) and abs(cond[i]) > FLOAT_EPSILON:
            last_idx = i
        if last_idx >= 0:
            out[i] = float(i - last_idx)
    return out


def _op_dma(_ctx: EvalContext, x: FloatArray, a_arr: FloatArray) -> FloatArray:
    out = np.full(x.shape[0], np.nan, dtype=np.float64)
    prev = np.nan
    for i in range(x.shape[0]):
        v = x[i]
        a = a_arr[i] if a_arr.shape[0] == x.shape[0] else a_arr[-1]
        if not (np.isfinite(v) and np.isfinite(a)):
            continue
        weight = min(1.0, max(0.0, float(a)))
        prev = v if not np.isfinite(prev) else (weight * v + (1.0 - weight) * prev)
        out[i] = prev
    return out


class OperatorRegistry:
    """Pluggable registry holding all MyLang operators and custom estimator plugins."""

    def __init__(self) -> None:
        self._ops: dict[str, FormulaOperator] = {}

    def register(self, operator: FormulaOperator) -> None:
        self._ops[operator.name.upper()] = operator
        for alias in operator.aliases:
            self._ops[alias.upper()] = operator

    def get(self, name: str) -> FormulaOperator | None:
        return self._ops.get(name.upper())

    def names(self) -> list[str]:
        return sorted(self._ops.keys())


def create_default_operator_registry() -> OperatorRegistry:
    reg = OperatorRegistry()

    def _win_lb(mult: int = 1, arg_idx: int = 1):
        def _calc(base: int, lits: tuple[float | None, ...]) -> int:
            n = int(lits[arg_idx]) if len(lits) > arg_idx and lits[arg_idx] is not None else 20
            return base + max(2, n * mult)

        return _calc

    reg.register(
        _FnOperator(
            "MA",
            lambda _c, x, n: calc_sma_simple(x, _scalar_int(n, "MA")),
            min_args=2,
            max_args=2,
            lookback_fn=_win_lb(1),
        )
    )
    reg.register(
        _FnOperator(
            "PMA",
            lambda _c, x, n: calc_pma(x, _scalar_int(n, "PMA")),
            min_args=2,
            max_args=2,
            aliases=("PROJ_MA",),
            lookback_fn=_win_lb(1),
        )
    )
    reg.register(
        _FnOperator(
            "EMA",
            lambda _c, x, n: calc_ema(x, _scalar_int(n, "EMA")),
            min_args=2,
            max_args=2,
            aliases=("EXPMA",),
            lookback_fn=_win_lb(4),
        )
    )
    reg.register(
        _FnOperator(
            "SMA",
            lambda _c, x, n, m: calc_tdx_sma(x, _scalar_int(n, "SMA"), _scalar_int(m, "SMA")),
            min_args=3,
            max_args=3,
            lookback_fn=_win_lb(4),
        )
    )
    reg.register(
        _FnOperator(
            "WMA",
            lambda _c, x, n: calc_wma(x, _scalar_int(n, "WMA")),
            min_args=2,
            max_args=2,
            lookback_fn=_win_lb(1),
        )
    )
    reg.register(
        _FnOperator(
            "DMA",
            _op_dma,
            min_args=2,
            max_args=2,
            lookback_fn=lambda base, lits: base
            + (int(4.0 / max(0.01, float(lits[1]))) if len(lits) > 1 and lits[1] else 80),
        )
    )
    reg.register(
        _FnOperator(
            "SLOPE",
            lambda _c, x, n: calc_slope(x, _scalar_int(n, "SLOPE", min_val=2)),
            min_args=2,
            max_args=2,
            lookback_fn=_win_lb(1),
        )
    )
    reg.register(
        _FnOperator(
            "CROSS_ETA",
            lambda _c, a, b, *rest: calc_cross_eta(
                a,
                b,
                slope_window=_scalar_int(rest[0], "CROSS_ETA", min_val=2, max_val=60) if len(rest) >= 1 else 5,
                max_gap_pct=_scalar_float(rest[1], 6.0) if len(rest) >= 2 else 6.0,
            ),
            min_args=2,
            max_args=4,
            lookback_fn=lambda base, lits: base
            + (int(lits[2]) if len(lits) > 2 and lits[2] is not None else 5)
            + 5,
        )
    )
    reg.register(_FnOperator("REF", _op_ref, min_args=2, max_args=2, lookback_fn=_win_lb(1)))
    reg.register(_FnOperator("HHV", _op_hhv, min_args=2, max_args=2, lookback_fn=_win_lb(1)))
    reg.register(_FnOperator("LLV", _op_llv, min_args=2, max_args=2, lookback_fn=_win_lb(1)))
    reg.register(_FnOperator("SUM", _op_sum, min_args=2, max_args=2, lookback_fn=_win_lb(1)))
    reg.register(_FnOperator("STD", _op_std, min_args=2, max_args=2, lookback_fn=_win_lb(1)))
    reg.register(_FnOperator("STDP", _op_stdp, min_args=2, max_args=2, lookback_fn=_win_lb(1)))
    reg.register(_FnOperator("AVEDEV", _op_avedev, min_args=2, max_args=2, lookback_fn=_win_lb(1)))
    reg.register(
        _FnOperator(
            "CROSS",
            _op_cross,
            min_args=2,
            max_args=2,
            lookback_fn=lambda base, _lits: base + 2,
        )
    )
    reg.register(
        _FnOperator(
            "LONGCROSS",
            _op_longcross,
            min_args=3,
            max_args=3,
            lookback_fn=_win_lb(1, arg_idx=2),
        )
    )
    reg.register(_FnOperator("IF", _op_if, min_args=3, max_args=3, aliases=("IFF",)))
    reg.register(_FnOperator("COUNT", _op_count, min_args=2, max_args=2, lookback_fn=_win_lb(1)))
    reg.register(_FnOperator("EVERY", _op_every, min_args=2, max_args=2, lookback_fn=_win_lb(1)))
    reg.register(_FnOperator("EXIST", _op_exist, min_args=2, max_args=2, lookback_fn=_win_lb(1)))
    reg.register(
        _FnOperator(
            "BARSLAST",
            _op_barslast,
            min_args=1,
            max_args=1,
            lookback_fn=lambda base, _lits: base + 250,
        )
    )
    reg.register(
        _FnOperator(
            "ABS",
            lambda _c, x: np.abs(x),
            min_args=1,
            max_args=1,
        )
    )
    reg.register(
        _FnOperator(
            "MAX",
            lambda _c, a, b: np.maximum(a, b),
            min_args=2,
            max_args=2,
        )
    )
    reg.register(
        _FnOperator(
            "MIN",
            lambda _c, a, b: np.minimum(a, b),
            min_args=2,
            max_args=2,
        )
    )
    reg.register(
        _FnOperator(
            "ROUND",
            lambda _c, x, *rest: np.round(
                x, _scalar_int(rest[0], "ROUND", min_val=0, max_val=8) if rest else 0
            ),
            min_args=1,
            max_args=2,
            aliases=("ROUND2",),
        )
    )
    reg.register(
        _FnOperator(
            "SQRT",
            lambda _c, x: np.sqrt(np.where(x >= -FLOAT_EPSILON, np.maximum(x, 0.0), np.nan)),
            min_args=1,
            max_args=1,
        )
    )
    return reg
