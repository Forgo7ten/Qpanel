export type AdjustMode = "qfq" | "none";
export type Timeframe = "1d" | "1w" | "1M";
export type ChartTimeframe = "1m" | Timeframe;
export type AlertTimeframe = "1m" | Timeframe;
export type IntradaySessionStatus = "live" | "closed" | "pre_open" | "suspended";

export interface UserPreferences {
  theme: "dark" | "light";
  color_scheme: "cn_red_up" | "us_green_up";
  default_adjust: AdjustMode;
}

export interface AuthUser {
  id: number;
  username: string;
  email: string;
  role: "ADMIN" | "USER";
  preferences: UserPreferences;
}

export interface WatchGroup {
  id: number | null;
  name: string;
  is_all: boolean;
  use_custom_columns: boolean;
  sort_order?: number;
  item_count: number;
}

export interface TableColumnSpec {
  id: number;
  group_id: number | null;
  column_type: "BUILTIN" | "FORMULA";
  indicator_key: string;
  display_name: string;
  timeframe: Timeframe;
  adjust_policy: "INHERIT" | "qfq" | "none";
  params: Record<string, unknown>;
  formula_id: number | null;
  expression_text?: string;
  output_format?: string;
  decimals?: number;
  sort_order: number;
}

export interface CellPayload {
  primary: number | null;
  unit?: string;
  diff_pct?: number;
  pma?: number | null;
  critical_price?: number | null;
  badge: string;
  emphasis?: "event" | "routine";
  secondary_text?: string;
  event_tag?: string | null;
  sub_text?: string;
  tone: "positive" | "negative" | "warning" | "neutral";
}

export interface WatchTableRow {
  watch_item_id: number;
  security_uid: string;
  market: string;
  code: string;
  name: string;
  asset_type: "STOCK" | "ETF" | "INDEX";
  price_decimals?: number;
  group_ids: number[];
  price: number | null;
  change: number | null;
  change_pct: number | null;
  is_suspended: boolean;
  cells: Record<string, CellPayload>;
}

export interface SyncStatus {
  in_intraday_window: boolean;
  last_sync_at: string | null;
  degraded_message: string;
}

export interface WatchedSecurityOption {
  security_uid: string;
  code: string;
  name: string;
  pinyin_abbr: string;
  asset_type: "STOCK" | "ETF" | "INDEX";
  price?: number | null;
}

export interface WatchTableData {
  group_id: number | null;
  use_custom_columns: boolean;
  global_adjust: AdjustMode;
  columns: TableColumnSpec[];
  rows: WatchTableRow[];
  watched_uids?: string[];
  watched_securities?: WatchedSecurityOption[];
  watched_groups_by_uid?: Record<string, number[]>;
  sync_status: SyncStatus;
}

export interface UserFormula {
  id: number;
  name: string;
  expression_text: string;
  output_format: "number" | "percent" | "boolean";
  decimals: number;
  required_lookback: number;
}

export interface AlertTemplateInfo {
  key: string;
  label: string;
  params: string[];
}

export interface AlertRuleItem {
  id: number;
  name: string;
  scope_type: "SINGLE" | "GROUP" | "ALL_WATCHED";
  security_uid: string | null;
  security_name: string | null;
  group_id: number | null;
  group_name: string | null;
  excluded_uids: string[];
  template_key: string;
  template_params: Record<string, unknown>;
  condition_expr: string;
  timeframe: AlertTimeframe;
  adjust_mode: AdjustMode;
  trigger_stage: "INTRADAY" | "CLOSE" | "BOTH";
  rearm_mode: "EDGE" | "ONCE" | "DAILY";
  channel_ids: Array<number | "all">;
  is_enabled: boolean;
  created_at: string;
}

export type ChannelPresetType =
  | "FEISHU_CARD"
  | "FEISHU_TEXT"
  | "TELEGRAM"
  | "PUSHPLUS"
  | "BARK"
  | "MARKDOWN"
  | "CUSTOM_JSON";

export interface WebhookChannelItem {
  id: number;
  name: string;
  preset_type: ChannelPresetType;
  http_method: string;
  url_masked: string;
  has_secret: boolean;
  secret_masked: string;
  params: Record<string, unknown>;
  headers: Record<string, string>;
  single_template: string;
  batch_template: string;
  is_enabled: boolean;
}

export interface WebhookChannelSavePayload {
  id?: number;
  name: string;
  preset_type: ChannelPresetType;
  http_method?: string;
  url?: string;
  secret?: string;
  clear_secret?: boolean;
  params?: Record<string, unknown>;
  headers?: Record<string, string>;
  single_template?: string;
  batch_template?: string;
  is_enabled?: boolean;
}

export interface NotificationLogItem {
  id: number;
  channel_name: string;
  stage: string;
  is_batch_digest: boolean;
  item_count: number;
  title: string;
  summary_text: string;
  status: "PENDING" | "SENT" | "FAILED";
  retry_count: number;
  error_code: string;
  created_at: string;
  sent_at: string | null;
}

export interface SecuritySearchHit {
  id: number;
  security_uid: string;
  market: string;
  code: string;
  name: string;
  pinyin_abbr: string;
  asset_type: "STOCK" | "ETF" | "INDEX";
}
