import { useEffect, useMemo, useRef, useState } from "react";
import {
  CheckSquare,
  ChevronDown,
  Pencil,
  Play,
  Plus,
  Power,
  PowerOff,
  Search,
  Sparkles,
  Trash2,
} from "lucide-react";
import { api, ApiClientError } from "../../api/client";
import { NumberStepper } from "../common/NumberStepper";
import type {
  AdjustMode,
  AlertRuleItem,
  AlertTemplateInfo,
  AlertTimeframe,
  WatchedSecurityOption,
  WatchGroup,
  WebhookChannelItem,
} from "../../api/types";

const INTRADAY_T_TEMPLATES = new Set([
  "INTRA_UP_PULLBACK_AVGP",
  "INTRA_DOWN_REBOUND_AVGP",
  "INTRA_CROSS_UP_AVGP_MACD",
  "INTRA_CROSS_DOWN_AVGP_MACD",
]);

const formatPriceLiteral = (val: number): string => {
  const s = Number(val.toFixed(4)).toString();
  return s || "0";
};

function generateTemplateFormula(
  key: string,
  params: { targetPrice: number; period: number; days: number; pct: number; yieldPct: number }
): string {
  const k = key.toUpperCase();
  const tp = formatPriceLiteral(Math.max(0.0001, params.targetPrice));
  const p = Math.max(1, Math.min(1000, Math.round(params.period)));
  const d = Math.max(1, Math.min(30, Math.round(params.days)));
  const pct = Number(Math.max(0.05, Math.min(20, params.pct)).toFixed(2));
  const y = Number(Math.max(0.1, Math.min(50, params.yieldPct)).toFixed(2));

  switch (k) {
    case "PRICE_REACH_UP":
      return `C >= ${tp}`;
    case "PRICE_REACH_DOWN":
      return `C <= ${tp}`;
    case "INTRA_UP_PULLBACK_AVGP": {
      const ip = Number(Math.max(0.05, Math.min(5, params.pct)).toFixed(2));
      return `{ 正T低吸：日内均价线上行，股价下踩分时均价线企稳 + 分时MACD转强 }\n日内上升 := SLOPE(AVGP, 15) > 0 AND COUNT(C >= AVGP, 20) >= 13;\n下踩均线 := ABS(C - AVGP) / AVGP * 100 <= ${ip} AND C >= REF(C, 1);\nDIF := EMA(C, 12) - EMA(C, 26);\nDEA := EMA(DIF, 9);\nHBAR := (DIF - DEA) * 2;\n动能企稳 := CROSS(DIF, DEA) OR (HBAR < 0 AND HBAR > REF(HBAR, 1)) OR DIF > DEA;\n日内上升 AND 下踩均线 AND 动能企稳`;
    }
    case "INTRA_DOWN_REBOUND_AVGP": {
      const ip = Number(Math.max(0.05, Math.min(5, params.pct)).toFixed(2));
      return `{ 倒T高抛：日内均价线下行，股价反抽顶到分时均价线受阻 + 分时MACD走弱 }\n日内下跌 := SLOPE(AVGP, 15) < 0 AND COUNT(C <= AVGP, 20) >= 13;\n顶到均线 := ABS(C - AVGP) / AVGP * 100 <= ${ip} AND C <= REF(C, 1);\nDIF := EMA(C, 12) - EMA(C, 26);\nDEA := EMA(DIF, 9);\nHBAR := (DIF - DEA) * 2;\n动能受阻 := CROSS(DEA, DIF) OR (HBAR > 0 AND HBAR < REF(HBAR, 1)) OR DIF < DEA;\n日内下跌 AND 顶到均线 AND 动能受阻`;
    }
    case "INTRA_CROSS_UP_AVGP_MACD":
      return `{ 分时上穿日内均价线 + 分时MACD金叉共振 }\nDIF := EMA(C, 12) - EMA(C, 26);\nDEA := EMA(DIF, 9);\n(CROSS(C, AVGP) AND DIF >= DEA) OR (C >= AVGP AND CROSS(DIF, DEA))`;
    case "INTRA_CROSS_DOWN_AVGP_MACD":
      return `{ 分时跌破日内均价线 + 分时MACD死叉共振 }\nDIF := EMA(C, 12) - EMA(C, 26);\nDEA := EMA(DIF, 9);\n(CROSS(AVGP, C) AND DIF <= DEA) OR (C <= AVGP AND CROSS(DEA, DIF))`;
    case "PRICE_CROSS_UP_MA":
      return `CROSS(C, MA(C, ${p}))`;
    case "PRICE_CROSS_DOWN_MA":
      return `CROSS(MA(C, ${p}), C)`;
    case "PRICE_PROJECTED_UP_MA":
      return `C <= MA(C, ${p}) AND C >= PMA(C, ${p})`;
    case "SLOPE_ETA_UP_MA":
      return `CROSS_ETA(C, MA(C, ${p}), 5) <= ${d}`;
    case "SLOPE_ETA_DOWN_MA":
      return `CROSS_ETA(MA(C, ${p}), C, 5) <= ${d}`;
    case "TOUCH_PMA_ZONE":
      return `ABS(C - PMA(C, ${p})) / PMA(C, ${p}) * 100 <= ${pct}`;
    case "MACD_GOLD_CROSS":
      return "DIF := EMA(C, 12) - EMA(C, 26);\nDEA := EMA(DIF, 9);\nCROSS(DIF, DEA)";
    case "MACD_DEAD_CROSS":
      return "DIF := EMA(C, 12) - EMA(C, 26);\nDEA := EMA(DIF, 9);\nCROSS(DEA, DIF)";
    case "MACD_GREEN_SHRINK":
      return "DIF := EMA(C, 12) - EMA(C, 26);\nDEA := EMA(DIF, 9);\nHBAR := (DIF - DEA) * 2;\nHBAR < 0 AND HBAR > REF(HBAR, 1)";
    case "MACD_RED_GROW":
      return "DIF := EMA(C, 12) - EMA(C, 26);\nDEA := EMA(DIF, 9);\nHBAR := (DIF - DEA) * 2;\nHBAR > 0 AND HBAR > REF(HBAR, 1)";
    case "BOLL_NARROW":
      return "MID := MA(C, 20);\nW := STD(C, 20) * 4 / MID * 100;\nW < REF(W, 1)";
    case "BOLL_EXPAND":
      return "MID := MA(C, 20);\nW := STD(C, 20) * 4 / MID * 100;\nW > REF(W, 1)";
    case "BOLL_BREAK_UPPER":
      return "MID := MA(C, 20);\nUP := MID + 2 * STD(C, 20);\nCROSS(C, UP)";
    case "BOLL_BREAK_LOWER":
      return "MID := MA(C, 20);\nDN := MID - 2 * STD(C, 20);\nCROSS(DN, C)";
    case "YIELD_ABOVE":
      return `TTM_YIELD >= ${y}`;
    default:
      return "";
  }
}

export function AlertsView({
  groups,
  watchedSecurities = [],
  templates,
  presetScope,
  alertTick = 0,
  onClearPreset,
}: {
  groups: WatchGroup[];
  watchedSecurities?: WatchedSecurityOption[];
  templates: AlertTemplateInfo[];
  presetScope: {
    scope: "SINGLE" | "GROUP" | "ALL_WATCHED";
    securityUid?: string;
    groupId?: number | null;
  } | null;
  alertTick?: number;
  onClearPreset: () => void;
}) {
  const [rules, setRules] = useState<AlertRuleItem[]>([]);
  const [channels, setChannels] = useState<WebhookChannelItem[]>([]);
  const [selectedIds, setSelectedIds] = useState<number[]>([]);
  const [filterGroupId, setFilterGroupId] = useState<number | "ALL">("ALL");
  const [showCreator, setShowCreator] = useState(false);
  const [editingRuleId, setEditingRuleId] = useState<number | null>(null);

  // Rule form state
  const defaultWatchedUid = watchedSecurities[0]?.security_uid || "";
  const [ruleName, setRuleName] = useState("");
  const [scopeType, setScopeType] = useState<"SINGLE" | "GROUP" | "ALL_WATCHED">("SINGLE");
  const [securityUid, setSecurityUid] = useState(defaultWatchedUid);
  const [securityNameFallback, setSecurityNameFallback] = useState("");
  const [secQuery, setSecQuery] = useState("");
  const [secDropdownOpen, setSecDropdownOpen] = useState(false);
  const [secHighlightIdx, setSecHighlightIdx] = useState(0);
  const secComboRef = useRef<HTMLDivElement | null>(null);
  const [groupId, setGroupId] = useState<number | "">("");
  const [excludedText, setExcludedText] = useState("");

  const [templateKey, setTemplateKey] = useState("PRICE_CROSS_UP_MA");
  const [targetPrice, setTargetPrice] = useState(100);
  const [period, setPeriod] = useState(120);
  const [days, setDays] = useState(5);
  const [pct, setPct] = useState(0.8);
  const [yieldPct, setYieldPct] = useState(4.5);
  const [customExpr, setCustomExpr] = useState("CROSS(C, MA(C, 120))");
  const [previewUid, setPreviewUid] = useState(defaultWatchedUid || "SH.000001");
  const [previewData, setPreviewData] = useState<{
    output_names: string[];
    required_lookback: number;
    preview: Array<{ bar_date: string; values: Record<string, number | null> }>;
  } | null>(null);

  const [timeframe, setTimeframe] = useState<AlertTimeframe>("1d");
  const [adjustMode, setAdjustMode] = useState<AdjustMode>("qfq");
  const [triggerStage, setTriggerStage] = useState<"INTRADAY" | "CLOSE" | "BOTH">("BOTH");
  const [rearmMode, setRearmMode] = useState<"EDGE" | "ONCE" | "DAILY">("EDGE");
  const [channelMode, setChannelMode] = useState<"ALL" | "CUSTOM" | "NONE">("ALL");
  const [chosenChannels, setChosenChannels] = useState<number[]>([]);
  const [ruleEnabled, setRuleEnabled] = useState(true);
  const [error, setError] = useState("");
  const nonMin1PrefRef = useRef<{ adjust: AdjustMode; stage: "INTRADAY" | "CLOSE" | "BOTH" }>({
    adjust: "qfq",
    stage: "BOTH",
  });
  const secListRef = useRef<HTMLDivElement | null>(null);

  const reloadAll = () => {
    api
      .listAlertRules()
      .then((nextRules) => {
        setRules(nextRules);
        const validIds = new Set(nextRules.map((item) => item.id));
        setSelectedIds((prev) => prev.filter((id) => validIds.has(id)));
      })
      .catch(() => {});
    api.listChannels().then(setChannels).catch(() => {});
  };

  useEffect(() => {
    reloadAll();
  }, [alertTick]);

  useEffect(() => {
    if (!securityUid && watchedSecurities.length > 0) {
      setSecurityUid(watchedSecurities[0].security_uid);
      setPreviewUid(watchedSecurities[0].security_uid);
    }
  }, [watchedSecurities, securityUid]);

  useEffect(() => {
    if (!secDropdownOpen || !secListRef.current) return;
    const itemEl = secListRef.current.querySelector<HTMLElement>(
      `[data-sec-idx="${secHighlightIdx}"]`
    );
    itemEl?.scrollIntoView({ block: "nearest" });
  }, [secDropdownOpen, secHighlightIdx]);

  const filteredWatchedSecurities = useMemo(() => {
    const q = secQuery.trim().toLowerCase();
    if (!q) return watchedSecurities;
    return watchedSecurities.filter(
      (item) =>
        item.security_uid.toLowerCase().includes(q) ||
        item.code.toLowerCase().includes(q) ||
        item.name.toLowerCase().includes(q) ||
        item.pinyin_abbr.toLowerCase().includes(q)
    );
  }, [watchedSecurities, secQuery]);

  const selectedSecurityObj = useMemo(
    () => watchedSecurities.find((item) => item.security_uid === securityUid) || null,
    [watchedSecurities, securityUid]
  );

  const selectedSecurityLabel = selectedSecurityObj
    ? `${selectedSecurityObj.name} (${selectedSecurityObj.security_uid})`
    : securityUid
      ? securityNameFallback
        ? `${securityNameFallback} (${securityUid})`
        : securityUid
      : "";

  const resetForm = () => {
    const firstUid = watchedSecurities[0]?.security_uid || "";
    setEditingRuleId(null);
    setRuleName("");
    setScopeType("SINGLE");
    setSecurityUid(firstUid);
    setSecurityNameFallback("");
    setSecQuery("");
    setSecDropdownOpen(false);
    setGroupId("");
    setExcludedText("");
    setTemplateKey("PRICE_CROSS_UP_MA");
    setTargetPrice(100);
    setPeriod(120);
    setDays(5);
    setPct(0.8);
    setYieldPct(4.5);
    setCustomExpr("CROSS(C, MA(C, 120))");
    setPreviewUid(firstUid || "SH.000001");
    setPreviewData(null);
    setTimeframe("1d");
    setAdjustMode("qfq");
    setTriggerStage("BOTH");
    nonMin1PrefRef.current = { adjust: "qfq", stage: "BOTH" };
    setRearmMode("EDGE");
    setChannelMode("ALL");
    setChosenChannels([]);
    setRuleEnabled(true);
    setError("");
  };

  useEffect(() => {
    if (!presetScope) return;
    resetForm();
    setShowCreator(true);
    setScopeType(presetScope.scope);
    if (presetScope.securityUid) {
      setSecurityUid(presetScope.securityUid);
      setPreviewUid(presetScope.securityUid);
    }
    if (presetScope.groupId) setGroupId(presetScope.groupId);
    onClearPreset();
  }, [presetScope, onClearPreset]);

  const customGroups = groups.filter((g) => g.id !== null) as Array<WatchGroup & { id: number }>;
  const currentTpl = templates.find((t) => t.key === templateKey);

  const handleEditRule = (r: AlertRuleItem) => {
    setEditingRuleId(r.id);
    setShowCreator(true);
    setError("");
    setPreviewData(null);
    setRuleName(r.name);
    setScopeType(r.scope_type);
    setSecurityUid(r.security_uid || defaultWatchedUid);
    setSecurityNameFallback(r.security_name || "");
    setSecQuery("");
    setSecDropdownOpen(false);
    setGroupId(r.group_id ?? "");
    setExcludedText((r.excluded_uids || []).join(", "));
    setTemplateKey(r.template_key || "CUSTOM_FORMULA");
    const tp = r.template_params || {};
    setTargetPrice(typeof tp.target_price === "number" ? tp.target_price : 100);
    setPeriod(typeof tp.period === "number" ? tp.period : 120);
    setDays(typeof tp.days === "number" ? tp.days : 5);
    setPct(
      typeof tp.pct === "number" ? tp.pct : INTRADAY_T_TEMPLATES.has(r.template_key) ? 0.35 : 0.8
    );
    setYieldPct(typeof tp.yield_pct === "number" ? tp.yield_pct : 4.5);
    setCustomExpr(r.condition_expr);
    if (r.security_uid) setPreviewUid(r.security_uid);
    setTimeframe(r.timeframe);
    setAdjustMode(r.adjust_mode);
    setTriggerStage(r.trigger_stage);
    if (r.timeframe !== "1m") {
      nonMin1PrefRef.current = { adjust: r.adjust_mode, stage: r.trigger_stage };
    }
    setRearmMode(r.rearm_mode);
    const rawCids = r.channel_ids || [];
    const existingChannelIds = new Set(channels.map((c) => c.id));
    if (rawCids.some((c) => String(c).toLowerCase() === "all")) {
      setChannelMode("ALL");
      setChosenChannels([]);
    } else if (rawCids.length === 0) {
      setChannelMode("NONE");
      setChosenChannels([]);
    } else {
      setChannelMode("CUSTOM");
      setChosenChannels(
        rawCids.filter(
          (c): c is number =>
            typeof c === "number" && (existingChannelIds.size === 0 || existingChannelIds.has(c))
        )
      );
    }
    setRuleEnabled(r.is_enabled);
  };

  const handlePreviewCustomExpr = async () => {
    setError("");
    try {
      const res = await api.validatePreviewFormula({
        expression_text: customExpr,
        security_uid: previewUid.trim() || "SH.600519",
        timeframe,
        adjust_mode: adjustMode,
      });
      setPreviewData(res);
    } catch (err) {
      setPreviewData(null);
      setError(err instanceof ApiClientError ? err.message : "公式试算失败");
    }
  };

  const handleSaveRule = async (e: React.FormEvent) => {
    e.preventDefault();
    setError("");
    if (scopeType === "SINGLE" && !securityUid.trim()) {
      setError("请从下拉列表中选择已添加的关注证券");
      return;
    }
    if (scopeType === "GROUP" && (groupId === "" || Number(groupId) <= 0)) {
      setError("请选择要绑定监控的目标分组");
      return;
    }
    if (!customExpr.trim()) {
      setError("预警触发公式不能为空");
      return;
    }
    const validChosenChannels = chosenChannels.filter((cid) =>
      channels.some((ch) => ch.id === cid)
    );
    if (channelMode === "CUSTOM" && validChosenChannels.length === 0) {
      setError("请至少勾选一个指定的 Webhook 通道，或切换为「全部启用通道 / 仅站内记录」");
      return;
    }
    const resolvedChannelIds: Array<number | "all"> =
      channelMode === "ALL" ? ["all"] : channelMode === "NONE" ? [] : validChosenChannels;
    try {
      await api.saveAlertRule({
        id: editingRuleId ?? undefined,
        name: ruleName,
        scope_type: scopeType,
        security_uid: scopeType === "SINGLE" ? securityUid.trim() : null,
        group_id: scopeType === "GROUP" ? Number(groupId) : null,
        excluded_uids: excludedText
          .split(/[,，\s]+/)
          .map((s) => s.trim())
          .filter(Boolean),
        template_key: templateKey,
        template_params: {
          target_price: targetPrice,
          period,
          days,
          pct,
          yield_pct: yieldPct,
        },
        condition_expr: customExpr.trim(),
        timeframe,
        adjust_mode: adjustMode,
        trigger_stage: triggerStage,
        rearm_mode: rearmMode,
        channel_ids: resolvedChannelIds,
        is_enabled: ruleEnabled,
      });
      setShowCreator(false);
      resetForm();
      reloadAll();
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "保存预警规则失败");
    }
  };

  const handleBatch = async (action: "enable" | "disable" | "delete") => {
    if (selectedIds.length === 0) return;
    await api.batchAlertRules(action, selectedIds);
    setSelectedIds([]);
    reloadAll();
  };

  const handleGroupBatch = async (action: "enable" | "disable" | "delete") => {
    if (filterGroupId === "ALL") return;
    await api.batchAlertRules(action, [], filterGroupId);
    setSelectedIds([]);
    reloadAll();
  };

  const toggleSelect = (id: number) => {
    setSelectedIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
  };

  const displayedRules =
    filterGroupId === "ALL" ? rules : rules.filter((r) => r.group_id === filterGroupId);
  const allDisplayedSelected =
    displayedRules.length > 0 && displayedRules.every((r) => selectedIds.includes(r.id));

  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4 md:p-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-base font-bold">预警规则</h2>
        </div>

        <div className="flex flex-wrap items-center gap-2 text-xs">
          {customGroups.length > 0 && (
            <select
              value={filterGroupId}
              onChange={(e) => {
                setFilterGroupId(e.target.value === "ALL" ? "ALL" : Number(e.target.value));
                setSelectedIds([]);
              }}
              className="rounded-lg border border-[var(--qp-border)] bg-[var(--qp-surface)] px-2.5 py-1.5"
            >
              <option value="ALL">全部规则 ({rules.length})</option>
              {customGroups.map((g) => (
                <option key={g.id} value={g.id}>
                  分组：{g.name}
                </option>
              ))}
            </select>
          )}

          {filterGroupId !== "ALL" && selectedIds.length === 0 && (
            <>
              <button
                type="button"
                onClick={() => handleGroupBatch("enable")}
                className="rounded-md border border-emerald-500/40 bg-emerald-500/10 px-2.5 py-1.5 text-emerald-500 dark:text-emerald-400"
              >
                本组全启用
              </button>
              <button
                type="button"
                onClick={() => handleGroupBatch("disable")}
                className="rounded-md border border-amber-500/40 bg-amber-500/10 px-2.5 py-1.5 text-amber-500 dark:text-amber-400"
              >
                本组全停用
              </button>
            </>
          )}

          {selectedIds.length > 0 && (
            <>
              <button
                type="button"
                onClick={() => handleBatch("enable")}
                className="flex items-center gap-1 rounded-md border border-emerald-500/40 bg-emerald-500/10 px-2.5 py-1.5 text-emerald-500 dark:text-emerald-400"
              >
                <Power className="h-3.5 w-3.5" />
                <span>批量启用 ({selectedIds.length})</span>
              </button>
              <button
                type="button"
                onClick={() => handleBatch("disable")}
                className="flex items-center gap-1 rounded-md border border-amber-500/40 bg-amber-500/10 px-2.5 py-1.5 text-amber-500 dark:text-amber-400"
              >
                <PowerOff className="h-3.5 w-3.5" />
                <span>批量停用</span>
              </button>
              <button
                type="button"
                onClick={() => handleBatch("delete")}
                className="flex items-center gap-1 rounded-md border border-red-500/40 bg-red-500/10 px-2.5 py-1.5 text-red-400"
              >
                <Trash2 className="h-3.5 w-3.5" />
                <span>批量移除 ({selectedIds.length})</span>
              </button>
            </>
          )}
          <button
            type="button"
            onClick={() => {
              if (showCreator) {
                setShowCreator(false);
                resetForm();
              } else {
                resetForm();
                setShowCreator(true);
              }
            }}
            className="flex items-center gap-1 rounded-lg bg-blue-600 px-3 py-1.5 font-medium text-white hover:bg-blue-500"
          >
            <Plus className="h-4 w-4" />
            <span>{showCreator ? "收起规则面板" : "新建预警规则"}</span>
          </button>
        </div>
      </div>

      {showCreator && (
        <form
          onSubmit={handleSaveRule}
          className="space-y-4 rounded-xl border border-[var(--qp-border)] bg-[var(--qp-surface)] p-5 text-xs shadow-lg"
        >
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--qp-border)] pb-3">
            <span className="text-sm font-semibold">
              {editingRuleId !== null ? `编辑预警规则 #${editingRuleId}` : "新建预警规则"}
            </span>
          </div>

          {error && (
            <div className="rounded-lg border border-red-500/30 bg-red-500/10 px-3 py-2 text-red-400">
              {error}
            </div>
          )}

          {/* Scope Row — Fixed 4-column single-row grid so switching scope never shifts form height */}
          <div className="grid grid-cols-1 gap-3 md:grid-cols-4">
            <div>
              <label className="mb-1 block truncate text-[var(--qp-muted)]">监控范围</label>
              <select
                value={scopeType}
                onChange={(e) => {
                  setScopeType(e.target.value as "SINGLE" | "GROUP" | "ALL_WATCHED");
                  setSecDropdownOpen(false);
                  setSecQuery("");
                }}
                className="h-9 w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-2.5"
              >
                <option value="SINGLE">单只证券</option>
                <option value="GROUP">指定分组</option>
                <option value="ALL_WATCHED">全部关注证券</option>
              </select>
            </div>

            <div>
              <label className="mb-1 block truncate text-[var(--qp-muted)]">
                {scopeType === "SINGLE"
                  ? "目标证券"
                  : scopeType === "GROUP"
                    ? "目标分组"
                    : "监控目标"}
              </label>
              {scopeType === "SINGLE" ? (
                <div
                  ref={secComboRef}
                  className="relative"
                  onBlur={(e) => {
                    if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
                      const q = secQuery.trim().toLowerCase();
                      if (q) {
                        const exact =
                          watchedSecurities.find(
                            (it) =>
                              it.security_uid.toLowerCase() === q ||
                              it.code.toLowerCase() === q ||
                              it.name.toLowerCase() === q
                          ) ||
                          (filteredWatchedSecurities.length === 1
                            ? filteredWatchedSecurities[0]
                            : null);
                        if (exact) {
                          setSecurityUid(exact.security_uid);
                          setSecurityNameFallback(exact.name);
                          setPreviewUid(exact.security_uid);
                        }
                      }
                      setSecDropdownOpen(false);
                      setSecQuery("");
                    }
                  }}
                >
                  <div className="relative flex items-center">
                    <Search className="pointer-events-none absolute left-2.5 h-3.5 w-3.5 text-[var(--qp-muted)]" />
                    <input
                      value={secDropdownOpen ? secQuery : selectedSecurityLabel}
                      onFocus={() => {
                        setSecQuery("");
                        setSecHighlightIdx(0);
                        setSecDropdownOpen(true);
                      }}
                      onChange={(e) => {
                        setSecQuery(e.target.value);
                        setSecHighlightIdx(0);
                        setSecDropdownOpen(true);
                      }}
                      onKeyDown={(e) => {
                        if (!secDropdownOpen && (e.key === "ArrowDown" || e.key === "Enter")) {
                          e.preventDefault();
                          setSecDropdownOpen(true);
                          return;
                        }
                        if (!secDropdownOpen) return;
                        if (e.key === "ArrowDown") {
                          e.preventDefault();
                          setSecHighlightIdx((i) =>
                            filteredWatchedSecurities.length === 0
                              ? 0
                              : (i + 1) % filteredWatchedSecurities.length
                          );
                        } else if (e.key === "ArrowUp") {
                          e.preventDefault();
                          setSecHighlightIdx((i) =>
                            filteredWatchedSecurities.length === 0
                              ? 0
                              : (i - 1 + filteredWatchedSecurities.length) %
                                filteredWatchedSecurities.length
                          );
                        } else if (e.key === "Enter") {
                          e.preventDefault();
                          const hit = filteredWatchedSecurities[secHighlightIdx];
                          if (hit) {
                            setSecurityUid(hit.security_uid);
                            setSecurityNameFallback(hit.name);
                            setPreviewUid(hit.security_uid);
                            setSecDropdownOpen(false);
                            setSecQuery("");
                          }
                        } else if (e.key === "Escape") {
                          e.stopPropagation();
                          setSecDropdownOpen(false);
                          setSecQuery("");
                        }
                      }}
                      placeholder={
                        watchedSecurities.length > 0
                          ? "输入代码/名称/拼音筛选..."
                          : "请先在看盘面板添加证券"
                      }
                      className="h-9 w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] pr-7 pl-8 text-xs outline-none focus:border-blue-500"
                    />
                    <ChevronDown className="pointer-events-none absolute right-2.5 h-3.5 w-3.5 text-[var(--qp-muted)]" />
                  </div>

                  {secDropdownOpen && (
                    <div
                      ref={secListRef}
                      className="absolute right-0 left-0 top-full z-30 mt-1 max-h-56 overflow-y-auto rounded-lg border border-[var(--qp-border)] bg-[var(--qp-surface)] py-1 shadow-xl"
                    >
                      {filteredWatchedSecurities.length === 0 ? (
                        <div className="px-3 py-2.5 text-[11px] text-[var(--qp-muted)]">
                          未在已关注列表中找到匹配项，请先在看盘面板添加该证券
                        </div>
                      ) : (
                        filteredWatchedSecurities.map((item, idx) => {
                          const isSelected = item.security_uid === securityUid;
                          const isHighlighted = idx === secHighlightIdx;
                          return (
                            <button
                              key={item.security_uid}
                              type="button"
                              data-sec-idx={idx}
                              onMouseDown={(e) => e.preventDefault()}
                              onMouseEnter={() => setSecHighlightIdx(idx)}
                              onClick={() => {
                                setSecurityUid(item.security_uid);
                                setSecurityNameFallback(item.name);
                                setPreviewUid(item.security_uid);
                                setSecDropdownOpen(false);
                                setSecQuery("");
                              }}
                              className={`flex w-full items-center justify-between gap-2 px-3 py-1.5 text-left text-xs transition ${
                                isHighlighted
                                  ? "bg-blue-600/15 text-[var(--qp-text)]"
                                  : "text-[var(--qp-text)] hover:bg-[var(--qp-surface-2)]"
                              }`}
                            >
                              <div className="flex min-w-0 items-center gap-1.5">
                                <span
                                  className={`truncate ${
                                    isSelected ? "font-semibold text-blue-500 dark:text-blue-400" : ""
                                  }`}
                                >
                                  {item.name}
                                </span>
                                {item.asset_type !== "STOCK" && (
                                  <span className="rounded bg-blue-500/15 px-1 py-0.5 text-[10px] font-medium text-blue-500 dark:text-blue-400">
                                    {item.asset_type}
                                  </span>
                                )}
                              </div>
                              <span className="shrink-0 font-mono text-[11px] text-[var(--qp-muted)]">
                                {item.security_uid}
                              </span>
                            </button>
                          );
                        })
                      )}
                    </div>
                  )}
                </div>
              ) : scopeType === "GROUP" ? (
                <select
                  required
                  value={groupId}
                  onChange={(e) => setGroupId(e.target.value === "" ? "" : Number(e.target.value))}
                  className="h-9 w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-2.5"
                >
                  <option value="">请选择分组...</option>
                  {customGroups.map((g) => (
                    <option key={g.id} value={g.id}>
                      {g.name} ({g.item_count}只)
                    </option>
                  ))}
                </select>
              ) : (
                <input
                  disabled
                  value="全部关注证券"
                  className="h-9 w-full cursor-not-allowed rounded-lg border border-dashed border-[var(--qp-border)] bg-[var(--qp-bg)] px-2.5 text-[var(--qp-muted)] opacity-50"
                />
              )}
            </div>

            <div>
              <label className="mb-1 block truncate text-[var(--qp-muted)]">排除证券</label>
              <input
                disabled={scopeType === "SINGLE"}
                value={scopeType === "SINGLE" ? "" : excludedText}
                onChange={(e) => setExcludedText(e.target.value)}
                placeholder={scopeType === "SINGLE" ? "单股监控无需排除" : "如 600519, SH.000001"}
                className="h-9 w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-2.5 font-mono disabled:cursor-not-allowed disabled:border-dashed disabled:bg-[var(--qp-bg)] disabled:opacity-50"
              />
            </div>

            <div>
              <label className="mb-1 block truncate text-[var(--qp-muted)]">规则名称</label>
              <input
                value={ruleName}
                onChange={(e) => setRuleName(e.target.value)}
                placeholder="可选，如：长线组站上120日线"
                className="h-9 w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-2.5"
              />
            </div>
          </div>

          {/* Unified Template -> Formula Composer */}
          <div className="space-y-3 rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] p-3.5">
            <div className="grid grid-cols-1 items-end gap-3 md:grid-cols-12">
              <div className="md:col-span-5">
                <label className="mb-1 flex items-center gap-1 truncate text-[var(--qp-muted)]">
                  <Sparkles className="h-3 w-3 text-blue-500" />
                  <span>预设模板</span>
                </label>
                <select
                  value={templateKey}
                  onChange={(e) => {
                    const nextKey = e.target.value;
                    const wasTargetPrice =
                      templateKey === "PRICE_REACH_UP" || templateKey === "PRICE_REACH_DOWN";
                    setTemplateKey(nextKey);
                    let nextTargetPrice = targetPrice;
                    let nextPct = pct;
                    if (INTRADAY_T_TEMPLATES.has(nextKey)) {
                      if (timeframe !== "1m") {
                        nonMin1PrefRef.current = { adjust: adjustMode, stage: triggerStage };
                      }
                      setTimeframe("1m");
                      setAdjustMode("none");
                      setTriggerStage("INTRADAY");
                      if (pct > 2 || pct === 0.8) {
                        nextPct = 0.35;
                        setPct(0.35);
                      }
                    } else if (nextKey === "PRICE_REACH_UP" || nextKey === "PRICE_REACH_DOWN") {
                      if (timeframe === "1m") {
                        setTimeframe("1d");
                        setTriggerStage(nonMin1PrefRef.current.stage);
                      }
                      setAdjustMode("none");
                      if (selectedSecurityObj?.price && selectedSecurityObj.price > 0) {
                        nextTargetPrice = selectedSecurityObj.price;
                        setTargetPrice(nextTargetPrice);
                      }
                    } else if (timeframe === "1m") {
                      setTimeframe("1d");
                      setAdjustMode(nonMin1PrefRef.current.adjust);
                      setTriggerStage(nonMin1PrefRef.current.stage);
                    } else if (wasTargetPrice) {
                      setAdjustMode("qfq");
                      nonMin1PrefRef.current = { adjust: "qfq", stage: triggerStage };
                    }
                    if (nextKey !== "CUSTOM_FORMULA") {
                      const generated = generateTemplateFormula(nextKey, {
                        targetPrice: nextTargetPrice,
                        period,
                        days,
                        pct: nextPct,
                        yieldPct,
                      });
                      if (generated) setCustomExpr(generated);
                      setPreviewData(null);
                    }
                  }}
                  className="h-8 w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-surface)] px-2.5"
                >
                  {templates.map((t) => (
                    <option key={t.key} value={t.key}>
                      {t.label}
                    </option>
                  ))}
                </select>
              </div>

              <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 md:col-span-5">
                {currentTpl?.params.includes("target_price") && (
                  <div className="sm:col-span-2">
                    <label className="mb-1 block truncate text-[var(--qp-muted)]">
                      目标价格 (元)
                    </label>
                    <NumberStepper
                      min={0.001}
                      max={100000}
                      step={targetPrice < 10 ? 0.01 : 1}
                      precision={4}
                      value={targetPrice}
                      onChange={(val) => {
                        setTargetPrice(val);
                        setCustomExpr(
                          generateTemplateFormula(templateKey, {
                            targetPrice: val,
                            period,
                            days,
                            pct,
                            yieldPct,
                          })
                        );
                      }}
                      className="w-full"
                    />
                  </div>
                )}

                {currentTpl?.params.includes("period") && (
                  <div className={currentTpl.params.length === 1 ? "sm:col-span-2" : ""}>
                    <label className="mb-1 block truncate text-[var(--qp-muted)]">均线周期 N</label>
                    <NumberStepper
                      min={1}
                      max={1000}
                      value={period}
                      onChange={(val) => {
                        setPeriod(val);
                        setCustomExpr(
                          generateTemplateFormula(templateKey, {
                            targetPrice,
                            period: val,
                            days,
                            pct,
                            yieldPct,
                          })
                        );
                      }}
                      className="w-full"
                    />
                  </div>
                )}

                {currentTpl?.params.includes("days") && (
                  <div>
                    <label className="mb-1 block truncate text-[var(--qp-muted)]">
                      预计周期上限
                    </label>
                    <NumberStepper
                      min={1}
                      max={30}
                      value={days}
                      onChange={(val) => {
                        setDays(val);
                        setCustomExpr(
                          generateTemplateFormula(templateKey, {
                            targetPrice,
                            period,
                            days: val,
                            pct,
                            yieldPct,
                          })
                        );
                      }}
                      className="w-full"
                    />
                  </div>
                )}

                {currentTpl?.params.includes("pct") && (
                  <div className={currentTpl.params.length === 1 ? "sm:col-span-2" : ""}>
                    <label className="mb-1 block truncate text-[var(--qp-muted)]">
                      {INTRADAY_T_TEMPLATES.has(templateKey) ? "均价线容差 (%)" : "偏离范围 (%)"}
                    </label>
                    <NumberStepper
                      min={0.05}
                      max={INTRADAY_T_TEMPLATES.has(templateKey) ? 5 : 20}
                      step={0.05}
                      value={pct}
                      onChange={(val) => {
                        setPct(val);
                        setCustomExpr(
                          generateTemplateFormula(templateKey, {
                            targetPrice,
                            period,
                            days,
                            pct: val,
                            yieldPct,
                          })
                        );
                      }}
                      className="w-full"
                    />
                  </div>
                )}

                {currentTpl?.params.includes("yield_pct") && (
                  <div className="sm:col-span-2">
                    <label className="mb-1 block truncate text-[var(--qp-muted)]">
                      股息率阈值 (%)
                    </label>
                    <NumberStepper
                      min={0.1}
                      max={50}
                      step={0.1}
                      value={yieldPct}
                      onChange={(val) => {
                        setYieldPct(val);
                        setCustomExpr(
                          generateTemplateFormula(templateKey, {
                            targetPrice,
                            period,
                            days,
                            pct,
                            yieldPct: val,
                          })
                        );
                      }}
                      className="w-full"
                    />
                  </div>
                )}

                {(!currentTpl || currentTpl.params.length === 0) && (
                  <div className="sm:col-span-2">
                    <label className="mb-1 block truncate text-[var(--qp-muted)]">模板参数</label>
                    <div className="flex h-8 items-center rounded-lg border border-dashed border-[var(--qp-border)] px-2.5 text-[11px] text-[var(--qp-muted)] opacity-60">
                      无模板参数
                    </div>
                  </div>
                )}
              </div>

              <div className="flex items-center gap-1.5 md:col-span-2">
                <button
                  type="button"
                  disabled={templateKey === "CUSTOM_FORMULA"}
                  title="将当前模板条件以 AND 追加到下方现有公式末尾（限单行条件模板）"
                  onClick={() => {
                    const snippet = generateTemplateFormula(templateKey, {
                      targetPrice,
                      period,
                      days,
                      pct,
                      yieldPct,
                    });
                    if (!snippet) return;
                    if (!customExpr.trim()) {
                      setCustomExpr(snippet);
                    } else if (!snippet.includes(";") && !customExpr.includes(";")) {
                      setCustomExpr(`(${customExpr.trim()}) AND (${snippet})`);
                    } else {
                      setCustomExpr(snippet);
                    }
                    setPreviewData(null);
                  }}
                  className="flex h-8 w-full items-center justify-center rounded-lg border border-[var(--qp-border)] bg-[var(--qp-surface)] px-2 text-[11px] font-medium text-[var(--qp-text)] transition hover:border-blue-500/50 disabled:pointer-events-none disabled:opacity-40"
                >
                  {!customExpr.includes(";") &&
                  templateKey !== "CUSTOM_FORMULA" &&
                  !generateTemplateFormula(templateKey, {
                    targetPrice,
                    period,
                    days,
                    pct,
                    yieldPct,
                  }).includes(";")
                    ? "+ 追加 AND"
                    : "重新填入"}
                </button>
              </div>
            </div>

            <div>
              <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
                <label className="text-[var(--qp-muted)]">触发条件公式</label>
                <div className="flex items-center gap-2">
                  <span className="text-[11px] text-[var(--qp-muted)]">试算标的：</span>
                  <input
                    value={previewUid}
                    onChange={(e) => setPreviewUid(e.target.value)}
                    className="h-7 w-28 rounded border border-[var(--qp-border)] bg-[var(--qp-surface)] px-2 font-mono text-[11px]"
                  />
                  <button
                    type="button"
                    onClick={handlePreviewCustomExpr}
                    className="flex h-7 items-center gap-1 rounded-md border border-blue-500/40 bg-blue-500/10 px-2.5 text-[11px] font-medium text-blue-500 hover:bg-blue-500/20 dark:text-blue-400"
                  >
                    <Play className="h-3 w-3" />
                    <span>试算最近 5 期</span>
                  </button>
                </div>
              </div>

              <textarea
                rows={3}
                value={customExpr}
                onChange={(e) => setCustomExpr(e.target.value)}
                placeholder="如 C >= 1600、C <= 1450 或 CROSS(C, MA(C, 120)) AND V > MA(V, 20)"
                className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-surface)] p-2.5 font-mono text-xs outline-none focus:border-blue-500"
              />

              {previewData && (
                <div className="mt-2 overflow-x-auto rounded-md border border-[var(--qp-border)] bg-[var(--qp-surface)] px-3 py-2">
                  <div className="mb-1 text-[11px] text-emerald-500 dark:text-emerald-400">
                    校验通过 · 最小预热窗口：{previewData.required_lookback} 根 K 线
                  </div>
                  {previewData.preview.length > 0 && (
                    <table className="w-full text-left font-mono text-[11px]">
                      <thead>
                        <tr className="border-b border-[var(--qp-border)] text-[var(--qp-muted)]">
                          <th className="py-1 pr-3">日期</th>
                          {previewData.output_names.map((n) => (
                            <th key={n} className="py-1 pr-3 text-right">
                              {n}
                            </th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {previewData.preview.map((row) => (
                          <tr key={row.bar_date} className="border-b border-[var(--qp-border)]">
                            <td className="py-1 pr-3 text-[var(--qp-muted)]">{row.bar_date}</td>
                            {previewData.output_names.map((n) => (
                              <td key={n} className="tabular-nums py-1 pr-3 text-right">
                                {row.values[n] ?? "--"}
                              </td>
                            ))}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  )}
                </div>
              )}
            </div>
          </div>

          {/* Timing, Timeframe, Adjust & Channels */}
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-4">
            <div>
              <label className="mb-1 block text-[var(--qp-muted)]">时间级别</label>
              <select
                value={timeframe}
                onChange={(e) => {
                  const nextTf = e.target.value as AlertTimeframe;
                  if (nextTf === "1m") {
                    if (timeframe !== "1m") {
                      nonMin1PrefRef.current = { adjust: adjustMode, stage: triggerStage };
                    }
                    setTimeframe("1m");
                    setAdjustMode("none");
                    setTriggerStage("INTRADAY");
                  } else {
                    const wasMin1 = timeframe === "1m";
                    setTimeframe(nextTf);
                    if (wasMin1) {
                      setAdjustMode(nonMin1PrefRef.current.adjust);
                      setTriggerStage(nonMin1PrefRef.current.stage);
                    }
                  }
                }}
                className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-2.5 py-2"
              >
                <option value="1m">当日分时</option>
                <option value="1d">日线</option>
                <option value="1w">周线</option>
                <option value="1M">月线</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[var(--qp-muted)]">复权口径</label>
              <select
                disabled={timeframe === "1m"}
                value={timeframe === "1m" ? "none" : adjustMode}
                onChange={(e) => {
                  const nextAdj = e.target.value as AdjustMode;
                  setAdjustMode(nextAdj);
                  if (timeframe !== "1m") {
                    nonMin1PrefRef.current = { ...nonMin1PrefRef.current, adjust: nextAdj };
                  }
                }}
                className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-2.5 py-2 disabled:cursor-not-allowed disabled:opacity-55"
              >
                <option value="qfq">前复权</option>
                <option value="none">不复权</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[var(--qp-muted)]">触发阶段</label>
              <select
                disabled={timeframe === "1m"}
                value={timeframe === "1m" ? "INTRADAY" : triggerStage}
                onChange={(e) => {
                  const nextSt = e.target.value as "INTRADAY" | "CLOSE" | "BOTH";
                  setTriggerStage(nextSt);
                  if (timeframe !== "1m") {
                    nonMin1PrefRef.current = { ...nonMin1PrefRef.current, stage: nextSt };
                  }
                }}
                className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-2.5 py-2 disabled:cursor-not-allowed disabled:opacity-55"
              >
                <option value="BOTH">盘中与收盘</option>
                <option value="INTRADAY">仅盘中</option>
                <option value="CLOSE">仅收盘</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[var(--qp-muted)]">重复触发</label>
              <select
                value={rearmMode}
                onChange={(e) => setRearmMode(e.target.value as "EDGE" | "ONCE" | "DAILY")}
                className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-2.5 py-2"
              >
                <option value="EDGE">边缘触发</option>
                <option value="ONCE">仅触发一次</option>
                <option value="DAILY">每日提醒</option>
              </select>
            </div>
          </div>

          <div className="space-y-2 rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] p-3">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-[var(--qp-muted)]">通知渠道：</span>
              {(
                [
                  ["ALL", "全部启用通道"],
                  ["CUSTOM", "指定通道"],
                  ["NONE", "仅站内记录"],
                ] as const
              ).map(([mKey, mLabel]) => (
                <button
                  key={mKey}
                  type="button"
                  onClick={() => setChannelMode(mKey)}
                  className={`rounded-full px-2.5 py-0.5 transition ${
                    channelMode === mKey
                      ? "bg-blue-600 text-white"
                      : "border border-[var(--qp-border)] text-[var(--qp-muted)] hover:text-[var(--qp-text)]"
                  }`}
                >
                  {mLabel}
                </button>
              ))}
            </div>
            {channelMode === "CUSTOM" && (
              <div className="flex flex-wrap items-center gap-2 pt-1">
                {channels.length === 0 ? (
                  <span className="text-amber-500">尚未创建 Webhook 通道，请先前往「系统设置」添加通道。</span>
                ) : (
                  channels.map((ch) => {
                    const active = chosenChannels.includes(ch.id);
                    return (
                      <button
                        key={ch.id}
                        type="button"
                        onClick={() =>
                          setChosenChannels((prev) =>
                            prev.includes(ch.id)
                              ? prev.filter((x) => x !== ch.id)
                              : [...prev, ch.id]
                          )
                        }
                        className={`rounded-full px-2.5 py-0.5 ${
                          active
                            ? "bg-blue-600 text-white"
                            : "border border-[var(--qp-border)] text-[var(--qp-muted)]"
                        }`}
                      >
                        {ch.name}
                        {!ch.is_enabled ? " (已停用)" : ""}
                      </button>
                    );
                  })
                )}
              </div>
            )}
          </div>

          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => {
                setShowCreator(false);
                resetForm();
              }}
              className="rounded-lg border border-[var(--qp-border)] px-4 py-2 text-[var(--qp-muted)]"
            >
              取消
            </button>
            <button
              type="submit"
              className="rounded-lg bg-blue-600 px-4 py-2 font-medium text-white hover:bg-blue-500"
            >
              {editingRuleId !== null ? "保存规则修改" : "保存并启动监控"}
            </button>
          </div>
        </form>
      )}

      {/* Rules Table */}
      <div className="overflow-x-auto rounded-xl border border-[var(--qp-border)] bg-[var(--qp-surface)]">
        <table className="w-full text-left text-xs">
          <thead>
            <tr className="qp-th border-b border-[var(--qp-border)] text-[var(--qp-muted)]">
              <th className="w-10 px-3 py-2.5">
                <button
                  type="button"
                  onClick={() =>
                    setSelectedIds(allDisplayedSelected ? [] : displayedRules.map((r) => r.id))
                  }
                  className="flex items-center"
                >
                  <CheckSquare className="h-4 w-4" />
                </button>
              </th>
              <th className="px-3 py-2.5">规则名称</th>
              <th className="px-3 py-2.5">监控范围</th>
              <th className="px-3 py-2.5">触发条件</th>
              <th className="px-3 py-2.5">周期 / 口径</th>
              <th className="px-3 py-2.5">触发阶段</th>
              <th className="px-3 py-2.5">状态</th>
              <th className="px-3 py-2.5 text-right">操作</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-[var(--qp-border)]">
            {displayedRules.length === 0 ? (
              <tr>
                <td colSpan={8} className="px-6 py-12 text-center text-[var(--qp-muted)]">
                  暂未创建预警规则。可点击右上角「新建预警规则」，或在看盘面板对任意分组一键挂批量监控。
                </td>
              </tr>
            ) : (
              displayedRules.map((r) => {
                const checked = selectedIds.includes(r.id);
                return (
                  <tr key={r.id} className="qp-tr-row transition">
                    <td className="px-3 py-2.5">
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={() => toggleSelect(r.id)}
                      />
                    </td>
                    <td className="px-3 py-2.5 font-medium">{r.name}</td>
                    <td className="px-3 py-2.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        {r.scope_type === "SINGLE" && (
                          <span className="font-mono text-blue-500 dark:text-blue-400">
                            {r.security_uid} {r.security_name}
                          </span>
                        )}
                        {r.scope_type === "GROUP" && (
                          <span className="rounded bg-purple-500/15 px-2 py-0.5 text-purple-500 dark:text-purple-400">
                            分组：{r.group_name || r.group_id}
                          </span>
                        )}
                        {r.scope_type === "ALL_WATCHED" && (
                          <span className="rounded bg-amber-500/15 px-2 py-0.5 text-amber-600 dark:text-amber-400">
                            全部关注证券
                          </span>
                        )}
                        {r.excluded_uids && r.excluded_uids.length > 0 && (
                          <span
                            title={`已排除: ${r.excluded_uids.join(", ")}`}
                            className="rounded bg-[var(--qp-surface-2)] px-1.5 py-0.5 text-[10px] text-[var(--qp-muted)]"
                          >
                            排除 {r.excluded_uids.length} 只
                          </span>
                        )}
                      </div>
                    </td>
                    <td className="max-w-xs truncate px-3 py-2.5 font-mono text-[11px] text-[var(--qp-muted)]">
                      {r.condition_expr}
                    </td>
                    <td className="px-3 py-2.5">
                      {{ "1m": "当日分时", "1d": "日线", "1w": "周线", "1M": "月线" }[r.timeframe] ||
                        r.timeframe}
                      {r.timeframe === "1m"
                        ? ""
                        : ` · ${r.adjust_mode === "qfq" ? "前复权" : "不复权"}`}
                    </td>
                    <td className="px-3 py-2.5">
                      {
                        {
                          BOTH: "盘中与收盘",
                          INTRADAY: "仅盘中",
                          CLOSE: "仅收盘",
                        }[r.trigger_stage]
                      }
                    </td>
                    <td className="px-3 py-2.5">
                      <button
                        type="button"
                        onClick={async () => {
                          await api.batchAlertRules(r.is_enabled ? "disable" : "enable", [r.id]);
                          reloadAll();
                        }}
                        className={`rounded px-2 py-0.5 text-[11px] font-medium ${
                          r.is_enabled ? "qp-badge-positive" : "qp-badge-neutral"
                        }`}
                      >
                        {r.is_enabled ? "启用中" : "已停用"}
                      </button>
                    </td>
                    <td className="px-3 py-2.5 text-right">
                      <div className="flex items-center justify-end gap-1">
                        <button
                          type="button"
                          title="编辑规则"
                          onClick={() => handleEditRule(r)}
                          className="rounded p-1 text-[var(--qp-muted)] hover:bg-[var(--qp-surface-2)] hover:text-[var(--qp-text)]"
                        >
                          <Pencil className="h-3.5 w-3.5" />
                        </button>
                        <button
                          type="button"
                          title="删除规则"
                          onClick={async () => {
                            await api.batchAlertRules("delete", [r.id]);
                            setSelectedIds((prev) => prev.filter((id) => id !== r.id));
                            if (editingRuleId === r.id) {
                              setShowCreator(false);
                              resetForm();
                            }
                            reloadAll();
                          }}
                          className="rounded p-1 text-[var(--qp-muted)] hover:bg-red-500/15 hover:text-red-400"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </div>
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}
