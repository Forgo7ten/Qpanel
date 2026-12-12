"""Watchlist groups, multi-group securities, user formulas, and completely customizable dynamic columns."""

from __future__ import annotations

import asyncio
import math
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from qpanel.adapters.formula import FormulaCompileError
from qpanel.adapters.providers.translator import make_pinyin_abbr
from qpanel.core.clock import finite_or_none, sanitize_json_payload
from qpanel.db.models import Security, TableColumn, User, UserFormula, WatchGroup, WatchItem
from qpanel.domain.models import (
    AdjustMode,
    AssetType,
    ColumnAdjustPolicy,
    Timeframe,
    UserRole,
    infer_price_decimals,
    parse_security_uid,
)
from qpanel.services.auth_service import AuthenticatedUser, AuthService
from qpanel.services.indicator_service import IndicatorService
from qpanel.services.sync_service import SyncService

ALLOWED_BUILTIN_INDICATORS = {"MA", "PMA", "MACD", "BOLL", "RSI", "KDJ", "TTM_YIELD"}
MAX_COLUMNS_PER_VIEW = 40

DEFAULT_INITIAL_GROUPS: tuple[str, ...] = ("持仓", "自选")
DEFAULT_INITIAL_SECURITIES: tuple[tuple[str, str], ...] = (
    ("SH.000001", "上证指数"),
    ("SH.000688", "科创50"),
    ("SH.000300", "沪深300"),
)

DEFAULT_INITIAL_COLUMNS: tuple[dict[str, Any], ...] = (
    {
        "column_type": "BUILTIN",
        "indicator_key": "TTM_YIELD",
        "display_name": "股息率(TTM)",
        "timeframe": "1d",
        "adjust_policy": "none",
        "params": {},
    },
    {
        "column_type": "BUILTIN",
        "indicator_key": "MA",
        "display_name": "日线 MA5",
        "timeframe": "1d",
        "adjust_policy": "INHERIT",
        "params": {"period": 5},
    },
    {
        "column_type": "BUILTIN",
        "indicator_key": "MA",
        "display_name": "日线 MA60",
        "timeframe": "1d",
        "adjust_policy": "INHERIT",
        "params": {"period": 60},
    },
    {
        "column_type": "BUILTIN",
        "indicator_key": "MA",
        "display_name": "日线 MA120",
        "timeframe": "1d",
        "adjust_policy": "INHERIT",
        "params": {"period": 120},
    },
    {
        "column_type": "BUILTIN",
        "indicator_key": "MACD",
        "display_name": "日线 MACD",
        "timeframe": "1d",
        "adjust_policy": "INHERIT",
        "params": {"fast": 12, "slow": 26, "signal": 9},
    },
    {
        "column_type": "BUILTIN",
        "indicator_key": "BOLL",
        "display_name": "日线 BOLL20",
        "timeframe": "1d",
        "adjust_policy": "INHERIT",
        "params": {"period": 20, "mult": 2.0},
    },
)


def _format_builtin_column_name(
    indicator_key: str, tf: Timeframe, params: dict[str, Any]
) -> str:
    ind = indicator_key.upper()
    if ind == "TTM_YIELD":
        return "股息率(TTM)"
    tf_cn = {"1d": "日线", "1w": "周线", "1M": "月线"}[tf.value]
    if ind in ("MA", "PMA", "RSI"):
        p = int(params.get("period", 20))
        return f"{tf_cn} {ind}{p}"
    if ind == "BOLL":
        p = int(params.get("period", 20))
        mult = float(params.get("mult", 2.0))
        if abs(mult - 2.0) < 1e-6:
            return f"{tf_cn} BOLL{p}"
        return f"{tf_cn} BOLL({p},{mult:g})"
    if ind == "MACD":
        fast = int(params.get("fast", 12))
        slow = int(params.get("slow", 26))
        signal = int(params.get("signal", 9))
        if (fast, slow, signal) == (12, 26, 9):
            return f"{tf_cn} MACD"
        return f"{tf_cn} MACD({fast},{slow},{signal})"
    if ind == "KDJ":
        n = int(params.get("n", 9))
        m1 = int(params.get("m1", 3))
        m2 = int(params.get("m2", 3))
        if (n, m1, m2) == (9, 3, 3):
            return f"{tf_cn} KDJ"
        return f"{tf_cn} KDJ({n},{m1},{m2})"
    return f"{tf_cn} {ind}"


class WatchlistError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _validate_builtin_params(indicator_key: str, raw_params: dict[str, Any] | None) -> dict[str, Any]:
    key = indicator_key.upper()
    if key not in ALLOWED_BUILTIN_INDICATORS:
        raise WatchlistError("INVALID_INDICATOR", f"不支持的内置指标类型: {indicator_key}")
    p = dict(raw_params or {})

    def _int_bound(field: str, default: int, lo: int = 1, hi: int = 1000) -> int:
        val = p.get(field, default)
        try:
            ival = int(val)
        except (TypeError, ValueError) as exc:
            raise WatchlistError("INVALID_PARAMS", f"指标参数 {field} 必须为整数") from exc
        if ival < lo or ival > hi:
            raise WatchlistError("INVALID_PARAMS", f"指标参数 {field} 须在 {lo}~{hi} 之间")
        return ival

    if key in ("MA", "PMA"):
        return {"period": _int_bound("period", 20)}
    if key == "RSI":
        return {"period": _int_bound("period", 14)}
    if key == "BOLL":
        period = _int_bound("period", 20, lo=2, hi=1000)
        try:
            mult = float(p.get("mult", 2.0))
        except (TypeError, ValueError) as exc:
            raise WatchlistError("INVALID_PARAMS", "BOLL 倍数参数 mult 必须为数值") from exc
        if not math.isfinite(mult) or mult < 0.1 or mult > 20.0:
            raise WatchlistError("INVALID_PARAMS", "BOLL 倍数参数 mult 须在 0.1~20.0 之间")
        return {"period": period, "mult": round(mult, 2)}
    if key == "MACD":
        fast = _int_bound("fast", 12, lo=1, hi=500)
        slow = _int_bound("slow", 26, lo=2, hi=1000)
        signal = _int_bound("signal", 9, lo=1, hi=500)
        if fast >= slow:
            raise WatchlistError("INVALID_PARAMS", "MACD 快线周期 fast 必须小于慢线周期 slow")
        return {"fast": fast, "slow": slow, "signal": signal}
    if key == "KDJ":
        return {
            "n": _int_bound("n", 9, lo=2, hi=500),
            "m1": _int_bound("m1", 3, lo=1, hi=200),
            "m2": _int_bound("m2", 3, lo=1, hi=200),
        }
    return {}


class WatchlistService:
    """Manages user watchlists, tab groups, custom formulas, and arbitrary drag-reorderable columns."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        auth_service: AuthService,
        sync_service: SyncService,
        indicator_service: IndicatorService,
    ) -> None:
        self._session_factory = session_factory
        self._auth = auth_service
        self._sync = sync_service
        self._indicators = indicator_service
        self._init_locks: dict[int, asyncio.Lock] = {}

    async def ensure_user_workspace_initialized(self, user_id: int) -> None:
        """Seed initial default groups, benchmark indices, and columns once for a brand-new user."""
        lock = self._init_locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            await self._ensure_user_workspace_initialized_locked(user_id)

    async def _ensure_user_workspace_initialized_locked(self, user_id: int) -> None:
        seeded_uids: list[str] = []
        async with self._session_factory() as session:
            user = await session.get(User, user_id)
            if user is None:
                return
            prefs = dict(user.preferences_json or {})
            if prefs.get("workspace_seeded"):
                return
            col_count = int(
                (
                    await session.scalar(
                        select(func.count())
                        .select_from(TableColumn)
                        .where(TableColumn.user_id == user_id)
                    )
                )
                or 0
            )
            if col_count == 0:
                for idx, spec in enumerate(DEFAULT_INITIAL_COLUMNS):
                    session.add(
                        TableColumn(
                            user_id=user_id,
                            group_id=None,
                            column_type=spec["column_type"],
                            indicator_key=spec["indicator_key"],
                            display_name=spec["display_name"],
                            timeframe=spec["timeframe"],
                            adjust_policy=spec["adjust_policy"],
                            params_json=spec["params"],
                            sort_order=idx,
                        )
                    )

            group_count = int(
                (
                    await session.scalar(
                        select(func.count())
                        .select_from(WatchGroup)
                        .where(WatchGroup.user_id == user_id)
                    )
                )
                or 0
            )
            zixuan_group: WatchGroup | None = None
            if group_count == 0:
                for g_idx, g_name in enumerate(DEFAULT_INITIAL_GROUPS):
                    grp = WatchGroup(
                        user_id=user_id,
                        name=g_name,
                        use_custom_columns=False,
                        sort_order=g_idx,
                    )
                    session.add(grp)
                    if g_name == "自选":
                        zixuan_group = grp
                await session.flush()
            else:
                zixuan_group = await session.scalar(
                    select(WatchGroup).where(
                        WatchGroup.user_id == user_id, WatchGroup.name == "自选"
                    )
                )

            item_count = int(
                (
                    await session.scalar(
                        select(func.count())
                        .select_from(WatchItem)
                        .where(WatchItem.user_id == user_id)
                    )
                )
                or 0
            )
            if item_count == 0:
                default_gids = [zixuan_group.id] if zixuan_group is not None else []
                for s_idx, (uid, fallback_name) in enumerate(DEFAULT_INITIAL_SECURITIES):
                    market, code, norm_uid = parse_security_uid(uid)
                    sec = await session.scalar(
                        select(Security).where(Security.security_uid == norm_uid)
                    )
                    if sec is None:
                        sec = Security(
                            security_uid=norm_uid,
                            market=market.value,
                            code=code,
                            name=fallback_name,
                            pinyin_abbr=make_pinyin_abbr(fallback_name),
                            asset_type=AssetType.INDEX.value,
                            is_active=True,
                        )
                        session.add(sec)
                        await session.flush()
                    session.add(
                        WatchItem(
                            user_id=user_id,
                            security_id=sec.id,
                            sort_order=s_idx,
                            group_ids_json=list(default_gids),
                            group_orders_json=(
                                {str(zixuan_group.id): s_idx}
                                if zixuan_group is not None
                                else {}
                            ),
                        )
                    )
                    seeded_uids.append(norm_uid)

            prefs["workspace_seeded"] = True
            user.preferences_json = prefs
            await session.commit()

        if seeded_uids:
            await asyncio.gather(
                *(self._sync.bootstrap_security_if_empty(uid) for uid in seeded_uids),
                return_exceptions=True,
            )

    async def list_groups(self, user_id: int) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(WatchGroup)
                    .where(WatchGroup.user_id == user_id)
                    .order_by(WatchGroup.sort_order.asc(), WatchGroup.id.asc())
                )
            ).all()
            items = (
                await session.scalars(select(WatchItem).where(WatchItem.user_id == user_id))
            ).all()
            total_count = len(items)
            counts_by_gid: dict[int, int] = {r.id: 0 for r in rows}
            for it in items:
                for gid in it.group_ids_json or []:
                    if gid in counts_by_gid:
                        counts_by_gid[gid] += 1

            return [
                {
                    "id": None,
                    "name": "全部",
                    "is_all": True,
                    "use_custom_columns": False,
                    "item_count": total_count,
                },
                *[
                    {
                        "id": r.id,
                        "name": r.name,
                        "is_all": False,
                        "use_custom_columns": r.use_custom_columns,
                        "sort_order": r.sort_order,
                        "item_count": counts_by_gid.get(r.id, 0),
                    }
                    for r in rows
                ],
            ]

    async def create_group(self, actor: AuthenticatedUser, name: str) -> dict[str, Any]:
        clean = name.strip()
        if not clean or len(clean) > 32:
            raise WatchlistError("INVALID_GROUP_NAME", "分组名称须在 1~32 个字符之间")
        if clean == "全部":
            raise WatchlistError("RESERVED_NAME", "“全部”为系统内置汇总标签")

        quotas = await self._auth.get_user_quotas()
        async with self._session_factory() as session:
            existing_count = int(
                (
                    await session.scalar(
                        select(func.count()).select_from(WatchGroup).where(WatchGroup.user_id == actor.id)
                    )
                )
                or 0
            )
            if actor.role != UserRole.ADMIN and existing_count >= quotas["max_groups"]:
                raise WatchlistError("QUOTA_EXCEEDED", f"分组数量已达上限（{quotas['max_groups']} 个）")

            dup = await session.scalar(
                select(WatchGroup).where(WatchGroup.user_id == actor.id, WatchGroup.name == clean)
            )
            if dup is not None:
                raise WatchlistError("DUPLICATE_GROUP", "同名分组已存在")

            max_sort = await session.scalar(
                select(func.max(WatchGroup.sort_order)).where(WatchGroup.user_id == actor.id)
            )
            next_order = (int(max_sort) + 1) if max_sort is not None else 0

            grp = WatchGroup(
                user_id=actor.id,
                name=clean,
                sort_order=next_order,
                use_custom_columns=False,
            )
            session.add(grp)
            await session.commit()
            return {
                "id": grp.id,
                "name": grp.name,
                "is_all": False,
                "use_custom_columns": grp.use_custom_columns,
                "sort_order": grp.sort_order,
                "item_count": 0,
            }

    async def update_group(
        self,
        actor: AuthenticatedUser,
        group_id: int,
        *,
        name: str | None = None,
        use_custom_columns: bool | None = None,
    ) -> dict[str, Any]:
        async with self._session_factory() as session:
            grp = await session.scalar(
                select(WatchGroup).where(WatchGroup.id == group_id, WatchGroup.user_id == actor.id)
            )
            if grp is None:
                raise WatchlistError("NOT_FOUND", "分组不存在")

            if name is not None:
                clean = name.strip()
                if not clean or len(clean) > 32 or clean == "全部":
                    raise WatchlistError("INVALID_GROUP_NAME", "无效的分组名称")
                dup = await session.scalar(
                    select(WatchGroup).where(
                        WatchGroup.user_id == actor.id,
                        WatchGroup.name == clean,
                        WatchGroup.id != group_id,
                    )
                )
                if dup is not None:
                    raise WatchlistError("DUPLICATE_GROUP", "同名分组已存在")
                grp.name = clean

            if use_custom_columns is not None and use_custom_columns != grp.use_custom_columns:
                grp.use_custom_columns = use_custom_columns
                if use_custom_columns:
                    existing_grp_cols = int(
                        (
                            await session.scalar(
                                select(func.count())
                                .select_from(TableColumn)
                                .where(
                                    TableColumn.user_id == actor.id,
                                    TableColumn.group_id == group_id,
                                )
                            )
                        )
                        or 0
                    )
                    if existing_grp_cols == 0:
                        global_cols = (
                            await session.scalars(
                                select(TableColumn)
                                .where(TableColumn.user_id == actor.id, TableColumn.group_id.is_(None))
                                .order_by(TableColumn.sort_order.asc(), TableColumn.id.asc())
                            )
                        ).all()
                        for idx, gc in enumerate(global_cols):
                            session.add(
                                TableColumn(
                                    user_id=actor.id,
                                    group_id=group_id,
                                    column_type=gc.column_type,
                                    indicator_key=gc.indicator_key,
                                    display_name=gc.display_name,
                                    timeframe=gc.timeframe,
                                    adjust_policy=gc.adjust_policy,
                                    params_json=dict(gc.params_json or {}),
                                    formula_id=gc.formula_id,
                                    sort_order=idx,
                                )
                            )

            items = (
                await session.scalars(select(WatchItem).where(WatchItem.user_id == actor.id))
            ).all()
            item_cnt = sum(1 for it in items if group_id in (it.group_ids_json or []))
            await session.commit()
            return {
                "id": grp.id,
                "name": grp.name,
                "is_all": False,
                "use_custom_columns": grp.use_custom_columns,
                "sort_order": grp.sort_order,
                "item_count": item_cnt,
            }

    async def delete_group(self, actor: AuthenticatedUser, group_id: int) -> None:
        async with self._session_factory() as session:
            grp = await session.scalar(
                select(WatchGroup).where(WatchGroup.id == group_id, WatchGroup.user_id == actor.id)
            )
            if grp is None:
                return
            items = (
                await session.scalars(select(WatchItem).where(WatchItem.user_id == actor.id))
            ).all()
            gkey = str(group_id)
            for it in items:
                if group_id in (it.group_ids_json or []):
                    it.group_ids_json = [gid for gid in it.group_ids_json if gid != group_id]
                if gkey in (it.group_orders_json or {}):
                    next_orders = dict(it.group_orders_json)
                    next_orders.pop(gkey, None)
                    it.group_orders_json = next_orders
            await session.delete(grp)
            await session.commit()

    async def reorder_groups(self, actor: AuthenticatedUser, ordered_ids: list[int]) -> None:
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(WatchGroup)
                    .where(WatchGroup.user_id == actor.id)
                    .order_by(WatchGroup.sort_order.asc(), WatchGroup.id.asc())
                )
            ).all()
            by_id = {r.id: r for r in rows}
            seen: set[int] = set()
            next_idx = 0
            for gid in ordered_ids:
                if gid in by_id and gid not in seen:
                    by_id[gid].sort_order = next_idx
                    seen.add(gid)
                    next_idx += 1
            for r in rows:
                if r.id not in seen:
                    r.sort_order = next_idx
                    next_idx += 1
            await session.commit()

    async def add_watch_item(
        self,
        actor: AuthenticatedUser,
        security_uid: str,
        group_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        sec_meta = await self._sync.get_or_register_security(security_uid)
        quotas = await self._auth.get_user_quotas()
        target_gids = list(dict.fromkeys(int(g) for g in (group_ids or []) if g is not None))

        async with self._session_factory() as session:
            sec = await session.scalar(
                select(Security).where(Security.security_uid == sec_meta.security_uid)
            )
            assert sec is not None
            valid_gids = set(
                (
                    await session.scalars(
                        select(WatchGroup.id).where(WatchGroup.user_id == actor.id)
                    )
                ).all()
            )
            filtered_gids = [g for g in target_gids if g in valid_gids]

            existing = await session.scalar(
                select(WatchItem).where(
                    WatchItem.user_id == actor.id, WatchItem.security_id == sec.id
                )
            )
            if existing is not None:
                merged = list(dict.fromkeys([*(existing.group_ids_json or []), *filtered_gids]))
                existing.group_ids_json = merged
                await session.commit()
                item_id = existing.id
                out_gids = merged
            else:
                count = int(
                    (
                        await session.scalar(
                            select(func.count())
                            .select_from(WatchItem)
                            .where(WatchItem.user_id == actor.id)
                        )
                    )
                    or 0
                )
                if actor.role != UserRole.ADMIN and count >= quotas["max_watch_items"]:
                    raise WatchlistError(
                        "QUOTA_EXCEEDED", f"自选证券数量已达上限（{quotas['max_watch_items']} 只）"
                    )
                max_sort = await session.scalar(
                    select(func.max(WatchItem.sort_order)).where(WatchItem.user_id == actor.id)
                )
                next_order = (int(max_sort) + 1) if max_sort is not None else 0
                row = WatchItem(
                    user_id=actor.id,
                    security_id=sec.id,
                    sort_order=next_order,
                    group_ids_json=filtered_gids,
                    group_orders_json={},
                )
                session.add(row)
                await session.commit()
                item_id = row.id
                out_gids = filtered_gids

        await self._sync.bootstrap_security_if_empty(sec_meta.security_uid)
        return {
            "id": item_id,
            "security_uid": sec_meta.security_uid,
            "name": sec_meta.name,
            "group_ids": out_gids,
        }

    async def update_watch_item_groups(
        self, actor: AuthenticatedUser, security_uid: str, group_ids: list[int]
    ) -> dict[str, Any]:
        _, _, norm_uid = parse_security_uid(security_uid)
        async with self._session_factory() as session:
            sec = await session.scalar(select(Security).where(Security.security_uid == norm_uid))
            if sec is None:
                raise WatchlistError("NOT_FOUND", "证券不存在")
            item = await session.scalar(
                select(WatchItem).where(
                    WatchItem.user_id == actor.id, WatchItem.security_id == sec.id
                )
            )
            if item is None:
                raise WatchlistError("NOT_FOUND", "该证券不在自选池中")
            valid_gids = set(
                (
                    await session.scalars(
                        select(WatchGroup.id).where(WatchGroup.user_id == actor.id)
                    )
                ).all()
            )
            next_gids = [int(g) for g in dict.fromkeys(group_ids) if int(g) in valid_gids]
            item.group_ids_json = next_gids
            if item.group_orders_json:
                keep_keys = {str(g) for g in next_gids}
                item.group_orders_json = {k: v for k, v in item.group_orders_json.items() if k in keep_keys}
            await session.commit()
            return {"security_uid": norm_uid, "group_ids": item.group_ids_json}

    async def remove_watch_item(
        self, actor: AuthenticatedUser, security_uid: str, *, from_group_id: int | None = None
    ) -> None:
        try:
            _, _, norm_uid = parse_security_uid(security_uid)
        except ValueError:
            return
        async with self._session_factory() as session:
            sec = await session.scalar(select(Security).where(Security.security_uid == norm_uid))
            if sec is None:
                return
            item = await session.scalar(
                select(WatchItem).where(
                    WatchItem.user_id == actor.id, WatchItem.security_id == sec.id
                )
            )
            if item is None:
                return
            if from_group_id is not None:
                item.group_ids_json = [g for g in (item.group_ids_json or []) if g != from_group_id]
                if item.group_orders_json and str(from_group_id) in item.group_orders_json:
                    next_orders = dict(item.group_orders_json)
                    next_orders.pop(str(from_group_id), None)
                    item.group_orders_json = next_orders
            else:
                await session.delete(item)
            await session.commit()

    async def reorder_watch_items(
        self,
        actor: AuthenticatedUser,
        ordered_security_uids: list[str],
        *,
        group_id: int | None = None,
    ) -> None:
        async with self._session_factory() as session:
            if group_id is not None:
                grp = await session.scalar(
                    select(WatchGroup).where(WatchGroup.id == group_id, WatchGroup.user_id == actor.id)
                )
                if grp is None:
                    raise WatchlistError("NOT_FOUND", "分组不存在")

            rows = (
                await session.execute(
                    select(WatchItem, Security.security_uid)
                    .join(Security, Security.id == WatchItem.security_id)
                    .where(WatchItem.user_id == actor.id)
                    .order_by(WatchItem.sort_order.asc(), WatchItem.id.asc())
                )
            ).all()
            by_uid = {uid: item for item, uid in rows}
            seen: set[str] = set()
            next_idx = 0
            for raw_uid in ordered_security_uids:
                item = by_uid.get(raw_uid)
                if item is None or raw_uid in seen:
                    continue
                seen.add(raw_uid)
                if group_id is None:
                    item.sort_order = next_idx
                else:
                    g_orders = dict(item.group_orders_json or {})
                    g_orders[str(group_id)] = next_idx
                    item.group_orders_json = g_orders
                next_idx += 1

            if group_id is None:
                for item, uid in rows:
                    if uid not in seen:
                        item.sort_order = next_idx
                        next_idx += 1
            await session.commit()

    # Custom Formulas CRUD
    async def list_formulas(self, user_id: int) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(UserFormula)
                    .where(UserFormula.user_id == user_id)
                    .order_by(UserFormula.id.desc())
                )
            ).all()
            return [
                {
                    "id": r.id,
                    "name": r.name,
                    "expression_text": r.expression_text,
                    "output_format": r.output_format,
                    "decimals": r.decimals,
                    "required_lookback": r.required_lookback,
                }
                for r in rows
            ]

    async def save_formula(
        self,
        actor: AuthenticatedUser,
        *,
        name: str,
        expression_text: str,
        output_format: str = "number",
        decimals: int = 2,
        formula_id: int | None = None,
    ) -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name or len(clean_name) > 48:
            raise WatchlistError("INVALID_NAME", "公式名称须在 1~48 个字符之间")
        if output_format not in ("number", "percent", "boolean"):
            output_format = "number"

        try:
            compiled = self._indicators.formula_engine.compile(expression_text)
        except FormulaCompileError as exc:
            raise WatchlistError("FORMULA_SYNTAX_ERROR", str(exc)) from exc

        quotas = await self._auth.get_user_quotas()
        async with self._session_factory() as session:
            dup_stmt = select(UserFormula).where(
                UserFormula.user_id == actor.id, UserFormula.name == clean_name
            )
            if formula_id is not None:
                dup_stmt = dup_stmt.where(UserFormula.id != formula_id)
            if (await session.scalar(dup_stmt)) is not None:
                raise WatchlistError("DUPLICATE_FORMULA", "同名自定义公式已存在")

            if formula_id is not None:
                row = await session.scalar(
                    select(UserFormula).where(
                        UserFormula.id == formula_id, UserFormula.user_id == actor.id
                    )
                )
                if row is None:
                    raise WatchlistError("NOT_FOUND", "自定义公式不存在")
                row.name = clean_name
                row.expression_text = compiled.source
                row.output_format = output_format
                row.decimals = max(0, min(6, decimals))
                row.required_lookback = compiled.required_lookback
            else:
                cnt = int(
                    (
                        await session.scalar(
                            select(func.count())
                            .select_from(UserFormula)
                            .where(UserFormula.user_id == actor.id)
                        )
                    )
                    or 0
                )
                if actor.role != UserRole.ADMIN and cnt >= quotas["max_formulas"]:
                    raise WatchlistError("QUOTA_EXCEEDED", f"自定义公式已达上限（{quotas['max_formulas']} 条）")
                row = UserFormula(
                    user_id=actor.id,
                    name=clean_name,
                    expression_text=compiled.source,
                    output_format=output_format,
                    decimals=max(0, min(6, decimals)),
                    required_lookback=compiled.required_lookback,
                )
                session.add(row)

            await session.commit()
            return {
                "id": row.id,
                "name": row.name,
                "expression_text": row.expression_text,
                "output_format": row.output_format,
                "decimals": row.decimals,
                "required_lookback": row.required_lookback,
            }

    async def delete_formula(self, actor: AuthenticatedUser, formula_id: int) -> None:
        async with self._session_factory() as session:
            await session.execute(
                delete(UserFormula).where(
                    UserFormula.id == formula_id, UserFormula.user_id == actor.id
                )
            )
            await session.commit()

    # Dynamic Columns CRUD & Drag Reorder
    async def get_effective_columns(
        self, user_id: int, group_id: int | None
    ) -> tuple[bool, list[dict[str, Any]]]:
        """Return (is_using_group_custom_columns, ordered_columns_list)."""
        async with self._session_factory() as session:
            target_gid: int | None = None
            using_custom = False
            if group_id is not None:
                grp = await session.scalar(
                    select(WatchGroup).where(WatchGroup.id == group_id, WatchGroup.user_id == user_id)
                )
                if grp is not None and grp.use_custom_columns:
                    target_gid = group_id
                    using_custom = True

            stmt = (
                select(TableColumn, UserFormula)
                .outerjoin(UserFormula, UserFormula.id == TableColumn.formula_id)
                .where(
                    TableColumn.user_id == user_id,
                    TableColumn.group_id == target_gid if target_gid is not None else TableColumn.group_id.is_(None),
                )
                .order_by(TableColumn.sort_order.asc(), TableColumn.id.asc())
            )
            rows = (await session.execute(stmt)).all()
            cols = [
                {
                    "id": col.id,
                    "group_id": col.group_id,
                    "column_type": col.column_type,
                    "indicator_key": col.indicator_key,
                    "display_name": col.display_name,
                    "timeframe": col.timeframe,
                    "adjust_policy": col.adjust_policy,
                    "params": dict(col.params_json or {}),
                    "formula_id": col.formula_id,
                    "expression_text": formula.expression_text if formula else "",
                    "output_format": formula.output_format if formula else "number",
                    "decimals": formula.decimals if formula else 2,
                    "sort_order": col.sort_order,
                }
                for col, formula in rows
            ]
            return using_custom, cols

    async def add_column(
        self,
        actor: AuthenticatedUser,
        *,
        group_id: int | None = None,
        column_type: str = "BUILTIN",
        indicator_key: str = "MA",
        display_name: str = "",
        timeframe: str = "1d",
        adjust_policy: str = "INHERIT",
        params: dict[str, Any] | None = None,
        formula_id: int | None = None,
    ) -> dict[str, Any]:
        tf = Timeframe(timeframe)
        if tf == Timeframe.MIN1:
            raise WatchlistError("INVALID_TIMEFRAME", "看盘表格列仅支持日线、周线或月线")
        pol = ColumnAdjustPolicy(adjust_policy)
        ctype = column_type.upper()
        if ctype not in ("BUILTIN", "FORMULA"):
            raise WatchlistError("INVALID_COLUMN_TYPE", "不支持的列类型")

        clean_params: dict[str, Any] = {}
        if ctype == "BUILTIN":
            clean_params = _validate_builtin_params(indicator_key, params)
            if indicator_key.upper() == "TTM_YIELD":
                pol = ColumnAdjustPolicy.NONE

        async with self._session_factory() as session:
            target_gid: int | None = None
            if group_id is not None:
                grp = await session.scalar(
                    select(WatchGroup).where(WatchGroup.id == group_id, WatchGroup.user_id == actor.id)
                )
                if grp is None:
                    raise WatchlistError("NOT_FOUND", "分组不存在")
                if grp.use_custom_columns:
                    target_gid = group_id

            existing_cnt = int(
                (
                    await session.scalar(
                        select(func.count())
                        .select_from(TableColumn)
                        .where(
                            TableColumn.user_id == actor.id,
                            TableColumn.group_id == target_gid if target_gid is not None else TableColumn.group_id.is_(None),
                        )
                    )
                )
                or 0
            )
            if existing_cnt >= MAX_COLUMNS_PER_VIEW:
                raise WatchlistError("QUOTA_EXCEEDED", f"单个视图表头列数已达上限（{MAX_COLUMNS_PER_VIEW} 列）")

            formula_row: UserFormula | None = None
            if ctype == "FORMULA":
                if formula_id is None:
                    raise WatchlistError("MISSING_FORMULA", "请选择要挂载的自定义公式")
                formula_row = await session.scalar(
                    select(UserFormula).where(
                        UserFormula.id == formula_id, UserFormula.user_id == actor.id
                    )
                )
                if formula_row is None:
                    raise WatchlistError("NOT_FOUND", "自定义公式不存在")
                indicator_key = "FORMULA"
                if not display_name.strip():
                    display_name = formula_row.name

            if not display_name.strip():
                display_name = _format_builtin_column_name(indicator_key, tf, clean_params)

            max_sort = await session.scalar(
                select(func.max(TableColumn.sort_order)).where(
                    TableColumn.user_id == actor.id,
                    TableColumn.group_id == target_gid if target_gid is not None else TableColumn.group_id.is_(None),
                )
            )
            next_order = (int(max_sort) + 1) if max_sort is not None else 0

            col = TableColumn(
                user_id=actor.id,
                group_id=target_gid,
                column_type=ctype,
                indicator_key=indicator_key.upper(),
                display_name=display_name.strip()[:64],
                timeframe=tf.value,
                adjust_policy=pol.value,
                params_json=clean_params,
                formula_id=formula_id if ctype == "FORMULA" else None,
                sort_order=next_order,
            )
            session.add(col)
            await session.commit()
            return {
                "id": col.id,
                "group_id": col.group_id,
                "column_type": col.column_type,
                "indicator_key": col.indicator_key,
                "display_name": col.display_name,
                "timeframe": col.timeframe,
                "adjust_policy": col.adjust_policy,
                "params": col.params_json,
                "formula_id": col.formula_id,
                "sort_order": col.sort_order,
            }

    async def delete_column(self, actor: AuthenticatedUser, column_id: int) -> None:
        async with self._session_factory() as session:
            await session.execute(
                delete(TableColumn).where(
                    TableColumn.id == column_id, TableColumn.user_id == actor.id
                )
            )
            await session.commit()

    async def reorder_columns(
        self, actor: AuthenticatedUser, ordered_column_ids: list[int], *, group_id: int | None = None
    ) -> None:
        async with self._session_factory() as session:
            target_gid: int | None = None
            if group_id is not None:
                grp = await session.scalar(
                    select(WatchGroup).where(WatchGroup.id == group_id, WatchGroup.user_id == actor.id)
                )
                if grp is None:
                    raise WatchlistError("NOT_FOUND", "分组不存在")
                if grp.use_custom_columns:
                    target_gid = group_id
            rows = (
                await session.scalars(
                    select(TableColumn)
                    .where(
                        TableColumn.user_id == actor.id,
                        TableColumn.group_id == target_gid if target_gid is not None else TableColumn.group_id.is_(None),
                    )
                    .order_by(TableColumn.sort_order.asc(), TableColumn.id.asc())
                )
            ).all()
            by_id = {r.id: r for r in rows}
            seen: set[int] = set()
            next_idx = 0
            for cid in ordered_column_ids:
                if cid in by_id and cid not in seen:
                    by_id[cid].sort_order = next_idx
                    seen.add(cid)
                    next_idx += 1
            for r in rows:
                if r.id not in seen:
                    r.sort_order = next_idx
                    next_idx += 1
            await session.commit()

    async def get_all_monitored_security_uids(self) -> set[str]:
        """Return deduplicated active security_uids watched by active users across the instance."""
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(func.distinct(Security.security_uid))
                    .join(WatchItem, WatchItem.security_id == Security.id)
                    .join(User, User.id == WatchItem.user_id)
                    .where(
                        Security.is_active.is_(True),
                        User.is_active.is_(True),
                    )
                )
            ).all()
            return set(rows)

    async def get_table_data(
        self,
        user_id: int,
        *,
        group_id: int | None = None,
        global_adjust: AdjustMode = AdjustMode.QFQ,
    ) -> dict[str, Any]:
        """Compute complete watchlist table rows + dynamic column cells using batch SQL preloading."""
        using_custom_cols, columns = await self.get_effective_columns(user_id, group_id)
        async with self._session_factory() as session:
            pairs = (
                await session.execute(
                    select(WatchItem, Security)
                    .join(Security, Security.id == WatchItem.security_id)
                    .where(WatchItem.user_id == user_id)
                    .order_by(WatchItem.sort_order.asc(), WatchItem.id.asc())
                )
            ).all()

        all_watched_uids = [sec.security_uid for _it, sec in pairs]
        all_groups_by_uid = {sec.security_uid: list(it.group_ids_json or []) for it, sec in pairs}
        all_watched_securities = [
            {
                "security_uid": sec.security_uid,
                "code": sec.code,
                "name": sec.name,
                "pinyin_abbr": sec.pinyin_abbr or "",
                "asset_type": sec.asset_type,
            }
            for _it, sec in pairs
        ]

        filtered: list[tuple[WatchItem, Security]] = []
        for item, sec in pairs:
            if group_id is None or group_id in (item.group_ids_json or []):
                filtered.append((item, sec))

        if group_id is not None:
            key_str = str(group_id)
            filtered.sort(
                key=lambda pair: (
                    (pair[0].group_orders_json or {}).get(key_str, 10_000 + pair[0].sort_order),
                    pair[0].id,
                )
            )

        filtered_uids = [sec.security_uid for _it, sec in filtered]
        needed_specs: set[tuple[Timeframe, AdjustMode]] = {(Timeframe.DAY, AdjustMode.NONE)}
        max_limit = 500
        for col in columns:
            if str(col.get("indicator_key", "")).upper() == "TTM_YIELD":
                continue
            tf = Timeframe(col.get("timeframe", "1d"))
            pol = str(col.get("adjust_policy", "INHERIT"))
            adj = global_adjust if pol == "INHERIT" else AdjustMode(pol)
            needed_specs.add((tf, adj))
            max_limit = max(max_limit, self._indicators.required_bars_for_column(col))

        batch_bars = await self._sync.load_bars_batch_with_intraday(
            filtered_uids, needed_specs, limit=max_limit
        )
        batch_divs = await self._sync.get_dividends_batch(filtered_uids)
        batch_quotes = await self._sync.get_cached_quotes_batch(filtered_uids)

        rows_out: list[dict[str, Any]] = []
        for item, sec in filtered:
            uid = sec.security_uid
            quote = batch_quotes.get(uid)
            none_1d = batch_bars.get((uid, Timeframe.DAY, AdjustMode.NONE), [])
            div_events = batch_divs.get(uid, [])

            quote_is_current = quote is not None and (
                not none_1d
                or quote.trade_date > none_1d[-1].bar_date
                or (quote.trade_date == none_1d[-1].bar_date and none_1d[-1].is_intraday_dynamic)
            )
            is_suspended = bool(quote.is_suspended) if (quote is not None and quote_is_current) else False
            # Prefer quote ONLY when quote is active intraday and not superseded by an archived EOD bar
            use_live_quote = quote_is_current and not is_suspended

            price_decimals = infer_price_decimals(sec.asset_type, none_1d, quote)
            if use_live_quote and quote is not None:
                real_price = quote.price
                change = finite_or_none(quote.change, price_decimals)
                change_pct = finite_or_none(quote.change_pct, 2)
            elif len(none_1d) >= 2:
                real_price = none_1d[-1].close
                prev_c = none_1d[-2].close
                change = finite_or_none(real_price - prev_c, price_decimals) if not is_suspended else None
                change_pct = (
                    finite_or_none((real_price - prev_c) / prev_c * 100, 2)
                    if (prev_c > 0 and not is_suspended)
                    else None
                )
            elif len(none_1d) == 1:
                real_price = none_1d[-1].close
                change = None
                change_pct = None
            else:
                real_price = None
                change = None
                change_pct = None

            ttm_info = self._sync.format_ttm_dividend_info(div_events, real_price)

            cells: dict[str, Any] = {}
            for col in columns:
                cells[str(col["id"])] = await self._indicators.evaluate_column_cell(
                    security_uid=uid,
                    data_version=sec.data_version,
                    column_spec=col,
                    global_adjust=global_adjust,
                    unadjusted_price=real_price,
                    ttm_info=ttm_info,
                    bars_memo=batch_bars,
                    dividend_events=div_events,
                    asset_type=sec.asset_type,
                    price_decimals=price_decimals,
                )

            rows_out.append(
                {
                    "watch_item_id": item.id,
                    "security_uid": uid,
                    "market": sec.market,
                    "code": sec.code,
                    "name": sec.name,
                    "asset_type": sec.asset_type,
                    "price_decimals": price_decimals,
                    "group_ids": list(item.group_ids_json or []),
                    "price": finite_or_none(real_price, price_decimals),
                    "change": change,
                    "change_pct": change_pct,
                    "is_suspended": is_suspended,
                    "cells": cells,
                }
            )

        return sanitize_json_payload(
            {
                "group_id": group_id,
                "use_custom_columns": using_custom_cols,
                "global_adjust": global_adjust.value,
                "columns": columns,
                "rows": rows_out,
                "watched_uids": all_watched_uids,
                "watched_securities": all_watched_securities,
                "watched_groups_by_uid": all_groups_by_uid,
                "sync_status": self._sync.sync_status,
            }
        )
