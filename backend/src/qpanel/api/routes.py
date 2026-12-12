"""FastAPI `/api/v1` REST routes and SSE live-stream endpoints (zero raw SQL leakage)."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from qpanel.adapters.formula import FormulaCompileError
from qpanel.core.container import AppContainer
from qpanel.domain.models import AdjustMode, Timeframe, infer_price_decimals
from qpanel.services.alert_service import ALERT_TEMPLATES_CATALOG, AlertError
from qpanel.services.auth_service import AuthenticatedUser, AuthError
from qpanel.services.watchlist_service import WatchlistError


class RegisterPayload(BaseModel):
    username: str
    email: str
    password: str
    invite_code: str | None = None


class LoginPayload(BaseModel):
    identifier: str
    password: str


class PreferencesPayload(BaseModel):
    theme: str | None = None
    color_scheme: str | None = None
    default_adjust: str | None = None


class AdminSettingsPayload(BaseModel):
    registration_mode: str | None = None
    quotas: dict[str, int] | None = None
    intraday_sync_interval_sec: int | None = Field(default=None, ge=3, le=3600)


class InviteCreatePayload(BaseModel):
    ttl_days: int = Field(default=7, ge=1, le=90)


class GroupCreatePayload(BaseModel):
    name: str


class GroupUpdatePayload(BaseModel):
    name: str | None = None
    use_custom_columns: bool | None = None


class ReorderIdsPayload(BaseModel):
    ordered_ids: list[int]


class WatchItemAddPayload(BaseModel):
    security_uid: str
    group_ids: list[int] = Field(default_factory=list)


class WatchItemGroupsPayload(BaseModel):
    group_ids: list[int]


class WatchItemReorderPayload(BaseModel):
    ordered_security_uids: list[str]
    group_id: int | None = None


class ColumnCreatePayload(BaseModel):
    group_id: int | None = None
    column_type: str = "BUILTIN"
    indicator_key: str = "MA"
    display_name: str = ""
    timeframe: str = "1d"
    adjust_policy: str = "INHERIT"
    params: dict[str, Any] = Field(default_factory=dict)
    formula_id: int | None = None


class ColumnReorderPayload(BaseModel):
    ordered_column_ids: list[int]
    group_id: int | None = None


class FormulaPreviewPayload(BaseModel):
    expression_text: str
    security_uid: str = "SH.600519"
    timeframe: str = "1d"
    adjust_mode: str = "qfq"


class FormulaSavePayload(BaseModel):
    id: int | None = None
    name: str
    expression_text: str
    output_format: str = "number"
    decimals: int = 2


class WebhookSavePayload(BaseModel):
    id: int | None = None
    name: str
    preset_type: str = "FEISHU_CARD"
    url: str | None = None
    secret: str | None = None
    clear_secret: bool = False
    http_method: str = "POST"
    headers: dict[str, str] = Field(default_factory=dict)
    params: dict[str, Any] | None = None
    single_template: str = ""
    batch_template: str = ""
    is_enabled: bool = True


class AlertRuleSavePayload(BaseModel):
    id: int | None = None
    name: str = ""
    scope_type: str = "SINGLE"
    security_uid: str | None = None
    group_id: int | None = None
    excluded_uids: list[str] = Field(default_factory=list)
    template_key: str = "PRICE_CROSS_UP_MA"
    template_params: dict[str, Any] = Field(default_factory=dict)
    condition_expr: str = ""
    timeframe: str = "1d"
    adjust_mode: str = "qfq"
    trigger_stage: str = "BOTH"
    rearm_mode: str = "EDGE"
    channel_ids: list[int | str] | None = None
    is_enabled: bool = True


class AlertBatchPayload(BaseModel):
    action: str  # "enable" | "disable" | "delete"
    rule_ids: list[int] = Field(default_factory=list)
    group_id: int | None = None


def get_container(request: Request) -> AppContainer:
    return request.app.state.container


async def require_current_user(
    request: Request,
    response: Response,
    container: AppContainer = Depends(get_container),
) -> AuthenticatedUser:
    """Extensible authentication seam: resolves same-origin HttpOnly Session Cookie with sliding renewal."""
    cookie_name = container.settings.session_cookie_name
    raw_token = request.cookies.get(cookie_name)
    user, renewed = await container.auth_service.resolve_session_with_renewal(raw_token)
    if user is None:
        raise HTTPException(status_code=401, detail={"code": "UNAUTHORIZED", "message": "登录会话已失效，请重新登录"})
    if renewed and raw_token:
        _set_session_cookie(response, raw_token, container, request=request)
    return user


def _resolve_cookie_secure(container: AppContainer, request: Request | None = None) -> bool:
    if container.settings.cookie_secure:
        return True
    if container.settings.app_env == "production" and request is not None:
        proto = request.headers.get("x-forwarded-proto", request.url.scheme)
        if proto.split(",")[0].strip().lower() == "https":
            return True
    return False


def _set_session_cookie(
    response: Response,
    token: str,
    container: AppContainer,
    *,
    request: Request | None = None,
) -> None:
    response.set_cookie(
        key=container.settings.session_cookie_name,
        value=token,
        max_age=container.settings.session_ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=_resolve_cookie_secure(container, request),
        path="/",
    )


def _raise_domain_http(exc: AuthError | WatchlistError | AlertError, default_status: int = 400) -> None:
    status = 403 if exc.code == "FORBIDDEN" else (404 if exc.code == "NOT_FOUND" else default_status)
    raise HTTPException(status_code=status, detail={"code": exc.code, "message": exc.message})


def create_api_router() -> APIRouter:
    router = APIRouter(prefix="/api/v1")

    # --- Health & Bootstrap ---
    @router.get("/health")
    async def api_health(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
        return {"success": True, "data": await container.health_snapshot()}

    @router.get("/system/bootstrap-status")
    async def bootstrap_status(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
        return {"success": True, "data": await container.auth_service.get_bootstrap_status()}

    # --- Authentication & Preferences ---
    @router.post("/auth/register")
    async def register(
        payload: RegisterPayload,
        request: Request,
        response: Response,
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        client_ip = request.client.host if request.client else "unknown"
        if not await container.cache.check_rate_limit(f"register:{client_ip}", max_hits=10, window_sec=60):
            raise HTTPException(status_code=429, detail={"code": "RATE_LIMITED", "message": "注册请求过于频繁，请稍后再试"})
        try:
            user, raw_token = await container.auth_service.register_user(
                username=payload.username,
                email=payload.email,
                password=payload.password,
                invite_code=payload.invite_code,
                user_agent=request.headers.get("user-agent", ""),
            )
            await container.watchlist_service.ensure_user_workspace_initialized(user.id)
            _set_session_cookie(response, raw_token, container, request=request)
            return {"success": True, "data": _user_dict(user)}
        except AuthError as exc:
            _raise_domain_http(exc)

    @router.post("/auth/login")
    async def login(
        payload: LoginPayload,
        request: Request,
        response: Response,
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        client_ip = request.client.host if request.client else "unknown"
        if not await container.cache.check_rate_limit(f"login:{client_ip}", max_hits=15, window_sec=60):
            raise HTTPException(status_code=429, detail={"code": "RATE_LIMITED", "message": "登录尝试过于频繁，请稍后再试"})
        try:
            user, raw_token = await container.auth_service.login(
                identifier=payload.identifier,
                password=payload.password,
                user_agent=request.headers.get("user-agent", ""),
            )
            await container.watchlist_service.ensure_user_workspace_initialized(user.id)
            _set_session_cookie(response, raw_token, container, request=request)
            return {"success": True, "data": _user_dict(user)}
        except AuthError as exc:
            _raise_domain_http(exc, default_status=401)

    @router.post("/auth/logout")
    async def logout(
        request: Request,
        response: Response,
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        raw_token = request.cookies.get(container.settings.session_cookie_name)
        await container.auth_service.logout(raw_token)
        response.delete_cookie(
            container.settings.session_cookie_name,
            path="/",
            httponly=True,
            samesite="lax",
            secure=_resolve_cookie_secure(container, request),
        )
        return {"success": True, "data": {"logged_out": True}}

    @router.get("/auth/me")
    async def current_me(user: AuthenticatedUser = Depends(require_current_user)) -> dict[str, Any]:
        return {"success": True, "data": _user_dict(user)}

    @router.patch("/auth/preferences")
    async def update_preferences(
        payload: PreferencesPayload,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        updated = await container.auth_service.update_preferences(
            user.id, payload.model_dump(exclude_none=True)
        )
        return {"success": True, "data": _user_dict(updated)}

    # --- Admin Settings & Invitations ---
    @router.get("/admin/settings")
    async def get_admin_settings(
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        if user.role.value != "ADMIN":
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "message": "仅系统管理员可访问系统设置"})
        data = await container.auth_service.get_system_settings()
        data["invitations"] = await container.auth_service.list_invitations(user)
        return {"success": True, "data": data}

    @router.patch("/admin/settings")
    async def patch_admin_settings(
        payload: AdminSettingsPayload,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        try:
            updated = await container.auth_service.update_system_settings(
                actor=user,
                registration_mode=payload.registration_mode,
                quotas=payload.quotas,
                intraday_sync_interval_sec=payload.intraday_sync_interval_sec,
            )
            return {"success": True, "data": updated}
        except (AuthError, ValueError) as exc:
            if isinstance(exc, AuthError):
                _raise_domain_http(exc)
            raise HTTPException(status_code=400, detail={"code": "INVALID_PARAM", "message": str(exc)}) from exc

    @router.post("/admin/invitations")
    async def create_invite(
        payload: InviteCreatePayload,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        try:
            inv = await container.auth_service.create_invitation(user, ttl_days=payload.ttl_days)
            return {"success": True, "data": inv}
        except AuthError as exc:
            _raise_domain_http(exc)

    @router.post("/admin/sync-catalog")
    async def trigger_catalog_sync(
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        if user.role.value != "ADMIN":
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "message": "仅管理员可执行全量代码表同步"})
        try:
            synced = await container.sync_service.sync_security_catalog()
            return {"success": True, "data": {"synced_securities": synced}}
        except Exception as exc:
            raise HTTPException(status_code=503, detail={"code": "SYNC_FAILED", "message": f"主数据同步暂不可用: {exc}"}) from exc

    # --- Securities Search & Stock Drawer Detail ---
    @router.get("/securities/search")
    async def search_securities(
        q: str = Query(default=""),
        limit: int = Query(default=20, ge=1, le=50),
        _user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        items = await container.sync_service.search_securities(q, limit=limit)
        return {"success": True, "data": items}

    @router.get("/securities/{security_uid}/chart")
    async def security_chart_detail(
        security_uid: str,
        timeframe: str = Query(default="1d"),
        adjust: str = Query(default="qfq"),
        limit: int = Query(default=450, ge=30, le=1000),
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        try:
            tf = Timeframe(timeframe)
            raw_adj = AdjustMode(adjust)
            eff_adj = AdjustMode.NONE if tf == Timeframe.MIN1 else raw_adj
            sec_meta = await container.sync_service.get_or_register_security(security_uid)
            await container.sync_service.bootstrap_security_if_empty(sec_meta.security_uid)
            none_bars = await container.sync_service.load_bars_with_intraday(
                sec_meta.security_uid, timeframe=Timeframe.DAY, adjust_mode=AdjustMode.NONE, limit=30
            )
            quote = await container.sync_service.get_cached_quote(sec_meta.security_uid)
            price_decimals = infer_price_decimals(sec_meta.asset_type, none_bars, quote)
            bundle = await container.indicator_service.build_chart_bundle(
                sec_meta.security_uid,
                timeframe=tf,
                adjust_mode=eff_adj,
                limit=min(limit, 240) if tf == Timeframe.MIN1 else limit,
                asset_type=sec_meta.asset_type,
                price_decimals=price_decimals,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "INVALID_PARAM", "message": str(exc)}) from exc
        ref_price = (
            Decimal(str(bundle["bars"][-1]["close"]))
            if (tf == Timeframe.MIN1 and not none_bars and bundle.get("bars"))
            else (none_bars[-1].close if none_bars else None)
        )
        dividends = await container.sync_service.get_ttm_dividend_info(sec_meta.security_uid, ref_price)
        related_rules = await container.alert_service.list_rules(user.id, security_uid=sec_meta.security_uid)
        return {
            "success": True,
            "data": {
                **bundle,
                "price_decimals": price_decimals,
                "dividends": dividends,
                "rules": related_rules,
            },
        }

    # --- Watchlist Workspace, Groups, Items & Dynamic Columns ---
    @router.get("/workspace/bootstrap")
    async def workspace_bootstrap(
        group_id: int | None = Query(default=None),
        adjust: str | None = Query(default=None),
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        try:
            adj = AdjustMode(adjust or user.preferences.get("default_adjust", "qfq"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "INVALID_PARAM", "message": str(exc)}) from exc
        await container.watchlist_service.ensure_user_workspace_initialized(user.id)
        groups = await container.watchlist_service.list_groups(user.id)
        table = await container.watchlist_service.get_table_data(
            user.id, group_id=group_id, global_adjust=adj
        )
        formulas = await container.watchlist_service.list_formulas(user.id)
        return {
            "success": True,
            "data": {
                "user": _user_dict(user),
                "groups": groups,
                "formulas": formulas,
                "alert_templates": list(ALERT_TEMPLATES_CATALOG),
                "table": table,
            },
        }

    @router.get("/workspace/table")
    async def workspace_table(
        group_id: int | None = Query(default=None),
        adjust: str = Query(default="qfq"),
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        try:
            adj = AdjustMode(adjust)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "INVALID_PARAM", "message": str(exc)}) from exc
        table = await container.watchlist_service.get_table_data(
            user.id, group_id=group_id, global_adjust=adj
        )
        groups = await container.watchlist_service.list_groups(user.id)
        return {"success": True, "data": {"groups": groups, "table": table}}

    @router.post("/workspace/refresh")
    async def manual_refresh_quotes(
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        _ = user
        cooldown = container.settings.manual_refresh_cooldown_sec
        allowed = await container.cache.acquire_cooldown("global_manual_refresh", cooldown)
        if not allowed:
            return {
                "success": True,
                "data": {"cooled_down": True, "message": f"已在 {cooldown} 秒内同步过最新行情，直接展示缓存"},
            }
        res = await container.scheduler.run_intraday_cycle(force=True)
        return {"success": True, "data": {"cooled_down": False, **res}}

    @router.post("/workspace/groups")
    async def create_group(
        payload: GroupCreatePayload,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        try:
            grp = await container.watchlist_service.create_group(user, payload.name)
            return {"success": True, "data": grp}
        except WatchlistError as exc:
            _raise_domain_http(exc)

    @router.patch("/workspace/groups/{group_id}")
    async def update_group(
        group_id: int,
        payload: GroupUpdatePayload,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        try:
            grp = await container.watchlist_service.update_group(
                user,
                group_id,
                name=payload.name,
                use_custom_columns=payload.use_custom_columns,
            )
            return {"success": True, "data": grp}
        except WatchlistError as exc:
            _raise_domain_http(exc)

    @router.delete("/workspace/groups/{group_id}")
    async def delete_group(
        group_id: int,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        await container.watchlist_service.delete_group(user, group_id)
        return {"success": True, "data": {"deleted": True}}

    @router.put("/workspace/groups-order")
    async def reorder_groups(
        payload: ReorderIdsPayload,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        await container.watchlist_service.reorder_groups(user, payload.ordered_ids)
        return {"success": True, "data": {"reordered": True}}

    @router.post("/workspace/items")
    async def add_watch_item(
        payload: WatchItemAddPayload,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        try:
            item = await container.watchlist_service.add_watch_item(
                user, payload.security_uid, payload.group_ids
            )
            return {"success": True, "data": item}
        except (WatchlistError, ValueError) as exc:
            if isinstance(exc, WatchlistError):
                _raise_domain_http(exc)
            raise HTTPException(status_code=400, detail={"code": "INVALID_SYMBOL", "message": str(exc)}) from exc

    @router.put("/workspace/items/{security_uid}/groups")
    async def set_watch_item_groups(
        security_uid: str,
        payload: WatchItemGroupsPayload,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        try:
            res = await container.watchlist_service.update_watch_item_groups(
                user, security_uid, payload.group_ids
            )
            return {"success": True, "data": res}
        except WatchlistError as exc:
            _raise_domain_http(exc)

    @router.delete("/workspace/items/{security_uid}")
    async def remove_watch_item(
        security_uid: str,
        from_group_id: int | None = Query(default=None),
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        await container.watchlist_service.remove_watch_item(
            user, security_uid, from_group_id=from_group_id
        )
        return {"success": True, "data": {"removed": True}}

    @router.put("/workspace/items-order")
    async def reorder_watch_items(
        payload: WatchItemReorderPayload,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        await container.watchlist_service.reorder_watch_items(
            user, payload.ordered_security_uids, group_id=payload.group_id
        )
        return {"success": True, "data": {"reordered": True}}

    @router.post("/workspace/columns")
    async def add_column(
        payload: ColumnCreatePayload,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        try:
            col = await container.watchlist_service.add_column(
                user,
                group_id=payload.group_id,
                column_type=payload.column_type,
                indicator_key=payload.indicator_key,
                display_name=payload.display_name,
                timeframe=payload.timeframe,
                adjust_policy=payload.adjust_policy,
                params=payload.params,
                formula_id=payload.formula_id,
            )
            return {"success": True, "data": col}
        except (WatchlistError, ValueError) as exc:
            if isinstance(exc, WatchlistError):
                _raise_domain_http(exc)
            raise HTTPException(status_code=400, detail={"code": "INVALID_COLUMN", "message": str(exc)}) from exc

    @router.delete("/workspace/columns/{column_id}")
    async def delete_column(
        column_id: int,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        await container.watchlist_service.delete_column(user, column_id)
        return {"success": True, "data": {"deleted": True}}

    @router.put("/workspace/columns-order")
    async def reorder_columns(
        payload: ColumnReorderPayload,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        await container.watchlist_service.reorder_columns(
            user, payload.ordered_column_ids, group_id=payload.group_id
        )
        return {"success": True, "data": {"reordered": True}}

    # --- Custom MyLang Formulas ---
    @router.get("/formulas")
    async def list_formulas(
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        return {"success": True, "data": await container.watchlist_service.list_formulas(user.id)}

    @router.post("/formulas/validate-preview")
    async def validate_preview_formula(
        payload: FormulaPreviewPayload,
        _user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        try:
            tf = Timeframe(payload.timeframe)
            sec_meta = await container.sync_service.get_or_register_security(payload.security_uid)
            if tf != Timeframe.MIN1:
                await container.sync_service.bootstrap_security_if_empty(sec_meta.security_uid)
            res = await container.indicator_service.validate_and_preview_formula(
                expression_text=payload.expression_text,
                security_uid=sec_meta.security_uid,
                timeframe=tf,
                adjust_mode=AdjustMode(payload.adjust_mode),
            )
            return {"success": True, "data": res}
        except (FormulaCompileError, ValueError) as exc:
            raise HTTPException(
                status_code=400, detail={"code": "FORMULA_ERROR", "message": str(exc)}
            ) from exc

    @router.post("/formulas")
    async def save_formula(
        payload: FormulaSavePayload,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        try:
            row = await container.watchlist_service.save_formula(
                user,
                name=payload.name,
                expression_text=payload.expression_text,
                output_format=payload.output_format,
                decimals=payload.decimals,
                formula_id=payload.id,
            )
            return {"success": True, "data": row}
        except WatchlistError as exc:
            _raise_domain_http(exc)

    @router.delete("/formulas/{formula_id}")
    async def delete_formula(
        formula_id: int,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        await container.watchlist_service.delete_formula(user, formula_id)
        return {"success": True, "data": {"deleted": True}}

    # --- Alerts & Universal Webhooks ---
    @router.get("/alerts/rules")
    async def get_alert_rules(
        security_uid: str | None = Query(default=None),
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        rules = await container.alert_service.list_rules(user.id, security_uid=security_uid)
        return {"success": True, "data": rules}

    @router.post("/alerts/rules")
    async def upsert_alert_rule(
        payload: AlertRuleSavePayload,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        try:
            rule = await container.alert_service.save_rule(
                user,
                name=payload.name,
                scope_type=payload.scope_type,
                security_uid=payload.security_uid,
                group_id=payload.group_id,
                excluded_uids=payload.excluded_uids,
                template_key=payload.template_key,
                template_params=payload.template_params,
                condition_expr=payload.condition_expr,
                timeframe=payload.timeframe,
                adjust_mode=payload.adjust_mode,
                trigger_stage=payload.trigger_stage,
                rearm_mode=payload.rearm_mode,
                channel_ids=payload.channel_ids,
                is_enabled=payload.is_enabled,
                rule_id=payload.id,
            )
            return {"success": True, "data": rule}
        except (AlertError, ValueError) as exc:
            if isinstance(exc, AlertError):
                _raise_domain_http(exc)
            raise HTTPException(status_code=400, detail={"code": "INVALID_RULE", "message": str(exc)}) from exc

    @router.post("/alerts/rules/batch")
    async def batch_alert_rules(
        payload: AlertBatchPayload,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        try:
            affected = await container.alert_service.batch_manage_rules(
                user,
                action=payload.action,
                rule_ids=payload.rule_ids,
                group_id=payload.group_id,
            )
            return {"success": True, "data": {"affected": affected}}
        except AlertError as exc:
            _raise_domain_http(exc)

    @router.get("/notifications/channels")
    async def get_webhook_channels(
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        return {"success": True, "data": await container.alert_service.list_channels(user.id)}

    @router.post("/notifications/channels")
    async def save_webhook_channel(
        payload: WebhookSavePayload,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        try:
            ch = await container.alert_service.save_channel(
                user,
                name=payload.name,
                preset_type=payload.preset_type,
                url=payload.url,
                secret=payload.secret,
                clear_secret=payload.clear_secret,
                http_method=payload.http_method,
                headers=payload.headers,
                params=payload.params,
                single_template=payload.single_template,
                batch_template=payload.batch_template,
                is_enabled=payload.is_enabled,
                channel_id=payload.id,
            )
            return {"success": True, "data": ch}
        except (AlertError, ValueError) as exc:
            if isinstance(exc, AlertError):
                _raise_domain_http(exc)
            raise HTTPException(status_code=400, detail={"code": "INVALID_CHANNEL", "message": str(exc)}) from exc

    @router.delete("/notifications/channels/{channel_id}")
    async def delete_webhook_channel(
        channel_id: int,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        await container.alert_service.delete_channel(user, channel_id)
        return {"success": True, "data": {"deleted": True}}

    @router.post("/notifications/channels/{channel_id}/test")
    async def test_webhook_channel(
        channel_id: int,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        if not await container.cache.check_rate_limit(f"wh_test:{user.id}", max_hits=5, window_sec=60):
            raise HTTPException(status_code=429, detail={"code": "RATE_LIMITED", "message": "测试发送过于频繁，请稍后再试"})
        try:
            res = await container.alert_service.send_test_notification(user, channel_id)
            return {"success": True, "data": res}
        except AlertError as exc:
            _raise_domain_http(exc)

    @router.get("/notifications/logs")
    async def get_notification_logs(
        limit: int = Query(default=80, ge=1, le=200),
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> dict[str, Any]:
        logs = await container.alert_service.list_notification_logs(user.id, limit=limit)
        return {"success": True, "data": logs}

    # --- Real-Time SSE Signal Stream ---
    @router.get("/stream/events")
    async def sse_events_stream(
        request: Request,
        user: AuthenticatedUser = Depends(require_current_user),
        container: AppContainer = Depends(get_container),
    ) -> StreamingResponse:
        raw_token = request.cookies.get(container.settings.session_cookie_name)
        queue = container.events.open_sse_queue(user.id)

        async def _event_gen():
            try:
                yield "event: connected\ndata: {\"ok\": true}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        msg = await asyncio.wait_for(queue.get(), timeout=20.0)
                        payload_json = json.dumps(msg["data"], ensure_ascii=False)
                        yield f"event: {msg['event']}\ndata: {payload_json}\n\n"
                    except TimeoutError:
                        if await container.auth_service.resolve_session(raw_token) is None:
                            break
                        yield ": keepalive\n\n"
            finally:
                container.events.close_sse_queue(user.id, queue)

        return StreamingResponse(
            _event_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return router


def _user_dict(u: AuthenticatedUser) -> dict[str, Any]:
    return {
        "id": u.id,
        "username": u.username,
        "email": u.email,
        "role": u.role.value,
        "preferences": u.preferences,
    }
