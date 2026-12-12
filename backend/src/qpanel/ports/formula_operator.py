"""Explicit pluggable contract (`Port`) for formula series operators and trend/slope estimators."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

import numpy as np
from numpy.typing import NDArray

FloatArray = NDArray[np.float64]


@dataclass(frozen=True, slots=True)
class EvalContext:
    open: FloatArray
    high: FloatArray
    low: FloatArray
    close: FloatArray
    volume: FloatArray
    amount: FloatArray
    ttm_yield: FloatArray
    avg_price: FloatArray = field(default_factory=lambda: np.zeros(0, dtype=np.float64))

    @property
    def length(self) -> int:
        return int(self.close.shape[0])


class FormulaOperator(Protocol):
    """Pluggable operator contract allowing drop-in replacement of MA, PMA, CROSS_ETA, etc."""

    name: str
    aliases: tuple[str, ...]
    min_args: int
    max_args: int

    def estimate_lookback(
        self, child_lookbacks: tuple[int, ...], literal_args: tuple[float | None, ...]
    ) -> int: ...

    def evaluate(self, ctx: EvalContext, *args: FloatArray) -> FloatArray: ...
