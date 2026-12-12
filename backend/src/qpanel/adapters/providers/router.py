"""Multi-market capability router decoupling business sync services from concrete data providers."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import date

from qpanel.adapters.providers.translator import make_pinyin_abbr
from qpanel.domain.models import (
    AdjustMode,
    DividendRecord,
    KlineBarData,
    Market,
    QuoteTick,
    SecurityMeta,
    Timeframe,
    parse_security_uid,
)
from qpanel.ports.market_data import (
    AuxiliaryDataProvider,
    MarketDataProvider,
    ProviderUnavailableError,
)


class MarketDataRouter:
    """Routes market-data operations by security market prefix (`SH/SZ/BJ` -> TDX, extensible to `HK/US`)."""

    def __init__(self, aux_provider: AuxiliaryDataProvider | None = None) -> None:
        self._providers: dict[Market, MarketDataProvider] = {}
        self._unique_providers: list[MarketDataProvider] = []
        self._aux = aux_provider

    def register_provider(self, markets: Iterable[Market], provider: MarketDataProvider) -> None:
        for mkt in markets:
            self._providers[mkt] = provider
        if provider not in self._unique_providers:
            self._unique_providers.append(provider)

    def get_provider(self, market: Market) -> MarketDataProvider:
        provider = self._providers.get(market)
        if provider is None:
            raise ProviderUnavailableError(f"No MarketDataProvider registered for market {market.value}")
        return provider

    async def fetch_all_catalogs(self) -> list[SecurityMeta]:
        all_items: list[SecurityMeta] = []
        etf_names = await self._aux.fetch_etf_full_names() if self._aux else {}
        for provider in self._unique_providers:
            catalog = await provider.fetch_security_catalog()
            for item in catalog:
                if item.asset_type.value == "ETF" and item.code in etf_names:
                    longer = etf_names[item.code]
                    if len(longer) > len(item.name):
                        item = SecurityMeta(
                            security_uid=item.security_uid,
                            market=item.market,
                            code=item.code,
                            name=longer,
                            asset_type=item.asset_type,
                            pinyin_abbr=make_pinyin_abbr(longer),
                            is_active=item.is_active,
                        )
                all_items.append(item)
        return all_items

    async def fetch_quotes(self, security_uids: Sequence[str]) -> dict[str, QuoteTick]:
        grouped = self._group_by_provider(security_uids)
        merged: dict[str, QuoteTick] = {}
        for provider, uids in grouped.items():
            batch = await provider.fetch_quotes(uids)
            merged.update(batch)
        return merged

    async def fetch_klines(
        self,
        security_uids: Sequence[str],
        *,
        timeframe: Timeframe,
        adjust_mode: AdjustMode,
        count: int,
    ) -> dict[str, Sequence[KlineBarData]]:
        grouped = self._group_by_provider(security_uids)
        merged: dict[str, Sequence[KlineBarData]] = {}
        for provider, uids in grouped.items():
            batch = await provider.fetch_klines(
                uids, timeframe=timeframe, adjust_mode=adjust_mode, count=count
            )
            merged.update(batch)
        return merged

    async def fetch_dividends(self, security_uid: str) -> tuple[str, Sequence[DividendRecord]]:
        market, _, canonical = parse_security_uid(security_uid)
        return await self.get_provider(market).fetch_dividends(canonical)

    async def is_trading_day(self, market: Market, cal_date: date) -> bool | None:
        provider = self._providers.get(market)
        if provider is None:
            return None
        return await provider.is_trading_day(market, cal_date)

    async def fetch_annual_open_dates(self, year: int) -> set[date] | None:
        return await self._aux.fetch_annual_open_dates(year) if self._aux else None

    async def aclose(self) -> None:
        for provider in self._unique_providers:
            await provider.aclose()

    def _group_by_provider(self, security_uids: Sequence[str]) -> dict[MarketDataProvider, list[str]]:
        grouped: dict[MarketDataProvider, list[str]] = defaultdict(list)
        for raw in dict.fromkeys(security_uids):
            try:
                market, _, canonical = parse_security_uid(raw)
            except Exception:
                continue
            provider = self._providers.get(market)
            if provider is not None:
                grouped[provider].append(canonical)
        return grouped
