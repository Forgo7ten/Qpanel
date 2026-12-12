"""Minimal, strictly low-frequency, silent-fallback AKShare auxiliary adapter."""

from __future__ import annotations

import asyncio
from datetime import date


class AkshareAuxAdapter:
    """Used exclusively for annual trading calendar sync & truncated ETF full-name completion.

    Never participates in intraday or EOD K-line / quote loops. Any failure degrades silently.
    """

    def __init__(self, *, enabled: bool = True, timeout_sec: float = 20.0) -> None:
        self._enabled = enabled
        self._timeout_sec = timeout_sec

    async def fetch_etf_full_names(self) -> dict[str, str]:
        if not self._enabled:
            return {}

        def _load() -> dict[str, str]:
            import akshare as ak  # type: ignore[import-not-found]

            df = ak.fund_etf_spot_em()
            mapping: dict[str, str] = {}
            for _, row in df.iterrows():
                code = str(row.get("代码", "")).strip()
                name = str(row.get("名称", "")).strip()
                if code and name:
                    mapping[code] = name
            return mapping

        try:
            return await asyncio.wait_for(asyncio.to_thread(_load), timeout=self._timeout_sec)
        except Exception:
            return {}

    async def fetch_annual_open_dates(self, year: int) -> set[date] | None:
        if not self._enabled:
            return None

        def _load() -> set[date]:
            import akshare as ak  # type: ignore[import-not-found]

            df = ak.tool_trade_date_hist_sina()
            dates: set[date] = set()
            for val in df["trade_date"]:
                d = val if isinstance(val, date) else date.fromisoformat(str(val)[:10])
                if d.year == year:
                    dates.add(d)
            return dates

        try:
            res = await asyncio.wait_for(asyncio.to_thread(_load), timeout=self._timeout_sec)
            return res if res else None
        except Exception:
            return None
