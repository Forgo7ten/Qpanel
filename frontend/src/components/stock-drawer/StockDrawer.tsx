import { useEffect, useRef, useState } from "react";
import { ArrowDown, ArrowUp, BellPlus, Loader2, X } from "lucide-react";
import { api } from "../../api/client";
import type { AdjustMode, AlertRuleItem, Timeframe, WatchGroup, WatchTableRow } from "../../api/types";
import {
  ALL_MA_PERIODS,
  DEFAULT_VISIBLE_MA_PERIODS,
  MA_COLOR_MAP,
  StockChartAdapter,
  type ChartBarPoint,
} from "../chart-adapter";

const MA_STORAGE_KEY = "qpanel_chart_ma_periods";

function loadInitialVisibleMas(): number[] {
  try {
    const raw = window.localStorage.getItem(MA_STORAGE_KEY);
    if (!raw) return [...DEFAULT_VISIBLE_MA_PERIODS];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [...DEFAULT_VISIBLE_MA_PERIODS];
    return parsed.filter((x): x is number =>
      (ALL_MA_PERIODS as readonly number[]).includes(Number(x))
    );
  } catch {
    return [...DEFAULT_VISIBLE_MA_PERIODS];
  }
}

function getPriceDecimals(
  assetType?: string,
  val?: number | null,
  inferredDecimals?: number
): number {
  if (typeof inferredDecimals === "number" && inferredDecimals >= 2 && inferredDecimals <= 4) {
    return inferredDecimals;
  }
  if (assetType === "ETF") return 3;
  if (val !== null && val !== undefined && Math.abs(val * 100 - Math.round(val * 100)) > 1e-4) {
    return 3;
  }
  return 2;
}

export function StockDrawer({
  row,
  allRows,
  onSelectRow,
  onClose,
  groups,
  globalAdjust,
  theme,
  colorScheme,
  marketTick = 0,
  disableHotkeys = false,
  onGroupsChanged,
  onQuickCreateAlert,
}: {
  row: WatchTableRow | null;
  allRows: WatchTableRow[];
  onSelectRow: (row: WatchTableRow) => void;
  onClose: () => void;
  groups: WatchGroup[];
  globalAdjust: AdjustMode;
  theme: "dark" | "light";
  colorScheme: "cn_red_up" | "us_green_up";
  marketTick?: number;
  disableHotkeys?: boolean;
  onGroupsChanged: () => void;
  onQuickCreateAlert: (securityUid: string) => void;
}) {
  const [timeframe, setTimeframe] = useState<Timeframe>("1d");
  const [adjust, setAdjust] = useState<AdjustMode>(globalAdjust);
  const [overlayMode, setOverlayMode] = useState<"MA" | "BOLL">("MA");
  const [visibleMaPeriods, setVisibleMaPeriods] = useState<number[]>(loadInitialVisibleMas);
  const [subPaneMode, setSubPaneMode] = useState<"MACD" | "KDJ" | "RSI" | "VOL">("MACD");

  const [bars, setBars] = useState<ChartBarPoint[]>([]);
  const [overlays, setOverlays] = useState<Record<string, Array<number | null>>>({});
  const [subIndicators, setSubIndicators] = useState<
    Record<string, Record<string, Array<number | null>>>
  >({});
  const [dividends, setDividends] = useState<{
    ttm_cash: number;
    ttm_yield_pct: number | null;
    events: Array<{ ex_date: string; cash_per_share: number }>;
  }>({ ttm_cash: 0, ttm_yield_pct: null, events: [] });
  const [rules, setRules] = useState<AlertRuleItem[]>([]);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    setAdjust(globalAdjust);
  }, [globalAdjust]);

  const prevUidRef = useRef<string | null>(null);

  useEffect(() => {
    if (!row) {
      prevUidRef.current = null;
      return;
    }
    let cancelled = false;
    if (prevUidRef.current !== row.security_uid) {
      prevUidRef.current = row.security_uid;
      setBars([]);
      setOverlays({});
      setSubIndicators({});
      setDividends({ ttm_cash: 0, ttm_yield_pct: null, events: [] });
      setRules([]);
    }
    setLoading(true);
    api
      .getSecurityChart(row.security_uid, timeframe, adjust)
      .then((res) => {
        if (cancelled) return;
        setBars(res.bars);
        setOverlays(res.overlays || {});
        setSubIndicators(res.sub_indicators || {});
        setDividends(res.dividends);
        setRules(res.rules);
      })
      .catch(() => {
        if (!cancelled) {
          setBars([]);
          setOverlays({});
          setSubIndicators({});
          setDividends({ ttm_cash: 0, ttm_yield_pct: null, events: [] });
          setRules([]);
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [row?.security_uid, timeframe, adjust, marketTick]);

  // Keyboard ↑ / ↓ switching across stocks in current visual sorted order, Esc to close
  useEffect(() => {
    if (!row || disableHotkeys) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (
        e.target instanceof HTMLElement &&
        ["INPUT", "TEXTAREA", "SELECT"].includes(e.target.tagName)
      ) {
        return;
      }
      if (e.key === "Escape") {
        onClose();
        return;
      }
      if ((e.key === "ArrowDown" || e.key === "ArrowUp") && allRows.length > 0) {
        const idx = allRows.findIndex((r) => r.security_uid === row.security_uid);
        e.preventDefault();
        if (idx === -1) {
          onSelectRow(allRows[0]);
          return;
        }
        const nextIdx =
          e.key === "ArrowDown"
            ? (idx + 1) % allRows.length
            : (idx - 1 + allRows.length) % allRows.length;
        onSelectRow(allRows[nextIdx]);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [row, allRows, disableHotkeys, onClose, onSelectRow]);

  if (!row) return null;

  const updateVisibleMas = (next: number[]) => {
    const ordered = ALL_MA_PERIODS.filter((p) => next.includes(p));
    if (
      ordered.length === visibleMaPeriods.length &&
      ordered.every((p, idx) => p === visibleMaPeriods[idx])
    ) {
      return;
    }
    setVisibleMaPeriods(ordered);
    try {
      window.localStorage.setItem(MA_STORAGE_KEY, JSON.stringify(ordered));
    } catch {
      // ignore storage write failure
    }
  };

  const toggleMaPeriod = (period: number) => {
    if (visibleMaPeriods.includes(period)) {
      updateVisibleMas(visibleMaPeriods.filter((p) => p !== period));
    } else {
      updateVisibleMas([...visibleMaPeriods, period]);
    }
  };

  const customGroups = groups.filter((g) => g.id !== null) as Array<WatchGroup & { id: number }>;
  const toggleGroupTag = async (gid: number) => {
    const cur = row.group_ids || [];
    const next = cur.includes(gid) ? cur.filter((x) => x !== gid) : [...cur, gid];
    try {
      await api.updateWatchItemGroups(row.security_uid, next);
      onGroupsChanged();
    } catch {
      // ignore transient toggle error
    }
  };

  const pct = row.change_pct;
  const priceDec = getPriceDecimals(row.asset_type, row.price, row.price_decimals);
  const priceTone =
    row.is_suspended || pct === null ? "" : pct > 0 ? "qp-up-text" : pct < 0 ? "qp-down-text" : "";
  const curIdx = allRows.findIndex((r) => r.security_uid === row.security_uid);

  return (
    <div
      className="fixed inset-0 z-40 flex justify-end bg-black/45 backdrop-blur-[1px]"
      onClick={onClose}
    >
      <aside
        onClick={(e) => e.stopPropagation()}
        className="flex h-full w-full max-w-[820px] flex-col overflow-y-auto border-l border-[var(--qp-border)] bg-[var(--qp-surface)] shadow-2xl"
      >
        {/* Header */}
        <div className="flex items-center justify-between border-b border-[var(--qp-border)] px-5 py-3.5">
          <div className="flex flex-wrap items-baseline gap-2.5">
            <h2 className="text-lg font-bold tracking-tight">{row.name}</h2>
            <span className="rounded bg-blue-500/10 px-1.5 py-0.5 font-mono text-xs text-blue-400">
              {row.security_uid}
            </span>
            <span className={`tabular-nums font-mono text-lg font-semibold ${priceTone}`}>
              {row.price !== null ? row.price.toFixed(priceDec) : "--"}
            </span>
            {pct !== null && !row.is_suspended && (
              <span className={`tabular-nums font-mono text-xs font-medium ${priceTone}`}>
                {row.change !== null ? `${row.change > 0 ? "+" : ""}${row.change.toFixed(priceDec)} ` : ""}
                ({pct > 0 ? `+${pct.toFixed(2)}%` : `${pct.toFixed(2)}%`})
              </span>
            )}
            {row.is_suspended && (
              <span className="rounded bg-amber-500/20 px-1.5 py-0.5 text-[11px] font-medium text-amber-400">
                停牌
              </span>
            )}
            {loading && <Loader2 className="h-3.5 w-3.5 animate-spin text-blue-400" />}
          </div>

          <div className="flex items-center gap-2 text-xs text-[var(--qp-muted)]">
            {allRows.length > 1 && (
              <div className="hidden items-center gap-1 rounded-md border border-[var(--qp-border)] bg-[var(--qp-bg)] px-1.5 py-0.5 sm:flex">
                <button
                  type="button"
                  title="上一只 (↑)"
                  onClick={() => {
                    const prev =
                      curIdx <= 0 ? allRows[allRows.length - 1] : allRows[curIdx - 1];
                    onSelectRow(prev);
                  }}
                  className="rounded p-0.5 hover:bg-[var(--qp-surface-2)] hover:text-[var(--qp-text)]"
                >
                  <ArrowUp className="h-3.5 w-3.5" />
                </button>
                <span className="tabular-nums px-1 font-mono text-[11px]">
                  {curIdx >= 0 ? `${curIdx + 1}/${allRows.length}` : `--/${allRows.length}`}
                </span>
                <button
                  type="button"
                  title="下一只 (↓)"
                  onClick={() => {
                    const next =
                      curIdx === -1 || curIdx >= allRows.length - 1
                        ? allRows[0]
                        : allRows[curIdx + 1];
                    onSelectRow(next);
                  }}
                  className="rounded p-0.5 hover:bg-[var(--qp-surface-2)] hover:text-[var(--qp-text)]"
                >
                  <ArrowDown className="h-3.5 w-3.5" />
                </button>
              </div>
            )}
            <button
              type="button"
              onClick={onClose}
              className="rounded p-1 hover:bg-[var(--qp-surface-2)] hover:text-[var(--qp-text)]"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        {/* Group Tags Bar */}
        {customGroups.length > 0 && (
          <div className="flex flex-wrap items-center gap-1.5 border-b border-[var(--qp-border)] bg-[var(--qp-bg)] px-5 py-2 text-xs">
            <span className="text-[var(--qp-muted)]">所属分组：</span>
            {customGroups.map((g) => {
              const active = row.group_ids.includes(g.id);
              return (
                <button
                  key={g.id}
                  type="button"
                  onClick={() => toggleGroupTag(g.id)}
                  className={`rounded-full px-2.5 py-0.5 transition ${
                    active
                      ? "bg-blue-600 text-white"
                      : "border border-[var(--qp-border)] text-[var(--qp-muted)] hover:text-[var(--qp-text)]"
                  }`}
                >
                  {g.name}
                </button>
              );
            })}
          </div>
        )}

        {/* Chart Controls */}
        <div className="flex flex-wrap items-center justify-between gap-2 px-5 pt-3 text-xs">
          <div className="flex items-center gap-2">
            <div className="flex rounded-md border border-[var(--qp-border)] bg-[var(--qp-bg)] p-0.5">
              {(
                [
                  ["1d", "日K"],
                  ["1w", "周K"],
                  ["1M", "月K"],
                ] as const
              ).map(([tf, label]) => (
                <button
                  key={tf}
                  type="button"
                  onClick={() => setTimeframe(tf)}
                  className={`rounded px-2.5 py-1 font-medium transition ${
                    timeframe === tf
                      ? "bg-blue-600 text-white"
                      : "text-[var(--qp-muted)] hover:text-[var(--qp-text)]"
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>

            <div className="flex rounded-md border border-[var(--qp-border)] bg-[var(--qp-bg)] p-0.5">
              {(
                [
                  ["qfq", "前复权"],
                  ["none", "不复权"],
                ] as const
              ).map(([adj, label]) => (
                <button
                  key={adj}
                  type="button"
                  onClick={() => setAdjust(adj)}
                  className={`rounded px-2.5 py-1 font-medium transition ${
                    adjust === adj
                      ? "bg-blue-600 text-white"
                      : "text-[var(--qp-muted)] hover:text-[var(--qp-text)]"
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>
          </div>

          <div className="flex items-center gap-2">
            <div className="flex rounded-md border border-[var(--qp-border)] bg-[var(--qp-bg)] p-0.5">
              {(["MA", "BOLL"] as const).map((ov) => (
                <button
                  key={ov}
                  type="button"
                  onClick={() => setOverlayMode(ov)}
                  className={`rounded px-2.5 py-1 transition ${
                    overlayMode === ov
                      ? "bg-[var(--qp-surface-2)] font-semibold text-[var(--qp-text)]"
                      : "text-[var(--qp-muted)] hover:text-[var(--qp-text)]"
                  }`}
                >
                  主图 {ov}
                </button>
              ))}
            </div>
            <div className="flex rounded-md border border-[var(--qp-border)] bg-[var(--qp-bg)] p-0.5">
              {(["MACD", "KDJ", "RSI", "VOL"] as const).map((sub) => (
                <button
                  key={sub}
                  type="button"
                  onClick={() => setSubPaneMode(sub)}
                  className={`rounded px-2.5 py-1 transition ${
                    subPaneMode === sub
                      ? "bg-[var(--qp-surface-2)] font-semibold text-[var(--qp-text)]"
                      : "text-[var(--qp-muted)] hover:text-[var(--qp-text)]"
                  }`}
                >
                  {sub}
                </button>
              ))}
            </div>
          </div>
        </div>

        {/* Quick MA Checkbox Bar (MA5 / 10 / 20 / 30 / 60 / 120 / 250) */}
        {overlayMode === "MA" && (
          <div className="flex flex-wrap items-center justify-between gap-2 px-5 pt-2 text-xs">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="text-[11px] text-[var(--qp-muted)]">均线显示：</span>
              {ALL_MA_PERIODS.map((p) => {
                const checked = visibleMaPeriods.includes(p);
                const color = MA_COLOR_MAP[p];
                return (
                  <label
                    key={p}
                    className={`inline-flex cursor-pointer items-center gap-1.5 rounded-md border px-2 py-0.5 font-mono text-[11px] select-none transition ${
                      checked
                        ? "border-blue-500/40 bg-[var(--qp-surface-2)] font-medium text-[var(--qp-text)]"
                        : "border-[var(--qp-border)] bg-[var(--qp-bg)] text-[var(--qp-muted)] opacity-65 hover:opacity-100"
                    }`}
                  >
                    <input
                      type="checkbox"
                      checked={checked}
                      onChange={() => toggleMaPeriod(p)}
                      className="h-3 w-3 cursor-pointer rounded accent-blue-600"
                    />
                    <span
                      className="inline-block h-2 w-2 rounded-full"
                      style={{ backgroundColor: color }}
                    />
                    <span>MA{p}</span>
                  </label>
                );
              })}
            </div>

            <div className="flex items-center gap-1.5 text-[11px]">
              <button
                type="button"
                onClick={() => updateVisibleMas([...DEFAULT_VISIBLE_MA_PERIODS])}
                className="rounded px-1.5 py-0.5 text-[var(--qp-muted)] hover:bg-[var(--qp-surface-2)] hover:text-[var(--qp-text)]"
              >
                常用
              </button>
              <button
                type="button"
                onClick={() =>
                  updateVisibleMas(
                    visibleMaPeriods.length === ALL_MA_PERIODS.length ? [] : [...ALL_MA_PERIODS]
                  )
                }
                className="rounded px-1.5 py-0.5 text-[var(--qp-muted)] hover:bg-[var(--qp-surface-2)] hover:text-[var(--qp-text)]"
              >
                {visibleMaPeriods.length === ALL_MA_PERIODS.length ? "全隐" : "全显"}
              </button>
            </div>
          </div>
        )}

        {/* Decoupled Chart Adapter */}
        <div className="px-5 py-3">
          {loading && bars.length === 0 ? (
            <div className="flex h-[390px] items-center justify-center gap-2 rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] text-xs text-[var(--qp-muted)]">
              <Loader2 className="h-4 w-4 animate-spin text-blue-400" />
              <span>正在加载多周期 K 线与预热指标序列...</span>
            </div>
          ) : bars.length === 0 ? (
            <div className="flex h-[390px] items-center justify-center rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] text-xs text-[var(--qp-muted)]">
              当前标的暂无历史 K 线数据，请检查通达信行情节点连通性后点击手动刷新。
            </div>
          ) : (
            <StockChartAdapter
              symbol={row.security_uid}
              timeframe={timeframe}
              adjustMode={adjust}
              theme={theme}
              colorScheme={colorScheme}
              bars={bars}
              overlays={overlays}
              subIndicators={subIndicators}
              overlayMode={overlayMode}
              visibleMaPeriods={visibleMaPeriods}
              subPaneMode={subPaneMode}
              pricePrecision={priceDec}
            />
          )}
        </div>

        {/* Bottom Dual Info Cards: Active Rules + Cash Dividends */}
        <div className="grid grid-cols-1 gap-4 px-5 pb-6 md:grid-cols-2">
          <div className="rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] p-3.5 text-xs">
            <div className="mb-2.5 flex items-center justify-between">
              <span className="font-semibold">关联预警 ({rules.length})</span>
              <button
                type="button"
                onClick={() => onQuickCreateAlert(row.security_uid)}
                className="flex items-center gap-1 rounded bg-blue-600 px-2.5 py-1 font-medium text-white hover:bg-blue-500"
              >
                <BellPlus className="h-3 w-3" />
                <span>新建该股提醒</span>
              </button>
            </div>
            {rules.length === 0 ? (
              <p className="text-[var(--qp-muted)]">暂无覆盖该证券的预警规则。</p>
            ) : (
              <ul className="space-y-1.5">
                {rules.map((r) => (
                  <li
                    key={r.id}
                    className="flex items-center justify-between rounded border border-[var(--qp-border)] bg-[var(--qp-surface)] px-2.5 py-1.5"
                  >
                    <div>
                      <div className="font-medium">{r.name}</div>
                      <div className="text-[10.5px] text-[var(--qp-muted)]">
                        {{ SINGLE: "单股", GROUP: "分组", ALL_WATCHED: "全部" }[r.scope_type]} ·{" "}
                        {{ "1m": "当日分时", "1d": "日线", "1w": "周线", "1M": "月线" }[r.timeframe] ||
                          r.timeframe}{" "}
                        · {r.adjust_mode === "qfq" ? "前复权" : "不复权"} ·{" "}
                        {{ BOTH: "盘中与收盘", INTRADAY: "仅盘中", CLOSE: "仅收盘" }[r.trigger_stage]}
                      </div>
                    </div>
                    <span
                      className={`rounded px-1.5 py-0.5 text-[10px] ${
                        r.is_enabled ? "qp-badge-positive" : "qp-badge-neutral"
                      }`}
                    >
                      {r.is_enabled ? "监控中" : "已停用"}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <div className="rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] p-3.5 text-xs">
            <div className="mb-2.5 flex items-center justify-between">
              <span className="font-semibold">现金分红与 TTM 股息率</span>
              <span className="tabular-nums font-mono font-semibold text-emerald-500">
                TTM:{" "}
                {dividends.ttm_yield_pct !== null ? `${dividends.ttm_yield_pct.toFixed(2)}%` : "--"}
              </span>
            </div>
            {dividends.events.length === 0 ? (
              <p className="text-[var(--qp-muted)]">暂无历史现金分红记录。</p>
            ) : (
              <div className="max-h-40 overflow-y-auto">
                <table className="w-full text-left font-mono text-[11px]">
                  <thead>
                    <tr className="border-b border-[var(--qp-border)] text-[var(--qp-muted)]">
                      <th className="py-1">除权除息日</th>
                      <th className="py-1 text-right">每股税前派息(元)</th>
                    </tr>
                  </thead>
                  <tbody>
                    {dividends.events.slice(0, 10).map((ev) => (
                      <tr key={ev.ex_date} className="border-b border-[var(--qp-border)]">
                        <td className="py-1">{ev.ex_date}</td>
                        <td className="tabular-nums py-1 text-right">{ev.cash_per_share.toFixed(4)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </div>
      </aside>
    </div>
  );
}
