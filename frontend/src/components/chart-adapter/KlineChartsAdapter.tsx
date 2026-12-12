import { useEffect, useRef } from "react";
import {
  LineType,
  dispose,
  init,
  type Chart,
  type IndicatorCreate,
  type KLineData,
} from "klinecharts";
import {
  ALL_MA_PERIODS,
  DEFAULT_VISIBLE_MA_PERIODS,
  MA_COLOR_MAP,
  type MaPeriod,
  type StockChartProps,
} from "./StockChartPort";

function buildMaIndicator(
  activePeriods: readonly MaPeriod[],
  overlays: Record<string, Array<number | null>> | undefined,
  pricePrecision: number
): IndicatorCreate {
  const isVisible = activePeriods.length > 0;
  const hasPrewarmedMa = Boolean(overlays && overlays.MA5);
  const lineStyles = activePeriods.map((p) => ({
    style: LineType.Solid,
    smooth: false,
    size: 1.35,
    dashedValue: [2, 2],
    color: MA_COLOR_MAP[p] || "#f59e0b",
  }));
  const figures = activePeriods.map((p) => ({
    key: `ma${p}`,
    title: `MA${p}: `,
    type: "line",
  }));

  return {
    name: "MA",
    shortName: isVisible ? "MA" : "",
    visible: isVisible,
    precision: pricePrecision,
    calcParams: [...activePeriods],
    styles: { lines: lineStyles },
    figures,
    regenerateFigures: () => figures,
    calc: (dataList) => {
      if (activePeriods.length === 0) {
        return dataList.map(() => ({}));
      }
      if (hasPrewarmedMa && overlays) {
        return dataList.map((_, i) => {
          const pt: Record<string, number | undefined> = {};
          for (const p of activePeriods) {
            pt[`ma${p}`] = overlays[`MA${p}`]?.[i] ?? undefined;
          }
          return pt;
        });
      }
      const sums = new Array<number>(activePeriods.length).fill(0);
      return dataList.map((d, i) => {
        const pt: Record<string, number | undefined> = {};
        for (let idx = 0; idx < activePeriods.length; idx++) {
          const p = activePeriods[idx];
          sums[idx] += d.close;
          if (i >= p - 1) {
            pt[`ma${p}`] = sums[idx] / p;
            sums[idx] -= dataList[i - (p - 1)].close;
          }
        }
        return pt;
      });
    },
  };
}

function buildBollIndicator(
  overlays: Record<string, Array<number | null>> | undefined,
  pricePrecision: number
): IndicatorCreate {
  if (overlays && overlays.BOLL_MID) {
    return {
      name: "BOLL",
      shortName: "BOLL(20,2)",
      precision: pricePrecision,
      calcParams: [20, 2],
      figures: [
        { key: "up", title: "UP: ", type: "line" },
        { key: "mid", title: "MID: ", type: "line" },
        { key: "dn", title: "DN: ", type: "line" },
      ],
      calc: (dataList) =>
        dataList.map((_, i) => ({
          up: overlays.BOLL_UPPER?.[i] ?? undefined,
          mid: overlays.BOLL_MID?.[i] ?? undefined,
          dn: overlays.BOLL_LOWER?.[i] ?? undefined,
        })),
    };
  }
  return {
    name: "BOLL",
    precision: pricePrecision,
    calcParams: [20, 2],
  };
}

function buildSubPaneIndicator(
  subPaneMode: StockChartProps["subPaneMode"],
  subIndicators: StockChartProps["subIndicators"]
): IndicatorCreate {
  if (subPaneMode === "RSI") {
    const rsiArr = subIndicators?.RSI?.rsi14;
    if (rsiArr) {
      const figures = [{ key: "rsi1", title: "RSI14: ", type: "line" }];
      return {
        name: "RSI",
        shortName: "RSI(14)",
        precision: 2,
        calcParams: [14],
        figures,
        regenerateFigures: () => figures,
        calc: (dataList) => dataList.map((_, i) => ({ rsi1: rsiArr[i] ?? undefined })),
      };
    }
    return { name: "RSI", precision: 2, calcParams: [14] };
  }
  if (subPaneMode === "MACD" && subIndicators?.MACD) {
    const m = subIndicators.MACD;
    return {
      name: "MACD",
      shortName: "MACD(12,26,9)",
      precision: 3,
      calcParams: [12, 26, 9],
      calc: (dataList) =>
        dataList.map((_, i) => ({
          dif: m.dif?.[i] ?? undefined,
          dea: m.dea?.[i] ?? undefined,
          macd: m.hist?.[i] ?? undefined,
        })),
    };
  }
  if (subPaneMode === "KDJ" && subIndicators?.KDJ) {
    const kdj = subIndicators.KDJ;
    return {
      name: "KDJ",
      shortName: "KDJ(9,3,3)",
      precision: 2,
      calcParams: [9, 3, 3],
      calc: (dataList) =>
        dataList.map((_, i) => ({
          k: kdj.k?.[i] ?? undefined,
          d: kdj.d?.[i] ?? undefined,
          j: kdj.j?.[i] ?? undefined,
        })),
    };
  }
  return { name: subPaneMode, precision: 0 };
}

/**
 * Lightweight adapter backed by `klinecharts`.
 * Uses 4 orthogonal effects + `overrideIndicator` in-place so toggling individual MA lines
 * never tears down the sub-pane canvas or causes chart layout flicker.
 */
export function KlineChartsAdapter({
  symbol,
  timeframe,
  adjustMode,
  theme,
  colorScheme,
  bars,
  overlays,
  subIndicators,
  overlayMode,
  visibleMaPeriods = DEFAULT_VISIBLE_MA_PERIODS,
  subPaneMode,
  pricePrecision = 2,
}: StockChartProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<Chart | null>(null);
  const subPaneIdRef = useRef<string | null>(null);
  const seriesMetaRef = useRef<{
    key: string;
    len: number;
    firstTs: number;
    lastTs: number;
  } | null>(null);

  const activeMaPeriods = ALL_MA_PERIODS.filter((p) => visibleMaPeriods.includes(p));
  const activeMaKey = activeMaPeriods.join(",");

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const chart = init(el);
    chartRef.current = chart;

    const ro = new ResizeObserver(() => {
      chartRef.current?.resize();
    });
    ro.observe(el);

    return () => {
      ro.disconnect();
      dispose(el);
      chartRef.current = null;
      subPaneIdRef.current = null;
      seriesMetaRef.current = null;
    };
  }, []);

  // 1. Update theme & up/down palette only when theme or colorScheme changes
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;

    const upColor = colorScheme === "cn_red_up" ? "#ef4444" : "#22c55e";
    const downColor = colorScheme === "cn_red_up" ? "#22c55e" : "#ef4444";
    const isDark = theme === "dark";

    chart.setStyles({
      grid: {
        horizontal: { color: isDark ? "#1f2a3d" : "#e2e8f0" },
        vertical: { color: isDark ? "#1f2a3d" : "#e2e8f0" },
      },
      candle: {
        bar: {
          upColor,
          downColor,
          noChangeColor: "#94a3b8",
          upBorderColor: upColor,
          downBorderColor: downColor,
          noChangeBorderColor: "#94a3b8",
          upWickColor: upColor,
          downWickColor: downColor,
          noChangeWickColor: "#94a3b8",
        },
      },
      indicator: {
        bars: [
          {
            upColor,
            downColor,
            noChangeColor: "#94a3b8",
          },
        ],
      },
      xAxis: {
        axisLine: { color: isDark ? "#334155" : "#cbd5e1" },
        tickText: { color: isDark ? "#94a3b8" : "#475569" },
      },
      yAxis: {
        axisLine: { color: isDark ? "#334155" : "#cbd5e1" },
        tickText: { color: isDark ? "#94a3b8" : "#475569" },
      },
      crosshair: {
        horizontal: { line: { color: "#64748b" } },
        vertical: { line: { color: "#64748b" } },
      },
    });
  }, [theme, colorScheme]);

  // 2. Apply or incrementally update K-line series (preserving pan/zoom viewport on live intraday ticks)
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    chart.setPriceVolumePrecision(pricePrecision, 0);
    const klineData: KLineData[] = bars.map((b) => ({
      timestamp: new Date(`${b.date}T00:00:00Z`).getTime(),
      open: b.open,
      high: b.high,
      low: b.low,
      close: b.close,
      volume: b.volume,
    }));

    const seriesKey = `${symbol}:${timeframe}:${adjustMode}`;
    const firstTs = klineData[0]?.timestamp ?? 0;
    const lastTs = klineData[klineData.length - 1]?.timestamp ?? 0;
    const prev = seriesMetaRef.current;

    if (
      prev &&
      prev.key === seriesKey &&
      klineData.length > 0 &&
      prev.firstTs === firstTs &&
      (klineData.length === prev.len || klineData.length === prev.len + 1) &&
      lastTs >= prev.lastTs
    ) {
      chart.updateData(klineData[klineData.length - 1]);
    } else {
      chart.applyNewData(klineData);
    }

    seriesMetaRef.current = {
      key: seriesKey,
      len: klineData.length,
      firstTs,
      lastTs,
    };
  }, [symbol, timeframe, adjustMode, bars, pricePrecision]);

  // 3. Update main candle_pane overlay in-place via overrideIndicator (zero flicker, sub-pane untouched)
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;

    const indicatorConfig =
      overlayMode === "MA"
        ? buildMaIndicator(activeMaPeriods, overlays, pricePrecision)
        : buildBollIndicator(overlays, pricePrecision);

    if (chart.getIndicatorByPaneId("candle_pane", indicatorConfig.name)) {
      chart.overrideIndicator(indicatorConfig, "candle_pane");
    } else {
      chart.createIndicator(indicatorConfig, false, { id: "candle_pane" });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [overlayMode, activeMaKey, overlays, pricePrecision]);

  // 4. Update or switch sub-pane indicator while reusing the persistent sub-pane container & canvas
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;

    const subConfig = buildSubPaneIndicator(subPaneMode, subIndicators);
    const existingPaneId = subPaneIdRef.current;

    if (existingPaneId && chart.getDom(existingPaneId)) {
      if (chart.getIndicatorByPaneId(existingPaneId, subConfig.name)) {
        chart.overrideIndicator(subConfig, existingPaneId);
      } else {
        chart.createIndicator(subConfig, false, { id: existingPaneId });
      }
    } else {
      const createdPane = chart.createIndicator(subConfig, false, { height: 120 });
      if (typeof createdPane === "string") {
        subPaneIdRef.current = createdPane;
      }
    }
  }, [subPaneMode, subIndicators]);

  return (
    <div
      ref={containerRef}
      className="h-[390px] w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)]"
    />
  );
}
