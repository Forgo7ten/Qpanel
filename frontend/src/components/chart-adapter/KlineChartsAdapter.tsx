import { useEffect, useRef } from "react";
import {
  CandleType,
  IndicatorSeries,
  LineType,
  dispose,
  init,
  registerIndicator,
  type CandleTooltipCustomCallbackData,
  type Chart,
  type IndicatorCreate,
  type IndicatorFigure,
  type KLineData,
  type TooltipLegend,
} from "klinecharts";
import {
  ALL_MA_PERIODS,
  DEFAULT_VISIBLE_MA_PERIODS,
  INTRADAY_AVGP_COLOR,
  INTRADAY_PREV_CLOSE_COLOR,
  INTRADAY_PRICE_COLOR,
  MA_COLOR_MAP,
  type MaPeriod,
  type StockChartProps,
} from "./StockChartPort";

interface FsAvgpPoint {
  avgp?: number;
  prevClose?: number;
}

interface FsAvgpExtendData {
  avgpSeries?: Array<number | null>;
  prevClose?: number | null;
}

interface VolPoint {
  volume: number;
  ma1?: number;
  ma2?: number;
  ma3?: number;
}

const STANDARD_CANDLE_TOOLTIP: TooltipLegend[] = [
  { title: "time", value: "{time}" },
  { title: "open", value: "{open}" },
  { title: "high", value: "{high}" },
  { title: "low", value: "{low}" },
  { title: "close", value: "{close}" },
  { title: "volume", value: "{volume}" },
];

const SHANGHAI_HHMM_FMT = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});

// Module-level registration of custom intraday main-pane indicator ("FS_AVGP")
registerIndicator<FsAvgpPoint>({
  name: "FS_AVGP",
  shortName: "",
  series: IndicatorSeries.Price,
  precision: 2,
  shouldOhlc: false,
  shouldFormatBigNumber: false,
  figures: [
    { key: "avgp", title: "均价: ", type: "line" },
    { key: "prevClose", title: "昨收: ", type: "line" },
  ],
  styles: {
    lines: [
      {
        style: LineType.Solid,
        smooth: false,
        size: 1.5,
        dashedValue: [2, 2],
        color: INTRADAY_AVGP_COLOR.dark,
      },
      {
        style: LineType.Dashed,
        smooth: false,
        size: 1.0,
        dashedValue: [4, 4],
        color: INTRADAY_PREV_CLOSE_COLOR.dark,
      },
    ],
  },
  calc: (dataList, indicator) => {
    const ext = (indicator.extendData || {}) as FsAvgpExtendData;
    const avgArr = ext.avgpSeries;
    const pc =
      typeof ext.prevClose === "number" && Number.isFinite(ext.prevClose) && ext.prevClose > 0
        ? ext.prevClose
        : undefined;
    return dataList.map((_, i) => {
      const rawAvg = avgArr?.[i];
      return {
        avgp:
          typeof rawAvg === "number" && Number.isFinite(rawAvg) && rawAvg > 0
            ? rawAvg
            : undefined,
        prevClose: pc,
      };
    });
  },
});

function parseBarTimestamp(dateStr: string): number {
  const trimmed = dateStr.trim();
  if (trimmed.includes(" ")) {
    const [dPart, tPart] = trimmed.split(/\s+/, 2);
    const normTime = tPart && tPart.split(":").length === 2 ? `${tPart}:00` : tPart || "00:00:00";
    return new Date(`${dPart}T${normTime}+08:00`).getTime();
  }
  return new Date(`${trimmed}T00:00:00+08:00`).getTime();
}

function buildFsAvgpIndicator(
  extRef: { current: FsAvgpExtendData },
  avgLineLabel: string,
  theme: "dark" | "light",
  pricePrecision: number
): IndicatorCreate<FsAvgpPoint> {
  const avgpColor = INTRADAY_AVGP_COLOR[theme];
  const prevCloseColor = INTRADAY_PREV_CLOSE_COLOR[theme];
  const figures: Array<IndicatorFigure<FsAvgpPoint>> = [
    { key: "avgp", title: `${avgLineLabel}: `, type: "line" },
    { key: "prevClose", title: "昨收: ", type: "line" },
  ];
  return {
    name: "FS_AVGP",
    shortName: "",
    series: IndicatorSeries.Price,
    precision: pricePrecision,
    extendData: extRef.current,
    figures,
    regenerateFigures: () => figures,
    styles: {
      lines: [
        {
          style: LineType.Solid,
          smooth: false,
          size: 1.5,
          dashedValue: [2, 2],
          color: avgpColor,
        },
        {
          style: LineType.Dashed,
          smooth: false,
          size: 1.0,
          dashedValue: [4, 4],
          color: prevCloseColor,
        },
      ],
    },
    calc: (dataList) => {
      const avgArr = extRef.current.avgpSeries;
      const pc =
        typeof extRef.current.prevClose === "number" &&
        Number.isFinite(extRef.current.prevClose) &&
        extRef.current.prevClose > 0
          ? extRef.current.prevClose
          : undefined;
      return dataList.map((_, i) => {
        const rawAvg = avgArr?.[i];
        return {
          avgp:
            typeof rawAvg === "number" && Number.isFinite(rawAvg) && rawAvg > 0
              ? rawAvg
              : undefined,
          prevClose: pc,
        };
      });
    },
  };
}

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

function buildVolSubIndicator(
  isIntraday: boolean,
  prevCloseRef: { current: number | null | undefined }
): IndicatorCreate<VolPoint> {
  if (isIntraday) {
    const intradayVolFigure: IndicatorFigure<VolPoint> = {
      key: "volume",
      title: "现量: ",
      type: "bar",
      baseValue: 0,
      styles: (data, _indicator, defaultStyles) => {
        const barColors = defaultStyles.bars[0];
        const cur = data.current.kLineData;
        if (!cur) {
          return { color: barColors?.noChangeColor || "#94a3b8" };
        }
        const prevBarClose = data.prev.kLineData?.close;
        const pc = prevCloseRef.current;
        const refPrice =
          typeof prevBarClose === "number"
            ? prevBarClose
            : typeof pc === "number" && Number.isFinite(pc) && pc > 0
              ? pc
              : cur.close;
        const diff = cur.close - refPrice;
        if (diff > 1e-8) {
          return { color: barColors?.upColor || "#ef4444" };
        }
        if (diff < -1e-8) {
          return { color: barColors?.downColor || "#22c55e" };
        }
        return { color: barColors?.noChangeColor || "#94a3b8" };
      },
    };
    const figures = [intradayVolFigure];
    return {
      name: "VOL",
      shortName: "VOL",
      precision: 0,
      calcParams: [],
      figures,
      regenerateFigures: () => figures,
      calc: (dataList) => dataList.map((d) => ({ volume: d.volume ?? 0 })),
    };
  }

  const standardVolFigure: IndicatorFigure<VolPoint> = {
    key: "volume",
    title: "VOLUME: ",
    type: "bar",
    baseValue: 0,
    styles: (data, _indicator, defaultStyles) => {
      const barColors = defaultStyles.bars[0];
      const cur = data.current.kLineData;
      if (cur) {
        if (cur.close - cur.open > 1e-8) {
          return { color: barColors?.upColor || "#ef4444" };
        }
        if (cur.close - cur.open < -1e-8) {
          return { color: barColors?.downColor || "#22c55e" };
        }
      }
      return { color: barColors?.noChangeColor || "#94a3b8" };
    },
  };
  const params = [5, 10, 20] as const;
  const figures: Array<IndicatorFigure<VolPoint>> = [
    { key: "ma1", title: "MA5: ", type: "line" },
    { key: "ma2", title: "MA10: ", type: "line" },
    { key: "ma3", title: "MA20: ", type: "line" },
    standardVolFigure,
  ];
  return {
    name: "VOL",
    shortName: "VOL",
    precision: 0,
    calcParams: [...params],
    figures,
    regenerateFigures: () => figures,
    calc: (dataList) => {
      const sums = [0, 0, 0];
      return dataList.map((d, i) => {
        const vol = d.volume ?? 0;
        const pt: VolPoint = { volume: vol };
        for (let idx = 0; idx < params.length; idx++) {
          const p = params[idx];
          sums[idx] += vol;
          if (i >= p - 1) {
            const val = sums[idx] / p;
            if (idx === 0) pt.ma1 = val;
            else if (idx === 1) pt.ma2 = val;
            else pt.ma3 = val;
            sums[idx] -= dataList[i - (p - 1)].volume ?? 0;
          }
        }
        return pt;
      });
    },
  };
}

function buildSubPaneIndicator(
  subPaneMode: StockChartProps["subPaneMode"],
  subIndicators: StockChartProps["subIndicators"],
  isIntraday: boolean,
  prevCloseRef: { current: number | null | undefined },
  pricePrecision: number
): IndicatorCreate {
  if (subPaneMode === "VOL") {
    return buildVolSubIndicator(isIntraday, prevCloseRef);
  }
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
    const macdPrec = isIntraday && pricePrecision >= 3 ? Math.max(3, pricePrecision + 1) : 3;
    return {
      name: "MACD",
      shortName: "MACD(12,26,9)",
      precision: macdPrec,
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
 * Uses 4 orthogonal effects + `overrideIndicator` in-place so switching intraday fenshi / K-lines
 * or toggling individual MA lines never tears down the sub-pane canvas or causes layout flicker.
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
  prevClose = null,
  avgLineLabel = "均价",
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

  const isIntraday = timeframe === "1m";
  const fsExtendRef = useRef<FsAvgpExtendData>({
    avgpSeries: overlays?.AVGP,
    prevClose,
  });
  fsExtendRef.current = {
    avgpSeries: overlays?.AVGP,
    prevClose,
  };
  const prevCloseRef = useRef<number | null | undefined>(prevClose);
  prevCloseRef.current = prevClose;

  const activeMaPeriods = ALL_MA_PERIODS.filter((p) => visibleMaPeriods.includes(p));
  const activeMaKey = activeMaPeriods.join(",");

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const chart = init(el, { timezone: "Asia/Shanghai" });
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

  // 1. Update theme, candle/area mode & intraday fenshi tooltip
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;

    const upColor = colorScheme === "cn_red_up" ? "#ef4444" : "#22c55e";
    const downColor = colorScheme === "cn_red_up" ? "#22c55e" : "#ef4444";
    const isDark = theme === "dark";
    const neutralTextColor = isDark ? "#e2e8f0" : "#334155";
    const priceLineColor = INTRADAY_PRICE_COLOR[theme];

    chart.setStyles({
      grid: {
        horizontal: { color: isDark ? "#1f2a3d" : "#e2e8f0" },
        vertical: { color: isDark ? "#1f2a3d" : "#e2e8f0" },
      },
      candle: {
        type: isIntraday ? CandleType.Area : CandleType.CandleSolid,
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
        area: {
          lineSize: 1.65,
          lineColor: priceLineColor,
          value: "close",
          smooth: false,
          backgroundColor: [
            {
              offset: 0,
              color: isDark ? "rgba(56, 189, 248, 0.01)" : "rgba(37, 99, 235, 0.01)",
            },
            {
              offset: 1,
              color: isDark ? "rgba(56, 189, 248, 0.20)" : "rgba(37, 99, 235, 0.18)",
            },
          ],
          point: {
            show: false,
            animation: false,
          },
        },
        tooltip: {
          custom: isIntraday
            ? ({ current }: CandleTooltipCustomCallbackData): TooltipLegend[] => {
                const timeStr = SHANGHAI_HHMM_FMT.format(new Date(current.timestamp));
                const pc = prevCloseRef.current;
                const hasPc = typeof pc === "number" && Number.isFinite(pc) && pc > 0;
                const diff = hasPc ? current.close - pc : 0;
                const pct = hasPc ? (diff / pc) * 100 : 0;
                const toneColor = !hasPc
                  ? neutralTextColor
                  : diff > 1e-8
                    ? upColor
                    : diff < -1e-8
                      ? downColor
                      : neutralTextColor;
                const sign = diff > 1e-8 ? "+" : "";
                const changeText = hasPc
                  ? `${sign}${diff.toFixed(pricePrecision)} ${sign}${pct.toFixed(2)}%`
                  : "--";
                return [
                  { title: "时间 ", value: timeStr },
                  {
                    title: "现价 ",
                    value: { text: current.close.toFixed(pricePrecision), color: toneColor },
                  },
                  {
                    title: "涨跌 ",
                    value: { text: changeText, color: toneColor },
                  },
                  {
                    title: "现量 ",
                    value: `${Math.round(current.volume ?? 0)}手`,
                  },
                ];
              }
            : STANDARD_CANDLE_TOOLTIP,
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
  }, [theme, colorScheme, isIntraday, prevClose, pricePrecision]);

  // 2. Apply or incrementally update series (supporting 0..15 multi-point append on 1m SSE ticks)
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    chart.setPriceVolumePrecision(pricePrecision, 0);
    const klineData: KLineData[] = bars.map((b) => ({
      timestamp: parseBarTimestamp(b.date),
      open: b.open,
      high: b.high,
      low: b.low,
      close: b.close,
      volume: b.volume,
    }));

    const seriesKey = isIntraday ? `${symbol}:1m` : `${symbol}:${timeframe}:${adjustMode}`;
    const firstTs = klineData[0]?.timestamp ?? 0;
    const lastTs = klineData[klineData.length - 1]?.timestamp ?? 0;
    const prev = seriesMetaRef.current;
    const maxIncrementalAppend = isIntraday ? 15 : 1;
    const addedCount = prev ? klineData.length - prev.len : -1;

    if (
      prev &&
      prev.key === seriesKey &&
      prev.len > 0 &&
      klineData.length >= prev.len &&
      addedCount >= 0 &&
      addedCount <= maxIncrementalAppend &&
      prev.firstTs === firstTs &&
      klineData[prev.len - 1]?.timestamp === prev.lastTs &&
      lastTs >= prev.lastTs
    ) {
      for (let i = prev.len - 1; i < klineData.length; i++) {
        chart.updateData(klineData[i]);
      }
    } else {
      chart.applyNewData(klineData);
    }

    seriesMetaRef.current = {
      key: seriesKey,
      len: klineData.length,
      firstTs,
      lastTs,
    };
  }, [symbol, timeframe, adjustMode, isIntraday, bars, pricePrecision]);

  // 3. Update main candle_pane overlay in-place via overrideIndicator / atomic isStack=false swap
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;

    const indicatorConfig = isIntraday
      ? buildFsAvgpIndicator(fsExtendRef, avgLineLabel, theme, pricePrecision)
      : overlayMode === "MA"
        ? buildMaIndicator(activeMaPeriods, overlays, pricePrecision)
        : buildBollIndicator(overlays, pricePrecision);

    if (chart.getIndicatorByPaneId("candle_pane", indicatorConfig.name)) {
      chart.overrideIndicator(indicatorConfig, "candle_pane");
    } else {
      chart.createIndicator(indicatorConfig, false, { id: "candle_pane" });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isIntraday, overlayMode, activeMaKey, overlays, prevClose, avgLineLabel, theme, pricePrecision]);

  // 4. Update or switch sub-pane indicator while reusing the persistent sub-pane container & canvas
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;

    const subConfig = buildSubPaneIndicator(
      subPaneMode,
      subIndicators,
      isIntraday,
      prevCloseRef,
      pricePrecision
    );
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
  }, [subPaneMode, subIndicators, isIntraday, prevClose, pricePrecision]);

  return (
    <div
      ref={containerRef}
      className="h-[390px] w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)]"
    />
  );
}
