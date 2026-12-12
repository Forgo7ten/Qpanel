import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, ApiClientError, setOnUnauthorizedListener, useSseEvents } from "./api/client";
import type {
  AdjustMode,
  AlertTemplateInfo,
  AuthUser,
  UserFormula,
  WatchGroup,
  WatchTableData,
  WatchTableRow,
} from "./api/types";
import { AlertsView } from "./components/alerts/AlertsView";
import { AuthView } from "./components/auth/AuthView";
import { AddColumnModal } from "./components/formula-modal/AddColumnModal";
import { HelpGuideView } from "./components/guide/HelpGuideView";
import { SearchModal } from "./components/layout/SearchModal";
import { TopBar, type NavTab } from "./components/layout/TopBar";
import {
  NotificationLogsView,
  SettingsView,
} from "./components/settings/NotificationsAndSettingsView";
import { StockDrawer } from "./components/stock-drawer/StockDrawer";
import { WatchWorkspace } from "./components/watch-table/WatchWorkspace";

const EMPTY_TABLE_DATA: WatchTableData = {
  group_id: null,
  use_custom_columns: false,
  global_adjust: "qfq",
  columns: [],
  rows: [],
  watched_uids: [],
  watched_groups_by_uid: {},
  sync_status: { in_intraday_window: false, last_sync_at: null, degraded_message: "" },
};

export function App() {
  const [booting, setBooting] = useState(true);
  const [user, setUser] = useState<AuthUser | null>(null);
  const [activeNav, setActiveNav] = useState<NavTab>("watch");

  const [groups, setGroups] = useState<WatchGroup[]>([]);
  const [activeGroupId, setActiveGroupId] = useState<number | null>(null);
  const [globalAdjust, setGlobalAdjust] = useState<AdjustMode>("qfq");
  const [formulas, setFormulas] = useState<UserFormula[]>([]);
  const [alertTemplates, setAlertTemplates] = useState<AlertTemplateInfo[]>([]);
  const [tableData, setTableData] = useState<WatchTableData>(EMPTY_TABLE_DATA);
  const [sortedRows, setSortedRows] = useState<WatchTableRow[]>([]);

  const [searchOpen, setSearchOpen] = useState(false);
  const [addColOpen, setAddColOpen] = useState(false);
  const [selectedRowUid, setSelectedRowUid] = useState<string | null>(null);
  const [selectedRowSnapshot, setSelectedRowSnapshot] = useState<WatchTableRow | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [toast, setToast] = useState<{ msg: string; isError?: boolean } | null>(null);
  const [alertTick, setAlertTick] = useState(0);
  const [marketTick, setMarketTick] = useState(0);
  const [alertPreset, setAlertPreset] = useState<{
    scope: "SINGLE" | "GROUP" | "ALL_WATCHED";
    securityUid?: string;
    groupId?: number | null;
  } | null>(null);

  const toastTimerRef = useRef<number | null>(null);
  const tableReqSeqRef = useRef(0);
  const activeGroupIdRef = useRef<number | null>(null);
  const globalAdjustRef = useRef<AdjustMode>("qfq");
  const foregroundInFlightRef = useRef(0);
  const silentInFlightRef = useRef(false);
  const silentPendingRef = useRef(false);
  const hiddenDirtyRef = useRef(false);

  const showToast = useCallback((msg: string, isError = false, durationMs = 4000) => {
    if (toastTimerRef.current !== null) {
      window.clearTimeout(toastTimerRef.current);
    }
    setToast({ msg, isError });
    toastTimerRef.current = window.setTimeout(() => {
      setToast(null);
      toastTimerRef.current = null;
    }, durationMs);
  }, []);

  const resetWorkspaceState = useCallback(() => {
    tableReqSeqRef.current += 1;
    activeGroupIdRef.current = null;
    globalAdjustRef.current = "qfq";
    silentPendingRef.current = false;
    hiddenDirtyRef.current = false;
    setUser(null);
    setActiveNav("watch");
    setActiveGroupId(null);
    setGroups([]);
    setFormulas([]);
    setTableData(EMPTY_TABLE_DATA);
    setSortedRows([]);
    setSearchOpen(false);
    setAddColOpen(false);
    setSelectedRowUid(null);
    setSelectedRowSnapshot(null);
    setAlertPreset(null);
  }, []);

  useEffect(() => {
    setOnUnauthorizedListener(() => {
      resetWorkspaceState();
      showToast("登录会话已过期，请重新登录", true);
    });
    return () => setOnUnauthorizedListener(null);
  }, [resetWorkspaceState, showToast]);

  // Sync DOM theme & color scheme classes
  useEffect(() => {
    const theme = user?.preferences.theme || "dark";
    const scheme = user?.preferences.color_scheme || "cn_red_up";
    document.documentElement.classList.toggle("dark", theme === "dark");
    document.documentElement.setAttribute("data-color-scheme", scheme);
  }, [user?.preferences.theme, user?.preferences.color_scheme]);

  const reloadTableOnly = useCallback(async () => {
    if (!user) return;
    const seq = ++tableReqSeqRef.current;
    const res = await api.getWorkspaceTable(activeGroupIdRef.current, globalAdjustRef.current);
    if (seq !== tableReqSeqRef.current) return;
    setGroups(res.groups);
    setTableData(res.table);
  }, [user]);

  const reloadTableOnlyRef = useRef(reloadTableOnly);
  reloadTableOnlyRef.current = reloadTableOnly;

  const triggerSilentTableRefresh = useCallback(() => {
    if (typeof document !== "undefined" && document.visibilityState === "hidden") {
      hiddenDirtyRef.current = true;
      return;
    }
    if (silentInFlightRef.current || foregroundInFlightRef.current > 0) {
      silentPendingRef.current = true;
      return;
    }
    silentInFlightRef.current = true;
    const run = async () => {
      try {
        await reloadTableOnlyRef.current();
      } catch {
        // ignore transient silent refresh errors
      } finally {
        silentInFlightRef.current = false;
        if (silentPendingRef.current && foregroundInFlightRef.current === 0) {
          silentPendingRef.current = false;
          if (typeof document !== "undefined" && document.visibilityState === "hidden") {
            hiddenDirtyRef.current = true;
          } else {
            triggerSilentTableRefresh();
          }
        }
      }
    };
    void run();
  }, []);

  const finishForegroundLoad = useCallback(() => {
    foregroundInFlightRef.current = Math.max(0, foregroundInFlightRef.current - 1);
    if (foregroundInFlightRef.current === 0 && silentPendingRef.current) {
      silentPendingRef.current = false;
      triggerSilentTableRefresh();
    }
  }, [triggerSilentTableRefresh]);

  const loadWorkspace = useCallback(
    async (gid: number | null, adj?: AdjustMode) => {
      const seq = ++tableReqSeqRef.current;
      activeGroupIdRef.current = gid;
      if (adj) globalAdjustRef.current = adj;
      setActiveGroupId(gid);
      foregroundInFlightRef.current += 1;
      try {
        const data = await api.getWorkspaceBootstrap(gid, adj);
        if (seq !== tableReqSeqRef.current) return;
        setUser(data.user);
        setGroups(data.groups);
        setFormulas(data.formulas);
        setAlertTemplates(data.alert_templates);
        setTableData(data.table);
        setSortedRows(data.table.rows);
        globalAdjustRef.current = data.table.global_adjust;
        setGlobalAdjust(data.table.global_adjust);
      } finally {
        finishForegroundLoad();
      }
    },
    [finishForegroundLoad]
  );

  useEffect(() => {
    api
      .getMe()
      .then(async (me) => {
        setUser(me);
        const defAdj = me.preferences.default_adjust || "qfq";
        globalAdjustRef.current = defAdj;
        setGlobalAdjust(defAdj);
        await loadWorkspace(null, defAdj);
      })
      .catch(() => {
        setUser(null);
      })
      .finally(() => setBooting(false));
  }, [loadWorkspace]);

  useEffect(() => {
    if (!user) return;
    const onVisibilityChange = () => {
      if (document.visibilityState === "visible" && hiddenDirtyRef.current) {
        hiddenDirtyRef.current = false;
        setMarketTick((t) => t + 1);
        triggerSilentTableRefresh();
      }
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => document.removeEventListener("visibilitychange", onVisibilityChange);
  }, [user, triggerSilentTableRefresh]);

  const reloadCurrentTable = useCallback(async () => {
    if (!user) return;
    const seq = ++tableReqSeqRef.current;
    foregroundInFlightRef.current += 1;
    try {
      const [res, fList] = await Promise.all([
        api.getWorkspaceTable(activeGroupIdRef.current, globalAdjustRef.current),
        api.listFormulas(),
      ]);
      setFormulas(fList);
      if (seq !== tableReqSeqRef.current) return;
      setGroups(res.groups);
      setTableData(res.table);
    } finally {
      finishForegroundLoad();
    }
  }, [user, finishForegroundLoad]);

  // Global Ctrl+K / Cmd+K hotkey to open instant stock search
  useEffect(() => {
    if (!user) return;
    const handler = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setSearchOpen((v) => !v);
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [user]);

  //Live SSE Signal Stream (ref-guarded against stale closures, with single-flight & background-tab coalescing)
  useSseEvents(Boolean(user), {
    onMarketUpdated: () => {
      if (typeof document !== "undefined" && document.visibilityState === "hidden") {
        hiddenDirtyRef.current = true;
        return;
      }
      setMarketTick((t) => t + 1);
      triggerSilentTableRefresh();
    },
    onAlertTriggered: (payload) => {
      const count = payload.items?.length || 1;
      setAlertTick((t) => t + 1);
      showToast(
        `实时触发 ${count} 条${payload.stage === "INTRADAY" ? "盘中" : "收盘"}监控预警`,
        false,
        6000
      );
    },
    onUnauthorized: () => {
      resetWorkspaceState();
    },
  });

  const existingUids = useMemo(() => {
    if (tableData.watched_uids && tableData.watched_uids.length > 0) {
      return new Set(tableData.watched_uids);
    }
    return new Set(tableData.rows.map((r) => r.security_uid));
  }, [tableData.watched_uids, tableData.rows]);

  const selectedRow = useMemo(() => {
    if (!selectedRowUid) return null;
    const base =
      tableData.rows.find((r) => r.security_uid === selectedRowUid) || selectedRowSnapshot;
    if (!base) return null;
    const liveGroupIds = tableData.watched_groups_by_uid?.[selectedRowUid];
    if (liveGroupIds) {
      return { ...base, group_ids: liveGroupIds };
    }
    return base;
  }, [tableData.rows, tableData.watched_groups_by_uid, selectedRowUid, selectedRowSnapshot]);

  useEffect(() => {
    if (!selectedRowUid) {
      setSelectedRowSnapshot(null);
      return;
    }
    const latest = tableData.rows.find((r) => r.security_uid === selectedRowUid);
    if (latest) {
      setSelectedRowSnapshot(latest);
    }
  }, [tableData.rows, selectedRowUid]);

  if (booting) {
    return (
      <div className="flex min-h-screen items-center justify-center text-xs text-[var(--qp-muted)]">
        正在初始化 QPanel 工作台...
      </div>
    );
  }

  if (!user) {
    return (
      <AuthView
        onAuthenticated={async (authed) => {
          resetWorkspaceState();
          setUser(authed);
          await loadWorkspace(null, authed.preferences.default_adjust || "qfq");
        }}
      />
    );
  }

  return (
    <div className="min-h-screen bg-[var(--qp-bg)] text-[var(--qp-text)]">
      <TopBar
        user={user}
        activeNav={activeNav}
        onChangeNav={setActiveNav}
        globalAdjust={globalAdjust}
        onToggleAdjust={async (adj) => {
          const prevAdj = globalAdjustRef.current;
          globalAdjustRef.current = adj;
          setGlobalAdjust(adj);
          const seq = ++tableReqSeqRef.current;
          foregroundInFlightRef.current += 1;
          try {
            const [updatedUser, res] = await Promise.all([
              api.updatePreferences({ default_adjust: adj }),
              api.getWorkspaceTable(activeGroupIdRef.current, adj),
            ]);
            setUser(updatedUser);
            if (seq !== tableReqSeqRef.current) return;
            setGroups(res.groups);
            setTableData(res.table);
          } catch (err) {
            if (seq === tableReqSeqRef.current) {
              globalAdjustRef.current = prevAdj;
              setGlobalAdjust(prevAdj);
            }
            showToast(err instanceof ApiClientError ? err.message : "切换复权口径失败", true);
          } finally {
            finishForegroundLoad();
          }
        }}
        syncStatus={tableData.sync_status}
        refreshing={refreshing}
        onManualRefresh={async () => {
          setRefreshing(true);
          try {
            const r = await api.manualRefresh();
            await reloadTableOnly();
            showToast(r.message || "已刷新最新行情数据", false, 3000);
          } catch (err) {
            showToast(err instanceof ApiClientError ? err.message : "手动刷新失败", true);
          } finally {
            setRefreshing(false);
          }
        }}
        onOpenSearch={() => setSearchOpen(true)}
        onToggleTheme={async () => {
          try {
            const next = user.preferences.theme === "dark" ? "light" : "dark";
            const u = await api.updatePreferences({ theme: next });
            setUser(u);
          } catch {
            showToast("切换主题失败", true);
          }
        }}
        onToggleColorScheme={async () => {
          try {
            const next =
              user.preferences.color_scheme === "cn_red_up" ? "us_green_up" : "cn_red_up";
            const u = await api.updatePreferences({ color_scheme: next });
            setUser(u);
          } catch {
            showToast("切换涨跌配色失败", true);
          }
        }}
        onLogout={async () => {
          await api.logout().catch(() => {});
          resetWorkspaceState();
        }}
      />

      {toast && (
        <div
          className={`fixed right-4 bottom-4 z-50 rounded-lg border bg-[var(--qp-surface)] px-4 py-2.5 text-xs font-medium shadow-xl ${
            toast.isError
              ? "border-red-500/40 text-red-400"
              : "border-blue-500/40 text-[var(--qp-text)]"
          }`}
        >
          {toast.msg}
        </div>
      )}

      <main className="w-full">
        {activeNav === "watch" && (
          <WatchWorkspace
            groups={groups}
            activeGroupId={activeGroupId}
            onSelectGroup={async (gid) => {
              const prevGid = activeGroupIdRef.current;
              activeGroupIdRef.current = gid;
              setActiveGroupId(gid);
              const seq = ++tableReqSeqRef.current;
              foregroundInFlightRef.current += 1;
              try {
                const res = await api.getWorkspaceTable(gid, globalAdjustRef.current);
                if (seq !== tableReqSeqRef.current) return;
                setGroups(res.groups);
                setTableData(res.table);
              } catch (err) {
                if (seq === tableReqSeqRef.current) {
                  activeGroupIdRef.current = prevGid;
                  setActiveGroupId(prevGid);
                }
                showToast(err instanceof ApiClientError ? err.message : "切换分组失败", true);
              } finally {
                finishForegroundLoad();
              }
            }}
            tableData={tableData}
            onReload={reloadCurrentTable}
            onOpenSearch={() => setSearchOpen(true)}
            onOpenAddColumn={() => setAddColOpen(true)}
            onSelectStockRow={(r: WatchTableRow) => {
              setSelectedRowSnapshot(r);
              setSelectedRowUid(r.security_uid);
            }}
            onBatchAlertGroup={(gid) => {
              setAlertPreset(
                gid !== null ? { scope: "GROUP", groupId: gid } : { scope: "ALL_WATCHED" }
              );
              setActiveNav("alerts");
            }}
            onSortedRowsChange={setSortedRows}
            onNotify={showToast}
          />
        )}

        {activeNav === "alerts" && (
          <AlertsView
            groups={groups}
            watchedSecurities={(tableData.watched_securities || []).map((ws) => {
              const liveRow = tableData.rows.find((r) => r.security_uid === ws.security_uid);
              return liveRow ? { ...ws, price: liveRow.price } : ws;
            })}
            templates={alertTemplates}
            presetScope={alertPreset}
            alertTick={alertTick}
            onClearPreset={() => setAlertPreset(null)}
          />
        )}

        {activeNav === "logs" && <NotificationLogsView alertTick={alertTick} />}

        {activeNav === "settings" && <SettingsView user={user} />}

        {activeNav === "guide" && <HelpGuideView />}
      </main>

      <SearchModal
        open={searchOpen}
        onClose={() => setSearchOpen(false)}
        groups={groups}
        activeGroupId={activeGroupId}
        existingUids={existingUids}
        watchedGroupsByUid={tableData.watched_groups_by_uid}
        onAdded={reloadTableOnly}
      />

      <AddColumnModal
        open={addColOpen}
        onClose={() => setAddColOpen(false)}
        groups={groups}
        activeGroupId={activeGroupId}
        columns={tableData.columns}
        useCustomColumns={tableData.use_custom_columns}
        globalAdjust={globalAdjust}
        formulas={formulas}
        defaultPreviewUid={tableData.rows[0]?.security_uid || "SH.600519"}
        onCompleted={reloadCurrentTable}
      />

      <StockDrawer
        row={selectedRow}
        allRows={sortedRows.length > 0 ? sortedRows : tableData.rows}
        onSelectRow={(r) => {
          setSelectedRowSnapshot(r);
          setSelectedRowUid(r.security_uid);
        }}
        onClose={() => {
          setSelectedRowUid(null);
          setSelectedRowSnapshot(null);
        }}
        groups={groups}
        globalAdjust={globalAdjust}
        theme={user.preferences.theme}
        colorScheme={user.preferences.color_scheme}
        marketTick={marketTick}
        disableHotkeys={searchOpen || addColOpen}
        onGroupsChanged={reloadTableOnly}
        onQuickCreateAlert={(uid) => {
          setSelectedRowUid(null);
          setSelectedRowSnapshot(null);
          setAlertPreset({ scope: "SINGLE", securityUid: uid });
          setActiveNav("alerts");
        }}
      />
    </div>
  );
}
