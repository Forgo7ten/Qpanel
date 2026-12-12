import type { AdjustMode, ChartTimeframe } from "../../api/types";

export const ALL_MA_PERIODS = [5, 10, 20, 30, 60, 120, 250] as const;
export type MaPeriod = (typeof ALL_MA_PERIODS)[number];
export const DEFAULT_VISIBLE_MA_PERIODS: MaPeriod[] = [5, 10, 20, 60];

export const MA_COLOR_MAP: Record<number, string> = {
  5: "#f59e0b",
  10: "#38bdf8",
  20: "#ec4899",
  30: "#10b981",
  60: "#a855f7",
  120: "#fb7185",
  250: "#6366f1",
};

export const BOLL_COLOR_MAP = {
  up: "#ff9600",
  mid: "#935ebd",
  dn: "#2196f3",
} as const;

export const INTRADAY_PRICE_COLOR: Record<"dark" | "light", string> = {
  dark: "#38bdf8",
  light: "#2563eb",
};

export const INTRADAY_AVGP_COLOR: Record<"dark" | "light", string> = {
  dark: "#facc15",
  light: "#d97706",
};

export const INTRADAY_PREV_CLOSE_COLOR: Record<"dark" | "light", string> = {
  dark: "#94a3b8",
  light: "#64748b",
};

export interface ChartBarPoint {
  date: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  is_dynamic: boolean;
}

/**
 * Explicit Frontend Port (`StockChartPort`) — isolates business views
 * from third-party K-line chart libraries (`klinecharts`, `lightweight-charts`, `echarts`, etc.).
 */
export interface StockChartProps {
  symbol: string;
  timeframe: ChartTimeframe;
  adjustMode: AdjustMode;
  theme: "dark" | "light";
  colorScheme: "cn_red_up" | "us_green_up";
  bars: ChartBarPoint[];
  overlays?: Record<string, Array<number | null>>;
  subIndicators?: Record<string, Record<string, Array<number | null>>>;
  overlayMode: "MA" | "BOLL";
  visibleMaPeriods?: number[];
  subPaneMode: "MACD" | "KDJ" | "RSI" | "VOL";
  pricePrecision?: number;
  prevClose?: number | null;
  avgLineLabel?: string;
}
