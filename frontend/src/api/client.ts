import { useEffect, useRef } from "react";
import type {
  AdjustMode,
  AlertRuleItem,
  AlertTemplateInfo,
  AlertTimeframe,
  AuthUser,
  ChartTimeframe,
  IntradaySessionStatus,
  NotificationLogItem,
  SecuritySearchHit,
  Timeframe,
  UserFormula,
  WatchGroup,
  WatchTableData,
  WebhookChannelItem,
  WebhookChannelSavePayload,
} from "./types";

export class ApiClientError extends Error {
  code: string;
  status: number;
  constructor(code: string, message: string, status: number) {
    super(message);
    this.code = code;
    this.status = status;
  }
}

let unauthorizedListener: (() => void) | null = null;

export function setOnUnauthorizedListener(fn: (() => void) | null) {
  unauthorizedListener = fn;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`/api/v1${path}`, {
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/json",
      ...(init?.headers || {}),
    },
    ...init,
  });
  const body = await res.json().catch(() => null);
  if (!res.ok || !body?.success) {
    const code = body?.error?.code || `HTTP_${res.status}`;
    const msg = body?.error?.message || "请求失败，请稍后重试";
    if (res.status === 401 && path !== "/auth/me" && path !== "/auth/login") {
      unauthorizedListener?.();
    }
    throw new ApiClientError(code, msg, res.status);
  }
  return body.data as T;
}

export const api = {
  getBootstrapStatus: () =>
    request<{
      has_admin: boolean;
      first_user_becomes_admin: boolean;
      registration_mode: "OPEN" | "INVITE_ONLY" | "CLOSED";
    }>("/system/bootstrap-status"),

  getMe: () => request<AuthUser>("/auth/me"),

  login: (identifier: string, password: string) =>
    request<AuthUser>("/auth/login", {
      method: "POST",
      body: JSON.stringify({ identifier, password }),
    }),

  register: (payload: {
    username: string;
    email: string;
    password: string;
    invite_code?: string;
  }) =>
    request<AuthUser>("/auth/register", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  logout: () => request<{ logged_out: boolean }>("/auth/logout", { method: "POST" }),

  updatePreferences: (prefs: Partial<AuthUser["preferences"]>) =>
    request<AuthUser>("/auth/preferences", {
      method: "PATCH",
      body: JSON.stringify(prefs),
    }),

  getWorkspaceBootstrap: (groupId: number | null, adjust?: AdjustMode) => {
    const params = new URLSearchParams();
    if (groupId !== null) params.set("group_id", String(groupId));
    if (adjust) params.set("adjust", adjust);
    const qs = params.toString();
    return request<{
      user: AuthUser;
      groups: WatchGroup[];
      formulas: UserFormula[];
      alert_templates: AlertTemplateInfo[];
      table: WatchTableData;
    }>(`/workspace/bootstrap${qs ? `?${qs}` : ""}`);
  },

  getWorkspaceTable: (groupId: number | null, adjust: AdjustMode) => {
    const params = new URLSearchParams({ adjust });
    if (groupId !== null) params.set("group_id", String(groupId));
    return request<{ groups: WatchGroup[]; table: WatchTableData }>(
      `/workspace/table?${params.toString()}`
    );
  },

  manualRefresh: () =>
    request<{ cooled_down: boolean; message?: string; quotes?: number }>("/workspace/refresh", {
      method: "POST",
    }),

  searchSecurities: (q: string) =>
    request<SecuritySearchHit[]>(`/securities/search?q=${encodeURIComponent(q)}&limit=20`),

  getSecurityChart: (uid: string, timeframe: ChartTimeframe, adjust: AdjustMode) =>
    request<{
      bars: Array<{
        date: string;
        open: number;
        high: number;
        low: number;
        close: number;
        volume: number;
        is_dynamic: boolean;
      }>;
      overlays: Record<string, Array<number | null>>;
      sub_indicators: Record<string, Record<string, Array<number | null>>>;
      projected_lines: Array<{ key: string; label: string; price: number; period: number }>;
      prev_close: number | null;
      session_date: string | null;
      session_status: IntradaySessionStatus | null;
      dividends: {
        ttm_cash: number;
        ttm_yield_pct: number | null;
        events: Array<{ ex_date: string; cash_per_share: number }>;
      };
      rules: AlertRuleItem[];
      price_decimals?: number;
    }>(`/securities/${encodeURIComponent(uid)}/chart?timeframe=${timeframe}&adjust=${adjust}`),

  createGroup: (name: string) =>
    request<WatchGroup>("/workspace/groups", {
      method: "POST",
      body: JSON.stringify({ name }),
    }),

  updateGroup: (groupId: number, payload: { name?: string; use_custom_columns?: boolean }) =>
    request<WatchGroup>(`/workspace/groups/${groupId}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),

  deleteGroup: (groupId: number) =>
    request<{ deleted: boolean }>(`/workspace/groups/${groupId}`, { method: "DELETE" }),

  reorderGroups: (ordered_ids: number[]) =>
    request<{ reordered: boolean }>("/workspace/groups-order", {
      method: "PUT",
      body: JSON.stringify({ ordered_ids }),
    }),

  addWatchItem: (security_uid: string, group_ids: number[]) =>
    request<{ id: number; security_uid: string; group_ids: number[] }>("/workspace/items", {
      method: "POST",
      body: JSON.stringify({ security_uid, group_ids }),
    }),

  updateWatchItemGroups: (security_uid: string, group_ids: number[]) =>
    request<{ security_uid: string; group_ids: number[] }>(
      `/workspace/items/${encodeURIComponent(security_uid)}/groups`,
      { method: "PUT", body: JSON.stringify({ group_ids }) }
    ),

  removeWatchItem: (security_uid: string, fromGroupId: number | null) => {
    const qs = fromGroupId !== null ? `?from_group_id=${fromGroupId}` : "";
    return request<{ removed: boolean }>(
      `/workspace/items/${encodeURIComponent(security_uid)}${qs}`,
      { method: "DELETE" }
    );
  },

  reorderWatchItems: (ordered_security_uids: string[], group_id: number | null) =>
    request<{ reordered: boolean }>("/workspace/items-order", {
      method: "PUT",
      body: JSON.stringify({ ordered_security_uids, group_id }),
    }),

  addColumn: (payload: {
    group_id: number | null;
    column_type: "BUILTIN" | "FORMULA";
    indicator_key: string;
    display_name?: string;
    timeframe: Timeframe;
    adjust_policy: "INHERIT" | "qfq" | "none";
    params?: Record<string, unknown>;
    formula_id?: number | null;
  }) =>
    request("/workspace/columns", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  deleteColumn: (columnId: number) =>
    request(`/workspace/columns/${columnId}`, { method: "DELETE" }),

  reorderColumns: (ordered_column_ids: number[], group_id: number | null) =>
    request("/workspace/columns-order", {
      method: "PUT",
      body: JSON.stringify({ ordered_column_ids, group_id }),
    }),

  validatePreviewFormula: (payload: {
    expression_text: string;
    security_uid: string;
    timeframe: AlertTimeframe;
    adjust_mode: AdjustMode;
  }) =>
    request<{
      valid: boolean;
      output_names: string[];
      required_lookback: number;
      preview: Array<{ bar_date: string; values: Record<string, number | null> }>;
    }>("/formulas/validate-preview", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  saveFormula: (payload: {
    id?: number;
    name: string;
    expression_text: string;
    output_format: "number" | "percent" | "boolean";
    decimals: number;
  }) =>
    request<UserFormula>("/formulas", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  listFormulas: () => request<UserFormula[]>("/formulas"),

  deleteFormula: (id: number) => request(`/formulas/${id}`, { method: "DELETE" }),

  listAlertRules: () => request<AlertRuleItem[]>("/alerts/rules"),

  saveAlertRule: (payload: Record<string, unknown>) =>
    request<AlertRuleItem>("/alerts/rules", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  batchAlertRules: (action: "enable" | "disable" | "delete", rule_ids: number[], group_id?: number) =>
    request<{ affected: number }>("/alerts/rules/batch", {
      method: "POST",
      body: JSON.stringify({ action, rule_ids, group_id }),
    }),

  listChannels: () => request<WebhookChannelItem[]>("/notifications/channels"),

  saveChannel: (payload: WebhookChannelSavePayload | Record<string, unknown>) =>
    request<WebhookChannelItem>("/notifications/channels", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  deleteChannel: (id: number) =>
    request(`/notifications/channels/${id}`, { method: "DELETE" }),

  testChannel: (id: number) =>
    request<{ ok: boolean; message: string }>(`/notifications/channels/${id}/test`, {
      method: "POST",
    }),

  listNotificationLogs: () => request<NotificationLogItem[]>("/notifications/logs"),

  getAdminSettings: () =>
    request<{
      registration_mode: "OPEN" | "INVITE_ONLY" | "CLOSED";
      quotas: Record<string, number>;
      intraday_sync_interval_sec: number;
      invitations?: Array<{
        id: number;
        code_hint: string;
        used_by: number | null;
        is_revoked: boolean;
        expires_at: string;
        created_at?: string;
      }>;
    }>("/admin/settings"),

  updateAdminSettings: (payload: {
    registration_mode?: string;
    quotas?: Record<string, number>;
    intraday_sync_interval_sec?: number;
  }) =>
    request<{
      registration_mode: "OPEN" | "INVITE_ONLY" | "CLOSED";
      quotas: Record<string, number>;
      intraday_sync_interval_sec: number;
    }>("/admin/settings", {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),

  createInvitation: (ttl_days = 7) =>
    request<{ id: number; invite_code: string; code_hint: string; expires_at: string }>(
      "/admin/invitations",
      { method: "POST", body: JSON.stringify({ ttl_days }) }
    ),

  syncCatalog: () =>
    request<{ synced_securities: number }>("/admin/sync-catalog", { method: "POST" }),
};

export function useSseEvents(
  enabled: boolean,
  handlers: {
    onMarketUpdated?: () => void;
    onAlertTriggered?: (payload: { stage: string; items: Array<Record<string, unknown>> }) => void;
    onUnauthorized?: () => void;
  }
) {
  const handlersRef = useRef(handlers);
  handlersRef.current = handlers;

  useEffect(() => {
    if (!enabled) return;
    let closed = false;
    const es = new EventSource("/api/v1/stream/events", { withCredentials: true });
    const handleMarket = () => handlersRef.current.onMarketUpdated?.();
    const handleAlert = (ev: MessageEvent) => {
      try {
        const parsed = JSON.parse(ev.data);
        handlersRef.current.onAlertTriggered?.(parsed);
      } catch {
        // ignore malformed event
      }
    };
    es.addEventListener("market_updated", handleMarket);
    es.addEventListener("eod_archived", handleMarket);
    es.addEventListener("alert_triggered", handleAlert);
    es.onerror = () => {
      if (closed) return;
      api.getMe().catch((err) => {
        if (!closed && err instanceof ApiClientError && err.status === 401) {
          closed = true;
          es.close();
          handlersRef.current.onUnauthorized?.();
        }
      });
    };
    return () => {
      closed = true;
      es.close();
    };
  }, [enabled]);
}
