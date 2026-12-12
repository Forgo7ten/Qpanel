import {
  Activity,
  Bell,
  BookOpen,
  History,
  LogOut,
  Moon,
  RefreshCw,
  Search,
  Settings,
  Sun,
  Table2,
} from "lucide-react";
import type { AdjustMode, AuthUser, SyncStatus } from "../../api/types";

export type NavTab = "watch" | "alerts" | "logs" | "settings" | "guide";

export function TopBar({
  user,
  activeNav,
  onChangeNav,
  globalAdjust,
  onToggleAdjust,
  syncStatus,
  refreshing,
  onManualRefresh,
  onOpenSearch,
  onToggleTheme,
  onToggleColorScheme,
  onLogout,
}: {
  user: AuthUser;
  activeNav: NavTab;
  onChangeNav: (tab: NavTab) => void;
  globalAdjust: AdjustMode;
  onToggleAdjust: (adj: AdjustMode) => void;
  syncStatus: SyncStatus | null;
  refreshing: boolean;
  onManualRefresh: () => void;
  onOpenSearch: () => void;
  onToggleTheme: () => void;
  onToggleColorScheme: () => void;
  onLogout: () => void;
}) {
  const navItems: Array<{ id: NavTab; label: string; icon: typeof Table2 }> = [
    { id: "watch", label: "看盘面板", icon: Table2 },
    { id: "alerts", label: "预警规则", icon: Bell },
    { id: "logs", label: "通知记录", icon: History },
    { id: "settings", label: "系统设置", icon: Settings },
    { id: "guide", label: "帮助文档", icon: BookOpen },
  ];

  return (
    <header className="sticky top-0 z-[35] flex h-12 w-full items-center justify-between border-b border-[var(--qp-border)] bg-[var(--qp-surface)] px-3 md:px-4">
      <div className="flex items-center gap-3">
        <div className="flex items-center gap-2 font-bold tracking-tight">
          <div className="flex h-7 w-7 items-center justify-center rounded-md bg-blue-600 text-white">
            <Activity className="h-4 w-4" />
          </div>
          <span className="hidden sm:inline">QPanel</span>
        </div>

        <button
          type="button"
          onClick={onOpenSearch}
          className="flex h-8 items-center gap-2 rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-2.5 text-xs text-[var(--qp-muted)] transition hover:border-blue-500/50 hover:text-[var(--qp-text)]"
        >
          <Search className="h-3.5 w-3.5" />
          <span>搜索证券...</span>
          <kbd className="hidden rounded border border-[var(--qp-border)] bg-[var(--qp-surface-2)] px-1.5 py-0.5 font-mono text-[10px] md:inline">
            Ctrl+K
          </kbd>
        </button>

        <nav className="flex items-center gap-1">
          {navItems.map((it) => {
            const Icon = it.icon;
            const active = activeNav === it.id;
            return (
              <button
                key={it.id}
                type="button"
                onClick={() => onChangeNav(it.id)}
                className={`flex h-8 items-center gap-1.5 rounded-md px-2.5 text-xs font-medium transition ${
                  active
                    ? "bg-blue-600/15 text-blue-500"
                    : "text-[var(--qp-muted)] hover:bg-[var(--qp-surface-2)] hover:text-[var(--qp-text)]"
                }`}
              >
                <Icon className="h-3.5 w-3.5" />
                <span className="hidden lg:inline">{it.label}</span>
              </button>
            );
          })}
        </nav>
      </div>

      <div className="flex items-center gap-2">
        {/* Global QFQ / NONE Switch */}
        <div className="flex h-7 items-center rounded-md border border-[var(--qp-border)] bg-[var(--qp-bg)] p-0.5 text-xs">
          <button
            type="button"
            onClick={() => onToggleAdjust("qfq")}
            className={`rounded px-2 py-0.5 font-medium transition ${
              globalAdjust === "qfq"
                ? "bg-blue-600 text-white"
                : "text-[var(--qp-muted)] hover:text-[var(--qp-text)]"
            }`}
          >
            前复权
          </button>
          <button
            type="button"
            onClick={() => onToggleAdjust("none")}
            className={`rounded px-2 py-0.5 font-medium transition ${
              globalAdjust === "none"
                ? "bg-blue-600 text-white"
                : "text-[var(--qp-muted)] hover:text-[var(--qp-text)]"
            }`}
          >
            不复权
          </button>
        </div>

        {/* Sync Status + Manual Refresh */}
        <button
          type="button"
          onClick={onManualRefresh}
          disabled={refreshing}
          title={syncStatus?.degraded_message || "手动刷新最新行情快照（30秒冷却保护）"}
          className="flex h-7 items-center gap-1.5 rounded-md border border-[var(--qp-border)] bg-[var(--qp-surface-2)] px-2 text-xs text-[var(--qp-muted)] transition hover:text-[var(--qp-text)]"
        >
          <span
            className={`h-2 w-2 rounded-full ${
              syncStatus?.degraded_message
                ? "bg-amber-500"
                : syncStatus?.in_intraday_window
                  ? "bg-emerald-500"
                  : "bg-slate-400"
            }`}
          />
          <span className="hidden xl:inline">
            {syncStatus?.in_intraday_window ? "交易中" : "已休市"}
          </span>
          <RefreshCw className={`h-3.5 w-3.5 ${refreshing ? "animate-spin text-blue-500" : ""}`} />
        </button>

        {/* Color Convention Toggle */}
        <button
          type="button"
          onClick={onToggleColorScheme}
          title="切换红涨绿跌 / 绿涨红跌"
          className="hidden h-7 items-center rounded-md border border-[var(--qp-border)] px-2 text-[11px] text-[var(--qp-muted)] hover:text-[var(--qp-text)] sm:flex"
        >
          {user.preferences.color_scheme === "cn_red_up" ? "红涨绿跌" : "绿涨红跌"}
        </button>

        {/* Dark / Light Toggle */}
        <button
          type="button"
          onClick={onToggleTheme}
          title="切换深色 / 浅色看盘主题"
          className="flex h-7 w-7 items-center justify-center rounded-md border border-[var(--qp-border)] text-[var(--qp-muted)] hover:text-[var(--qp-text)]"
        >
          {user.preferences.theme === "dark" ? (
            <Sun className="h-3.5 w-3.5" />
          ) : (
            <Moon className="h-3.5 w-3.5" />
          )}
        </button>

        {/* User Badge & Logout */}
        <div className="flex items-center gap-1.5 pl-1 text-xs">
          <span className="hidden items-center gap-1.5 font-medium text-[var(--qp-muted)] md:inline-flex">
            <span>{user.username}</span>
            {user.role === "ADMIN" && (
              <span className="rounded bg-blue-500/15 px-1.5 py-0.5 text-[10px] font-medium text-blue-500 dark:text-blue-400">
                管理员
              </span>
            )}
          </span>
          <button
            type="button"
            onClick={onLogout}
            title="退出登录"
            className="flex h-7 w-7 items-center justify-center rounded-md text-[var(--qp-muted)] hover:bg-red-500/10 hover:text-red-400"
          >
            <LogOut className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>
    </header>
  );
}
