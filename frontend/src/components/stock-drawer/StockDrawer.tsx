import { useEffect, useRef, useState } from "react";
import { ArrowDown, ArrowUp, BellPlus, Loader2, X } from "lucide-react";
import { api } from "../../api/client";
import type {
  AdjustMode,
  AlertRuleItem,
  ChartTimeframe,
  IntradaySessionStatus,
  WatchGroup,
  WatchTableRow,
} from "../../api/types";
import {
  ALL_MA_PERIODS,
  BOLL_COLOR_MAP,
  DEFAULT_VISIBLE_MA_PERIODS,
  INTRADAY_AVGP_COLOR,
  INTRADAY_PREV_CLOSE_COLOR,
  INTRADAY_PRICE_COLOR,
  MA_COLOR_MAP,
  StockChartAdapter,
  type ChartBarPoint,
} from "../chart-adapter";

const MA_STORAGE_KEY = "qpanel_chart_ma_periods";
const DRAWER_TF_STORAGE_KEY = "qpanel_drawer_timeframe";
const VALID_DRAWER_TIMEFRAMES: readonly ChartTimeframe[] = ["1m", "1d", "1w", "1M"];

function loadInitialTimeframe(): ChartTimeframe {
  try {
    const raw = window.localStorage.getItem(DRAWER_TF_STORAGE_KEY);
    if (raw && (VALID_DRAWER_TIMEFRAMES as readonly string[]).includes(raw)) {
      return raw as ChartTimeframe;
    }
    return "1d";
  } catch {
    return "1d";
  }
}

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

interface AtomicChartFrame {
  securityUid: string | null;
  assetType: string;
  timeframe: ChartTimeframe;
  adjustMode: AdjustMode;
  bars: ChartBarPoint[];
  overlays: Record<string, Array<number | null>>;
  subIndicators: Record<string, Record<string, Array<number | null>>>;
  prevClose: number | null;
  sessionDate: string | null;
  sessionStatus: IntradaySessionStatus | null;
  priceDecimals?: number;
}

function createEmptyChartFrame(
  timeframe: ChartTimeframe,
  adjustMode: AdjustMode,
  securityUid: string | null = null,
  assetType = "STOCK"
): AtomicChartFrame {
  return {
    securityUid,
    assetType,
    timeframe,
    adjustMode,
    bars: [],
    overlays: {},
    subIndicators: {},
    prevClose: null,
    sessionDate: null,
    sessionStatus: null,
    priceDecimals: undefined,
  };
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
  const [timeframe, setTimeframeState] = useState<ChartTimeframe>(loadInitialTimeframe);
  const [adjust, setAdjust] = useState<AdjustMode>(globalAdjust);
  const [overlayMode, setOverlayMode] = useState<"MA" | "BOLL">("MA");
  const [visibleMaPeriods, setVisibleMaPeriods] = useState<number[]>(loadInitialVisibleMas);
  const [subPaneMode, setSubPaneMode] = useState<"MACD" | "KDJ" | "RSI" | "VOL">("MACD");

  const effectiveAdjust: AdjustMode = timeframe === "1m" ? "none" : adjust;
  const [chartFrame, setChartFrame] = useState<AtomicChartFrame>(() =>
    createEmptyChartFrame(timeframe, effectiveAdjust)
  );
  const [dividends, setDividends] = useState<{
    ttm_cash: number;
    ttm_yield_pct: number | null;
    events: Array<{ ex_date: string; cash_per_share: number }>;
  }>({ ttm_cash: 0, ttm_yield_pct: null, events: [] });
  const [rules, setRules] = useState<AlertRuleItem[]>([]);
  const [loading, setLoading] = useState(false);

  const selectTimeframe = (nextTf: ChartTimeframe) => {
    setTimeframeState(nextTf);
    try {
      window.localStorage.setItem(DRAWER_TF_STORAGE_KEY, nextTf);
    } catch {
      // ignore storage write failure
    }
  };

  useEffect(() => {
    setAdjust(globalAdjust);
  }, [globalAdjust]);

  const prevUidRef = useRef<string | null>(null);
  const reqSeqRef = useRef<number>(0);
  const activeQueryKeyRef = useRef<string>("");
  const silentInFlightKeyRef = useRef<string | null>(null);
  const silentPendingRef = useRef<boolean>(false);

  // Foreground fetch: user actively opened drawer or switched security / timeframe / adjust mode
  useEffect(() => {
    if (!row) {
      prevUidRef.current = null;
      activeQueryKeyRef.current = "";
      silentInFlightKeyRef.current = null;
      silentPendingRef.current = false;
      return;
    }
    const targetUid = row.security_uid;
    const targetAssetType = row.asset_type;
    const queryKey = `${targetUid}:${timeframe}:${effectiveAdjust}`;
    activeQueryKeyRef.current = queryKey;
    silentInFlightKeyRef.current = null;
    silentPendingRef.current = false;

    const seq = ++reqSeqRef.current;
    const isNewSecurity = prevUidRef.current !== targetUid;
    if (isNewSecurity) {
      prevUidRef.current = targetUid;
      setDividends({ ttm_cash: 0, ttm_yield_pct: null, events: [] });
      setRules([]);
    }

    setLoading(true);
    api
      .getSecurityChart(targetUid, timeframe, effectiveAdjust)
      .then((res) => {
        if (seq !== reqSeqRef.current || activeQueryKeyRef.current !== queryKey) return;
        setChartFrame({
          securityUid: targetUid,
          assetType: targetAssetType,
          timeframe,
          adjustMode: effectiveAdjust,
          bars: res.bars,
          overlays: res.overlays || {},
          subIndicators: res.sub_indicators || {},
          prevClose: res.prev_close ?? null,
          sessionDate: res.session_date ?? null,
          sessionStatus: res.session_status ?? null,
          priceDecimals: res.price_decimals,
        });
        setDividends(res.dividends);
        setRules(res.rules);
      })
      .catch(() => {
        if (seq === reqSeqRef.current && activeQueryKeyRef.current === queryKey) {
          setChartFrame(createEmptyChartFrame(timeframe, effectiveAdjust, targetUid, targetAssetType));
          if (isNewSecurity) {
            setDividends({ ttm_cash: 0, ttm_yield_pct: null, events: [] });
            setRules([]);
          }
        }
      })
      .finally(() => {
        if (seq === reqSeqRef.current) setLoading(false);
      });
  }, [row?.security_uid, row?.asset_type, timeframe, effectiveAdjust]);

  // Background 3s SSE `marketTick` refresh: silent (no spinner flicker), single-flight coalesced, preserves rendered canvas on transient errors
  useEffect(() => {
    if (!row || marketTick <= 0 || loading) return;
    if (typeof document !== "undefined" && document.visibilityState === "hidden") return;

    const targetUid = row.security_uid;
    const targetAssetType = row.asset_type;
    const queryKey = `${targetUid}:${timeframe}:${effectiveAdjust}`;
    if (activeQueryKeyRef.current !== queryKey) return;

    const runSilentRefresh = () => {
      if (activeQueryKeyRef.current !== queryKey) return;
      if (silentInFlightKeyRef.current === queryKey) {
        silentPendingRef.current = true;
        return;
      }
      silentInFlightKeyRef.current = queryKey;
      const anchorSeq = reqSeqRef.current;

      api
        .getSecurityChart(targetUid, timeframe, effectiveAdjust)
        .then((res) => {
          if (anchorSeq !== reqSeqRef.current || activeQueryKeyRef.current !== queryKey) return;
          setChartFrame({
            securityUid: targetUid,
            assetType: targetAssetType,
            timeframe,
            adjustMode: effectiveAdjust,
            bars: res.bars,
            overlays: res.overlays || {},
            subIndicators: res.sub_indicators || {},
            prevClose: res.prev_close ?? null,
            sessionDate: res.session_date ?? null,
            sessionStatus: res.session_status ?? null,
            priceDecimals: res.price_decimals,
          });
          setDividends(res.dividends);
          setRules(res.rules);
        })
        .catch(() => {
          // Keep existing rendered chartFrame untouched on transient background polling hiccup
        })
        .finally(() => {
          if (silentInFlightKeyRef.current === queryKey) {
            silentInFlightKeyRef.current = null;
          }
          if (silentPendingRef.current && activeQueryKeyRef.current === queryKey && anchorSeq === reqSeqRef.current) {
            silentPendingRef.current = false;
            runSilentRefresh();
          }
        });
    };

    runSilentRefresh();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [marketTick]);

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

  const isSameSecurityFrame = chartFrame.securityUid === row.security_uid;
  const pct = row.change_pct;
  const priceDec = getPriceDecimals(
    row.asset_type,
    row.price,
    isSameSecurityFrame ? (chartFrame.priceDecimals ?? row.price_decimals) : row.price_decimals
  );
  const framePriceDec = getPriceDecimals(
    chartFrame.assetType || row.asset_type,
    isSameSecurityFrame ? row.price : null,
    chartFrame.priceDecimals
  );
  const priceTone =
    row.is_suspended || pct === null ? "" : pct > 0 ? "qp-up-text" : pct < 0 ? "qp-down-text" : "";
  const curIdx = allRows.findIndex((r) => r.security_uid === row.security_uid);

  const isIntradayControl = timeframe === "1m";
  const avgLineLabel = row.asset_type === "INDEX" ? "领先" : "均价";
  const frameAvgLineLabel = chartFrame.assetType === "INDEX" ? "领先" : "均价";
  const activeIntradayPrevClose =
    isSameSecurityFrame && chartFrame.timeframe === "1m" ? chartFrame.prevClose : null;
  const activeSessionDate =
    isSameSecurityFrame && chartFrame.timeframe === "1m" ? chartFrame.sessionDate : null;
  const activeSessionStatus =
    isSameSecurityFrame && chartFrame.timeframe === "1m" ? chartFrame.sessionStatus : null;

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

        {/* Row 1: Chart Controls (constant layout, disabled in-place on 1m without unmounting) */}
        <div className="flex flex-wrap items-center justify-between gap-2 px-5 pt-3 text-xs">
          <div className="flex items-center gap-2">
            <div className="flex rounded-md border border-[var(--qp-border)] bg-[var(--qp-bg)] p-0.5">
              {(
                [
                  ["1m", "分时"],
                  ["1d", "日K"],
                  ["1w", "周K"],
                  ["1M", "月K"],
                ] as const
              ).map(([tf, label]) => (
                <button
                  key={tf}
                  type="button"
                  onClick={() => selectTimeframe(tf)}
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

            <div
              className={`flex rounded-md border border-[var(--qp-border)] bg-[var(--qp-bg)] p-0.5 transition-opacity ${
                isIntradayControl ? "opacity-45" : ""
              }`}
            >
              {(
                [
                  ["qfq", "前复权"],
                  ["none", "不复权"],
                ] as const
              ).map(([adj, label]) => (
                <button
                  key={adj}
                  type="button"
                  disabled={isIntradayControl}
                  onClick={() => setAdjust(adj)}
                  className={`rounded px-2.5 py-1 font-medium transition disabled:cursor-not-allowed ${
                    effectiveAdjust === adj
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
            <div
              className={`flex rounded-md border border-[var(--qp-border)] bg-[var(--qp-bg)] p-0.5 transition-opacity ${
                isIntradayControl ? "opacity-45" : ""
              }`}
            >
              {(["MA", "BOLL"] as const).map((ov) => (
                <button
                  key={ov}
                  type="button"
                  disabled={isIntradayControl}
                  onClick={() => setOverlayMode(ov)}
                  className={`rounded px-2.5 py-1 transition disabled:cursor-not-allowed ${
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

        {/* Row 2: Constant-height secondary legend / MA toggles bar (min-h-[30px], zero vertical bounce) */}
        <div className="flex min-h-[30px] flex-wrap items-center justify-between gap-2 px-5 pt-2 text-xs">
          {isIntradayControl ? (
            <>
              <div className="flex flex-wrap items-center gap-3.5 text-[11px] text-[var(--qp-text)]">
                <span className="inline-flex items-center gap-1.5">
                  <span
                    className="inline-block h-0.5 w-3.5 rounded-full"
                    style={{ backgroundColor: INTRADAY_PRICE_COLOR[theme] }}
                  />
                  <span>分时价</span>
                </span>
                <span className="inline-flex items-center gap-1.5">
                  <span
                    className="inline-block h-0.5 w-3.5 rounded-full"
                    style={{ backgroundColor: INTRADAY_AVGP_COLOR[theme] }}
                  />
                  <span>{avgLineLabel}</span>
                </span>
                <span className="inline-flex items-center gap-1.5 text-[var(--qp-muted)]">
                  <span
                    className="inline-block w-3.5 border-t border-dashed"
                    style={{ borderColor: INTRADAY_PREV_CLOSE_COLOR[theme] }}
                  />
                  <span className="tabular-nums font-mono">
                    昨收{" "}
                    {activeIntradayPrevClose !== null
                      ? activeIntradayPrevClose.toFixed(priceDec)
                      : "--"}
                  </span>
                </span>
              </div>

              <div className="flex items-center gap-1.5 font-mono text-[11px]">
                {activeSessionDate && activeSessionStatus === "live" && (
                  <span className="inline-flex items-center gap-1.5 text-emerald-500">
                    <span className="inline-block h-2 w-2 rounded-full bg-emerald-500" />
                    <span className="tabular-nums">{activeSessionDate} 盘中</span>
                  </span>
                )}
                {activeSessionDate &&
                  (activeSessionStatus === "closed" || activeSessionStatus === "pre_open") && (
                    <span className="tabular-nums text-[var(--qp-muted)]">
                      {activeSessionDate} 收盘
                    </span>
                  )}
                {activeSessionDate && activeSessionStatus === "suspended" && (
                  <span className="tabular-nums font-medium text-amber-400">
                    {activeSessionDate} 停牌前收盘
                  </span>
                )}
              </div>
            </>
          ) : overlayMode === "MA" ? (
            <>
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
            </>
          ) : (
            <div className="flex flex-wrap items-center gap-2 text-[11px] text-[var(--qp-muted)]">
              <span>布林轨道：</span>
              <span className="inline-flex items-center gap-1.5 text-[var(--qp-text)]">
                <span
                  className="inline-block h-2 w-2 rounded-full"
                  style={{ backgroundColor: BOLL_COLOR_MAP.up }}
                />
                <span>上轨</span>
              </span>
              <span>·</span>
              <span className="inline-flex items-center gap-1.5 text-[var(--qp-text)]">
                <span
                  className="inline-block h-2 w-2 rounded-full"
                  style={{ backgroundColor: BOLL_COLOR_MAP.mid }}
                />
                <span>中轨</span>
              </span>
              <span>·</span>
              <span className="inline-flex items-center gap-1.5 text-[var(--qp-text)]">
                <span
                  className="inline-block h-2 w-2 rounded-full"
                  style={{ backgroundColor: BOLL_COLOR_MAP.dn }}
                />
                <span>下轨</span>
              </span>
            </div>
          )}
        </div>

        {/* Decoupled Chart Adapter (receives committed atomic chartFrame to eliminate transition flicker) */}
        <div className="px-5 py-3">
          {loading && chartFrame.bars.length === 0 ? (
            <div className="flex h-[390px] items-center justify-center gap-2 rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] text-xs text-[var(--qp-muted)]">
              <Loader2 className="h-4 w-4 animate-spin text-blue-400" />
              <span>正在加载行情图表与指标序列...</span>
            </div>
          ) : chartFrame.bars.length === 0 ? (
            <div className="flex h-[390px] items-center justify-center rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] text-xs text-[var(--qp-muted)]">
              {isIntradayControl
                ? "当前标的暂无分时行情数据，请检查通达信行情节点连通性后点击手动刷新。"
                : "当前标的暂无历史 K 线数据，请检查通达信行情节点连通性后点击手动刷新。"}
            </div>
          ) : (
            <StockChartAdapter
              symbol={chartFrame.securityUid || row.security_uid}
              timeframe={chartFrame.timeframe}
              adjustMode={chartFrame.adjustMode}
              theme={theme}
              colorScheme={colorScheme}
              bars={chartFrame.bars}
              overlays={chartFrame.overlays}
              subIndicators={chartFrame.subIndicators}
              overlayMode={overlayMode}
              visibleMaPeriods={visibleMaPeriods}
              subPaneMode={subPaneMode}
              pricePrecision={framePriceDec}
              prevClose={chartFrame.prevClose}
              avgLineLabel={frameAvgLineLabel}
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
