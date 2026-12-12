import { useEffect, useMemo, useState } from "react";
import {
  DndContext,
  PointerSensor,
  closestCenter,
  useSensor,
  useSensors,
  type DragEndEvent,
} from "@dnd-kit/core";
import {
  SortableContext,
  arrayMove,
  useSortable,
  verticalListSortingStrategy,
} from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import {
  ArrowDown,
  ArrowUp,
  Check,
  Columns3,
  GripVertical,
  Lock,
  Play,
  Plus,
  Sparkles,
  Trash2,
  X,
} from "lucide-react";
import { api, ApiClientError } from "../../api/client";
import type {
  AdjustMode,
  TableColumnSpec,
  Timeframe,
  UserFormula,
  WatchGroup,
} from "../../api/types";
import { NumberStepper } from "../common/NumberStepper";

const PRESET_MA_PERIODS = [5, 10, 20, 30, 60, 120, 250];

const DEFAULT_PERIOD_BY_IND: Record<string, number> = {
  MA: 20,
  PMA: 5,
  RSI: 14,
  BOLL: 20,
};

const BUILTIN_ITEMS = [
  { key: "MA", label: "MA 均线", desc: "含临界/预测" },
  { key: "PMA", label: "PMA 预测均线", desc: "下一期均线" },
  { key: "MACD", label: "MACD 趋势", desc: "红绿柱/金死叉" },
  { key: "BOLL", label: "BOLL 布林带", desc: "带宽/轨道突破" },
  { key: "RSI", label: "RSI 强弱", desc: "超买/超卖" },
  { key: "KDJ", label: "KDJ 随机", desc: "金死叉/极值" },
  { key: "TTM_YIELD", label: "股息率(TTM)", desc: "支持表头排序" },
] as const;

const FORMULA_EXAMPLES = [
  {
    label: "5日均线乖离率(%)",
    name: "5日乖离率",
    format: "percent" as const,
    code: "BIAS5 : (C - MA(C, 5)) / MA(C, 5) * 100;",
  },
  {
    label: "预计5日内站上MA120",
    name: "预计站上MA120",
    format: "boolean" as const,
    code: "{ 基于线性斜率预计5个周期内上穿120均线 }\nETA := CROSS_ETA(C, MA(C, 120), 5);\n预计站上 : ETA <= 5;",
  },
  {
    label: "高股息 + 站上20线",
    name: "高息突破20线",
    format: "boolean" as const,
    code: "信号 : TTM_YIELD >= 4.0 AND CROSS(C, MA(C, 20));",
  },
];

function formatAutoBuiltinName(
  indKey: string,
  tf: Timeframe,
  opts: {
    period: number;
    bollMult: number;
    macdFast: number;
    macdSlow: number;
    macdSignal: number;
    kdjN: number;
    kdjM1: number;
    kdjM2: number;
  }
): string {
  const ind = indKey.toUpperCase();
  if (ind === "TTM_YIELD") return "股息率(TTM)";
  const tfCn = { "1d": "日线", "1w": "周线", "1M": "月线" }[tf] || tf;
  if (ind === "MA" || ind === "PMA" || ind === "RSI") {
    return `${tfCn} ${ind}${opts.period}`;
  }
  if (ind === "BOLL") {
    if (Math.abs(opts.bollMult - 2.0) < 1e-6) {
      return `${tfCn} BOLL${opts.period}`;
    }
    return `${tfCn} BOLL(${opts.period},${Number(opts.bollMult.toFixed(2))})`;
  }
  if (ind === "MACD") {
    if (opts.macdFast === 12 && opts.macdSlow === 26 && opts.macdSignal === 9) {
      return `${tfCn} MACD`;
    }
    return `${tfCn} MACD(${opts.macdFast},${opts.macdSlow},${opts.macdSignal})`;
  }
  if (ind === "KDJ") {
    if (opts.kdjN === 9 && opts.kdjM1 === 3 && opts.kdjM2 === 3) {
      return `${tfCn} KDJ`;
    }
    return `${tfCn} KDJ(${opts.kdjN},${opts.kdjM1},${opts.kdjM2})`;
  }
  return `${tfCn} ${ind}`;
}

function describeColumnSpec(col: TableColumnSpec): string {
  const ind = col.indicator_key.toUpperCase();
  if (ind === "TTM_YIELD") {
    return "内置 · 滚动365天股息率 · 不复权";
  }
  const tfCn = { "1d": "日线", "1w": "周线", "1M": "月线" }[col.timeframe] || col.timeframe;
  const adjCn =
    col.adjust_policy === "INHERIT"
      ? "跟随全局复权"
      : col.adjust_policy === "qfq"
        ? "锁定前复权"
        : "锁定不复权";
  if (col.column_type === "FORMULA") {
    const fmtCn =
      col.output_format === "percent"
        ? "百分比"
        : col.output_format === "boolean"
          ? "布尔信号"
          : "数值";
    return `${tfCn} · 自定义公式 · ${fmtCn} · ${adjCn}`;
  }
  const p = col.params || {};
  let paramStr = ind;
  if (ind === "MA" || ind === "PMA" || ind === "RSI") {
    paramStr = `${ind}(${p.period ?? ""})`;
  } else if (ind === "BOLL") {
    paramStr = `BOLL(${p.period ?? 20}, ${p.mult ?? 2})`;
  } else if (ind === "MACD") {
    paramStr = `MACD(${p.fast ?? 12},${p.slow ?? 26},${p.signal ?? 9})`;
  } else if (ind === "KDJ") {
    paramStr = `KDJ(${p.n ?? 9},${p.m1 ?? 3},${p.m2 ?? 3})`;
  }
  return `${tfCn} · ${paramStr} · ${adjCn}`;
}

function SortableManageColumnRow({
  col,
  index,
  total,
  busy,
  onMoveUp,
  onMoveDown,
  onDelete,
}: {
  col: TableColumnSpec;
  index: number;
  total: number;
  busy: boolean;
  onMoveUp: () => void;
  onMoveDown: () => void;
  onDelete: () => void;
}) {
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({
    id: `mcol_${col.id}`,
  });

  const style: React.CSSProperties = {
    transform: CSS.Translate.toString(transform),
    transition,
    opacity: isDragging ? 0.8 : 1,
    position: isDragging ? "relative" : undefined,
    zIndex: isDragging ? 20 : undefined,
  };

  const isSortableHeader = col.indicator_key.toUpperCase() === "TTM_YIELD";

  return (
    <div
      ref={setNodeRef}
      style={style}
      className="flex items-center justify-between gap-2 rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-2.5 py-2 transition hover:border-blue-500/40"
    >
      <div className="flex min-w-0 items-center gap-2">
        <button
          type="button"
          {...attributes}
          {...listeners}
          title="按住上下拖拽调整列顺序"
          className="cursor-grab rounded p-1 text-[var(--qp-muted)] hover:bg-[var(--qp-surface-2)] hover:text-[var(--qp-text)] active:cursor-grabbing"
        >
          <GripVertical className="h-3.5 w-3.5" />
        </button>
        <span className="tabular-nums w-4 shrink-0 text-center font-mono text-[11px] text-[var(--qp-muted)]">
          {index + 1}
        </span>
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="truncate font-semibold text-[var(--qp-text)]">{col.display_name}</span>
            {isSortableHeader && (
              <span className="rounded bg-blue-500/15 px-1.5 py-0.5 text-[10px] font-medium text-blue-500 dark:text-blue-400">
                支持排序
              </span>
            )}
          </div>
          <div className="truncate text-[11px] text-[var(--qp-muted)]">
            {describeColumnSpec(col)}
          </div>
        </div>
      </div>

      <div className="flex shrink-0 items-center gap-0.5">
        <button
          type="button"
          disabled={busy || index === 0}
          onClick={onMoveUp}
          title="前移一列"
          className="rounded p-1 text-[var(--qp-muted)] transition hover:bg-[var(--qp-surface-2)] hover:text-[var(--qp-text)] disabled:pointer-events-none disabled:opacity-25"
        >
          <ArrowUp className="h-3.5 w-3.5" />
        </button>
        <button
          type="button"
          disabled={busy || index === total - 1}
          onClick={onMoveDown}
          title="后移一列"
          className="rounded p-1 text-[var(--qp-muted)] transition hover:bg-[var(--qp-surface-2)] hover:text-[var(--qp-text)] disabled:pointer-events-none disabled:opacity-25"
        >
          <ArrowDown className="h-3.5 w-3.5" />
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={onDelete}
          title="删除该列"
          className="ml-0.5 rounded p-1 text-[var(--qp-muted)] transition hover:bg-red-500/15 hover:text-red-400 disabled:pointer-events-none disabled:opacity-30"
        >
          <Trash2 className="h-3.5 w-3.5" />
        </button>
      </div>
    </div>
  );
}

export function AddColumnModal({
  open,
  onClose,
  groups,
  activeGroupId,
  columns,
  useCustomColumns,
  globalAdjust,
  formulas,
  defaultPreviewUid,
  onCompleted,
}: {
  open: boolean;
  onClose: () => void;
  groups: WatchGroup[];
  activeGroupId: number | null;
  columns: TableColumnSpec[];
  useCustomColumns: boolean;
  globalAdjust: AdjustMode;
  formulas: UserFormula[];
  defaultPreviewUid: string;
  onCompleted: () => void;
}) {
  const [tab, setTab] = useState<"builtin" | "formula">("builtin");
  const [localCols, setLocalCols] = useState<TableColumnSpec[]>(columns);

  // Built-in indicator state
  const [indicatorKey, setIndicatorKey] = useState("MA");
  const [timeframe, setTimeframe] = useState<Timeframe>("1d");
  const [adjustPolicy, setAdjustPolicy] = useState<"INHERIT" | "qfq" | "none">("INHERIT");
  const [period, setPeriod] = useState<number>(20);
  const [bollMult, setBollMult] = useState<number>(2.0);
  const [macdFast, setMacdFast] = useState<number>(12);
  const [macdSlow, setMacdSlow] = useState<number>(26);
  const [macdSignal, setMacdSignal] = useState<number>(9);
  const [kdjN, setKdjN] = useState<number>(9);
  const [kdjM1, setKdjM1] = useState<number>(3);
  const [kdjM2, setKdjM2] = useState<number>(3);
  const [displayName, setDisplayName] = useState("");

  // Custom MyLang formula state
  const [selectedFormulaId, setSelectedFormulaId] = useState<number | "NEW">("NEW");
  const [formulaName, setFormulaName] = useState("自定义乖离率");
  const [formulaCode, setFormulaCode] = useState("BIAS20 : (C - MA(C, 20)) / MA(C, 20) * 100;");
  const [outputFormat, setOutputFormat] = useState<"number" | "percent" | "boolean">("percent");
  const [decimals, setDecimals] = useState<number>(2);
  const [previewUid, setPreviewUid] = useState(defaultPreviewUid || "SH.600519");
  const [previewData, setPreviewData] = useState<{
    output_names: string[];
    required_lookback: number;
    preview: Array<{ bar_date: string; values: Record<string, number | null> }>;
  } | null>(null);

  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const sensors = useSensors(useSensor(PointerSensor, { activationConstraint: { distance: 4 } }));

  useEffect(() => {
    setLocalCols(columns);
  }, [columns]);

  useEffect(() => {
    if (open) {
      setError("");
      setNotice("");
      setPreviewUid(defaultPreviewUid || "SH.600519");
    }
  }, [open, defaultPreviewUid]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        onClose();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  const autoBuiltinTitle = useMemo(
    () =>
      formatAutoBuiltinName(indicatorKey, timeframe, {
        period,
        bollMult,
        macdFast,
        macdSlow,
        macdSignal,
        kdjN,
        kdjM1,
        kdjM2,
      }),
    [indicatorKey, timeframe, period, bollMult, macdFast, macdSlow, macdSignal, kdjN, kdjM1, kdjM2]
  );

  if (!open) return null;

  const activeGroupObj = groups.find((g) => g.id === activeGroupId);

  const flashNotice = (msg: string) => {
    setNotice(msg);
    window.setTimeout(() => {
      setNotice((cur) => (cur === msg ? "" : cur));
    }, 2600);
  };

  const handleToggleGroupColumnsMode = async (nextCustom: boolean) => {
    if (activeGroupId === null || nextCustom === useCustomColumns) return;
    setError("");
    setSubmitting(true);
    try {
      await api.updateGroup(activeGroupId, { use_custom_columns: nextCustom });
      onCompleted();
      flashNotice(nextCustom ? "已开启本组独立列视图" : "已切回继承全局默认列");
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "切换列视图模式失败");
    } finally {
      setSubmitting(false);
    }
  };

  const persistColumnOrder = async (nextCols: TableColumnSpec[]) => {
    const prevCols = localCols;
    setLocalCols(nextCols);
    setError("");
    try {
      await api.reorderColumns(
        nextCols.map((c) => c.id),
        activeGroupId
      );
      onCompleted();
    } catch (err) {
      setLocalCols(prevCols);
      setError(err instanceof ApiClientError ? err.message : "保存列顺序失败");
    }
  };

  const handleDragEndColumns = async (ev: DragEndEvent) => {
    const { active, over } = ev;
    if (!over || active.id === over.id) return;
    const ids = localCols.map((c) => `mcol_${c.id}`);
    const oldIdx = ids.indexOf(String(active.id));
    const newIdx = ids.indexOf(String(over.id));
    if (oldIdx === -1 || newIdx === -1) return;
    await persistColumnOrder(arrayMove(localCols, oldIdx, newIdx));
  };

  const handleMoveColumn = async (index: number, delta: -1 | 1) => {
    const target = index + delta;
    if (target < 0 || target >= localCols.length) return;
    await persistColumnOrder(arrayMove(localCols, index, target));
  };

  const handleDeleteColumn = async (col: TableColumnSpec) => {
    setError("");
    const prev = localCols;
    setLocalCols((cur) => cur.filter((c) => c.id !== col.id));
    try {
      await api.deleteColumn(col.id);
      onCompleted();
      flashNotice(`已删除列「${col.display_name}」`);
    } catch (err) {
      setLocalCols(prev);
      setError(err instanceof ApiClientError ? err.message : "删除列失败");
    }
  };

  const handleSelectIndicator = (key: string) => {
    setIndicatorKey(key);
    if (key in DEFAULT_PERIOD_BY_IND) {
      setPeriod(DEFAULT_PERIOD_BY_IND[key]);
    }
  };

  const handleAddBuiltin = async (overridePeriod?: number) => {
    setError("");
    setSubmitting(true);
    try {
      const p = overridePeriod ?? period;
      const params: Record<string, unknown> = {};
      if (["MA", "PMA", "RSI", "BOLL"].includes(indicatorKey)) {
        params.period = p;
      }
      if (indicatorKey === "BOLL") params.mult = bollMult;
      if (indicatorKey === "MACD") {
        params.fast = macdFast;
        params.slow = macdSlow;
        params.signal = macdSignal;
      }
      if (indicatorKey === "KDJ") {
        params.n = kdjN;
        params.m1 = kdjM1;
        params.m2 = kdjM2;
      }

      const finalTitle = overridePeriod
        ? formatAutoBuiltinName(indicatorKey, timeframe, {
            period: p,
            bollMult,
            macdFast,
            macdSlow,
            macdSignal,
            kdjN,
            kdjM1,
            kdjM2,
          })
        : displayName.trim() || autoBuiltinTitle;
      await api.addColumn({
        group_id: activeGroupId,
        column_type: "BUILTIN",
        indicator_key: indicatorKey,
        display_name: overridePeriod ? "" : displayName,
        timeframe,
        adjust_policy: indicatorKey === "TTM_YIELD" ? "none" : adjustPolicy,
        params,
      });
      if (!overridePeriod) setDisplayName("");
      onCompleted();
      flashNotice(`已添加列「${finalTitle}」`);
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "添加指标列失败");
    } finally {
      setSubmitting(false);
    }
  };

  const handlePreviewFormula = async () => {
    setError("");
    try {
      const adj: AdjustMode =
        adjustPolicy === "INHERIT" ? globalAdjust : adjustPolicy === "none" ? "none" : "qfq";
      const res = await api.validatePreviewFormula({
        expression_text: formulaCode,
        security_uid: previewUid.trim() || "SH.600519",
        timeframe,
        adjust_mode: adj,
      });
      setPreviewData(res);
    } catch (err) {
      setPreviewData(null);
      setError(err instanceof ApiClientError ? err.message : "公式试算失败");
    }
  };

  const handleSaveAndMountFormula = async () => {
    setError("");
    setSubmitting(true);
    try {
      const saved = await api.saveFormula({
        id: selectedFormulaId === "NEW" ? undefined : selectedFormulaId,
        name: formulaName,
        expression_text: formulaCode,
        output_format: outputFormat,
        decimals,
      });
      setSelectedFormulaId(saved.id);
      const finalTitle = displayName.trim() || saved.name;
      await api.addColumn({
        group_id: activeGroupId,
        column_type: "FORMULA",
        indicator_key: "FORMULA",
        display_name: finalTitle,
        timeframe,
        adjust_policy: adjustPolicy,
        formula_id: saved.id,
      });
      setDisplayName("");
      onCompleted();
      flashNotice(`已保存并添加公式列「${finalTitle}」`);
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "保存并挂载公式列失败");
    } finally {
      setSubmitting(false);
    }
  };

  const handleDeleteSelectedFormula = async () => {
    if (selectedFormulaId === "NEW") return;
    setError("");
    try {
      await api.deleteFormula(selectedFormulaId);
      setSelectedFormulaId("NEW");
      setFormulaName("自定义乖离率");
      setFormulaCode("BIAS20 : (C - MA(C, 20)) / MA(C, 20) * 100;");
      onCompleted();
      flashNotice("已删除自定义公式");
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "删除公式失败");
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-3 sm:p-4 backdrop-blur-sm"
      onClick={onClose}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className="flex max-h-[90vh] w-full max-w-4xl flex-col overflow-hidden rounded-xl border border-[var(--qp-border)] bg-[var(--qp-surface)] shadow-2xl"
      >
        {/* Modal Header */}
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--qp-border)] px-5 py-3.5">
          <div className="flex flex-wrap items-center gap-2.5">
            <div className="flex items-center gap-2">
              <Columns3 className="h-4 w-4 text-blue-500" />
              <h3 className="text-sm font-semibold">表格列管理</h3>
            </div>
            <span className="rounded-md bg-[var(--qp-surface-2)] px-2 py-0.5 text-[11px] text-[var(--qp-muted)]">
              {activeGroupId !== null && useCustomColumns
                ? `当前分组「${activeGroupObj?.name || ""}」独立表头`
                : "全局默认表头"}
              {" · "}
              <span className="tabular-nums font-mono">{localCols.length}/40</span> 列
            </span>
          </div>

          <div className="flex items-center gap-2">
            {activeGroupId !== null && (
              <div className="flex rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] p-0.5 text-[11px]">
                <button
                  type="button"
                  disabled={submitting}
                  onClick={() => handleToggleGroupColumnsMode(false)}
                  className={`rounded-md px-2.5 py-1 font-medium transition ${
                    !useCustomColumns
                      ? "bg-blue-600 text-white"
                      : "text-[var(--qp-muted)] hover:text-[var(--qp-text)]"
                  }`}
                >
                  继承全局列
                </button>
                <button
                  type="button"
                  disabled={submitting}
                  onClick={() => handleToggleGroupColumnsMode(true)}
                  className={`rounded-md px-2.5 py-1 font-medium transition ${
                    useCustomColumns
                      ? "bg-amber-500 text-white"
                      : "text-[var(--qp-muted)] hover:text-[var(--qp-text)]"
                  }`}
                >
                  本组独立列
                </button>
              </div>
            )}

            <button
              type="button"
              onClick={onClose}
              className="rounded p-1 text-[var(--qp-muted)] hover:bg-[var(--qp-surface-2)] hover:text-[var(--qp-text)]"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        {/* Error / Success Notice Strip */}
        {(error || notice) && (
          <div className="border-b border-[var(--qp-border)] px-5 py-2 text-xs">
            {error ? (
              <div className="rounded-lg border border-red-500/30 bg-red-500/10 px-3 py-1.5 text-red-400">
                {error}
              </div>
            ) : (
              <div className="flex items-center gap-1.5 rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-3 py-1.5 text-emerald-500 dark:text-emerald-400">
                <Check className="h-3.5 w-3.5 shrink-0" />
                <span>{notice}</span>
              </div>
            )}
          </div>
        )}

        {/* Two-Pane Body: Left = Manage Active Columns, Right = Add Builtin / Formula Column */}
        <div className="grid min-h-0 flex-1 grid-cols-1 divide-y divide-[var(--qp-border)] overflow-y-auto text-xs lg:grid-cols-12 lg:divide-x lg:divide-y-0">
          {/* Left Pane: Active Columns Reorder & Delete */}
          <div className="flex flex-col p-4 lg:col-span-5 lg:overflow-y-auto">
            <div className="mb-2.5 flex items-center justify-between">
              <span className="font-semibold text-[var(--qp-text)]">已启用列</span>
            </div>

            <div className="mb-2 space-y-1.5 rounded-lg border border-dashed border-[var(--qp-border)] bg-[var(--qp-surface-2)]/50 p-2 text-[11px] text-[var(--qp-muted)]">
              <div className="flex items-center justify-between">
                <span className="flex items-center gap-1.5 font-medium text-[var(--qp-text)]">
                  <Lock className="h-3 w-3 opacity-60" />
                  固定首列：证券标的、现价 / 涨跌幅
                </span>
                <span className="rounded bg-blue-500/15 px-1.5 py-0.5 text-[10px] font-medium text-blue-500 dark:text-blue-400">
                  支持排序
                </span>
              </div>
            </div>

            {localCols.length === 0 ? (
              <div className="flex flex-1 items-center justify-center rounded-lg border border-dashed border-[var(--qp-border)] py-10 text-center text-[var(--qp-muted)]">
                暂无动态指标列，请在右侧添加
              </div>
            ) : (
              <DndContext
                sensors={sensors}
                collisionDetection={closestCenter}
                onDragEnd={handleDragEndColumns}
              >
                <SortableContext
                  items={localCols.map((c) => `mcol_${c.id}`)}
                  strategy={verticalListSortingStrategy}
                >
                  <div className="space-y-1.5">
                    {localCols.map((col, idx) => (
                      <SortableManageColumnRow
                        key={col.id}
                        col={col}
                        index={idx}
                        total={localCols.length}
                        busy={submitting}
                        onMoveUp={() => handleMoveColumn(idx, -1)}
                        onMoveDown={() => handleMoveColumn(idx, 1)}
                        onDelete={() => handleDeleteColumn(col)}
                      />
                    ))}
                  </div>
                </SortableContext>
              </DndContext>
            )}
          </div>

          {/* Right Pane: Add Built-in Indicator or Custom Formula */}
          <div className="flex flex-col space-y-4 p-4 lg:col-span-7 lg:overflow-y-auto">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="font-semibold text-[var(--qp-text)]">新增指标 / 公式列</span>
              <div className="flex rounded-lg bg-[var(--qp-surface-2)] p-0.5 text-xs">
                <button
                  type="button"
                  onClick={() => {
                    setTab("builtin");
                    setError("");
                  }}
                  className={`rounded-md px-3 py-1 font-medium transition ${
                    tab === "builtin" ? "bg-blue-600 text-white" : "text-[var(--qp-muted)]"
                  }`}
                >
                  内置指标库
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setTab("formula");
                    setError("");
                  }}
                  className={`flex items-center gap-1 rounded-md px-3 py-1 font-medium transition ${
                    tab === "formula" ? "bg-blue-600 text-white" : "text-[var(--qp-muted)]"
                  }`}
                >
                  <Sparkles className="h-3 w-3" />
                  自定义公式
                </button>
              </div>
            </div>

            {/* Shared Timeframe, Adjust Policy & Custom Title */}
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
              <div>
                <label className="mb-1 block text-[var(--qp-muted)]">时间级别</label>
                <select
                  disabled={tab === "builtin" && indicatorKey === "TTM_YIELD"}
                  value={timeframe}
                  onChange={(e) => setTimeframe(e.target.value as Timeframe)}
                  className="h-8 w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-2.5 disabled:opacity-60"
                >
                  <option value="1d">日线</option>
                  <option value="1w">周线</option>
                  <option value="1M">月线</option>
                </select>
              </div>
              <div>
                <label className="mb-1 block text-[var(--qp-muted)]">复权策略</label>
                <select
                  disabled={tab === "builtin" && indicatorKey === "TTM_YIELD"}
                  value={tab === "builtin" && indicatorKey === "TTM_YIELD" ? "none" : adjustPolicy}
                  onChange={(e) => setAdjustPolicy(e.target.value as "INHERIT" | "qfq" | "none")}
                  className="h-8 w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-2.5 disabled:opacity-60"
                >
                  <option value="INHERIT">跟随全局</option>
                  <option value="qfq">锁定前复权</option>
                  <option value="none">锁定不复权</option>
                </select>
              </div>
              <div>
                <label className="mb-1 block text-[var(--qp-muted)]">列标题</label>
                <input
                  value={displayName}
                  onChange={(e) => setDisplayName(e.target.value)}
                  placeholder={
                    tab === "builtin"
                      ? `默认：${autoBuiltinTitle}`
                      : `默认：${formulaName || "公式名称"}`
                  }
                  className="h-8 w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-2.5 outline-none focus:border-blue-500"
                />
              </div>
            </div>

            {tab === "builtin" ? (
              <div className="space-y-3.5">
                <div>
                  <label className="mb-1.5 block text-[var(--qp-muted)]">选择内置指标</label>
                  <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
                    {BUILTIN_ITEMS.map((item) => (
                      <button
                        key={item.key}
                        type="button"
                        onClick={() => handleSelectIndicator(item.key)}
                        className={`rounded-lg border px-2.5 py-2 text-left transition ${
                          indicatorKey === item.key
                            ? "border-blue-500 bg-blue-600/15 text-blue-600 dark:text-blue-400"
                            : "border-[var(--qp-border)] bg-[var(--qp-bg)] text-[var(--qp-text)] hover:border-blue-500/40"
                        }`}
                      >
                        <div className="font-semibold">{item.label}</div>
                        <div className="mt-0.5 text-[10.5px] opacity-75">{item.desc}</div>
                      </button>
                    ))}
                  </div>
                </div>

                {["MA", "PMA", "RSI", "BOLL"].includes(indicatorKey) && (
                  <div className="rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] p-3">
                    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                      <div>
                        <label className="mb-1 block text-[var(--qp-muted)]">周期 N</label>
                        <NumberStepper
                          min={1}
                          max={1000}
                          value={period}
                          onChange={setPeriod}
                          className="w-full"
                        />
                      </div>
                      {indicatorKey === "BOLL" && (
                        <div>
                          <label className="mb-1 block text-[var(--qp-muted)]">标准差倍数</label>
                          <NumberStepper
                            min={0.1}
                            max={10}
                            step={0.1}
                            value={bollMult}
                            onChange={setBollMult}
                            className="w-full"
                          />
                        </div>
                      )}
                    </div>

                    {(indicatorKey === "MA" || indicatorKey === "PMA") && (
                      <div className="mt-2.5 flex flex-wrap items-center gap-1.5 border-t border-[var(--qp-border)] pt-2.5">
                        <span className="text-[11px] text-[var(--qp-muted)]">快捷连加：</span>
                        {PRESET_MA_PERIODS.map((p) => (
                          <button
                            key={p}
                            type="button"
                            disabled={submitting}
                            onClick={() => handleAddBuiltin(p)}
                            className="rounded-md border border-[var(--qp-border)] bg-[var(--qp-surface)] px-2 py-0.5 font-mono text-[11px] transition hover:border-blue-500 hover:text-blue-500 dark:hover:text-blue-400"
                          >
                            + {indicatorKey}
                            {p}
                          </button>
                        ))}
                      </div>
                    )}
                  </div>
                )}

                {indicatorKey === "MACD" && (
                  <div className="grid grid-cols-3 gap-3 rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] p-3">
                    <div>
                      <label className="mb-1 block text-[var(--qp-muted)]">快线 SHORT</label>
                      <NumberStepper
                        min={1}
                        max={500}
                        value={macdFast}
                        onChange={setMacdFast}
                        className="w-full"
                      />
                    </div>
                    <div>
                      <label className="mb-1 block text-[var(--qp-muted)]">慢线 LONG</label>
                      <NumberStepper
                        min={2}
                        max={1000}
                        value={macdSlow}
                        onChange={setMacdSlow}
                        className="w-full"
                      />
                    </div>
                    <div>
                      <label className="mb-1 block text-[var(--qp-muted)]">平滑 MID</label>
                      <NumberStepper
                        min={1}
                        max={500}
                        value={macdSignal}
                        onChange={setMacdSignal}
                        className="w-full"
                      />
                    </div>
                  </div>
                )}

                {indicatorKey === "KDJ" && (
                  <div className="grid grid-cols-3 gap-3 rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] p-3">
                    <div>
                      <label className="mb-1 block text-[var(--qp-muted)]">统计周期 N</label>
                      <NumberStepper
                        min={2}
                        max={500}
                        value={kdjN}
                        onChange={setKdjN}
                        className="w-full"
                      />
                    </div>
                    <div>
                      <label className="mb-1 block text-[var(--qp-muted)]">K 平滑 M1</label>
                      <NumberStepper
                        min={1}
                        max={200}
                        value={kdjM1}
                        onChange={setKdjM1}
                        className="w-full"
                      />
                    </div>
                    <div>
                      <label className="mb-1 block text-[var(--qp-muted)]">D 平滑 M2</label>
                      <NumberStepper
                        min={1}
                        max={200}
                        value={kdjM2}
                        onChange={setKdjM2}
                        className="w-full"
                      />
                    </div>
                  </div>
                )}

                <div className="flex items-center justify-between gap-2 pt-1">
                  <span className="text-[11px] text-[var(--qp-muted)]">
                    将生成列名：
                    <span className="ml-1 font-semibold text-[var(--qp-text)]">
                      {displayName.trim() || autoBuiltinTitle}
                    </span>
                  </span>
                  <button
                    type="button"
                    disabled={submitting}
                    onClick={() => handleAddBuiltin()}
                    className="flex items-center gap-1.5 rounded-lg bg-blue-600 px-4 py-2 font-medium text-white hover:bg-blue-500 disabled:opacity-50"
                  >
                    <Plus className="h-3.5 w-3.5" />
                    <span>添加指标列</span>
                  </button>
                </div>
              </div>
            ) : (
              <div className="space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5">
                    <select
                      value={selectedFormulaId}
                      onChange={(e) => {
                        const v = e.target.value;
                        if (v === "NEW") {
                          setSelectedFormulaId("NEW");
                        } else {
                          const idNum = Number(v);
                          setSelectedFormulaId(idNum);
                          const found = formulas.find((f) => f.id === idNum);
                          if (found) {
                            setFormulaName(found.name);
                            setFormulaCode(found.expression_text);
                            setOutputFormat(found.output_format);
                            setDecimals(found.decimals ?? 2);
                          }
                        }
                      }}
                      className="h-8 rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-2.5"
                    >
                      <option value="NEW">+ 新建公式</option>
                      {formulas.map((f) => (
                        <option key={f.id} value={f.id}>
                          {f.name}
                        </option>
                      ))}
                    </select>
                    {selectedFormulaId !== "NEW" && (
                      <button
                        type="button"
                        title="删除该已保存公式"
                        onClick={handleDeleteSelectedFormula}
                        className="rounded-lg border border-red-500/30 bg-red-500/10 p-1.5 text-red-400 hover:bg-red-500/20"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    )}
                  </div>

                  <div className="flex flex-wrap gap-1.5">
                    {FORMULA_EXAMPLES.map((ex) => (
                      <button
                        key={ex.label}
                        type="button"
                        onClick={() => {
                          setSelectedFormulaId("NEW");
                          setFormulaName(ex.name);
                          setFormulaCode(ex.code);
                          setOutputFormat(ex.format);
                        }}
                        className="rounded border border-[var(--qp-border)] bg-[var(--qp-surface-2)] px-2 py-1 text-[11px] hover:border-blue-500"
                      >
                        示例：{ex.label}
                      </button>
                    ))}
                  </div>
                </div>

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                  <div>
                    <label className="mb-1 block text-[var(--qp-muted)]">公式名称</label>
                    <input
                      value={formulaName}
                      onChange={(e) => setFormulaName(e.target.value)}
                      className="h-8 w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-2.5 outline-none focus:border-blue-500"
                    />
                  </div>
                  <div>
                    <label className="mb-1 block text-[var(--qp-muted)]">展示格式</label>
                    <select
                      value={outputFormat}
                      onChange={(e) =>
                        setOutputFormat(e.target.value as "number" | "percent" | "boolean")
                      }
                      className="h-8 w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-2.5"
                    >
                      <option value="number">数值</option>
                      <option value="percent">百分比 (%)</option>
                      <option value="boolean">布尔信号</option>
                    </select>
                  </div>
                  <div>
                    <label className="mb-1 block text-[var(--qp-muted)]">小数位数</label>
                    <NumberStepper
                      min={0}
                      max={6}
                      disabled={outputFormat === "boolean"}
                      value={decimals}
                      onChange={setDecimals}
                      className="w-full"
                    />
                  </div>
                </div>

                <div>
                  <label className="mb-1 block text-[var(--qp-muted)]">公式表达式</label>
                  <textarea
                    rows={3}
                    value={formulaCode}
                    onChange={(e) => setFormulaCode(e.target.value)}
                    className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] p-2.5 font-mono text-xs outline-none focus:border-blue-500"
                  />
                </div>

                {/* Sandbox Single-Stock 5-Bar Preview */}
                <div className="rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] p-3">
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <span className="text-[var(--qp-muted)]">试算标的：</span>
                      <input
                        value={previewUid}
                        onChange={(e) => setPreviewUid(e.target.value)}
                        className="h-7 w-28 rounded border border-[var(--qp-border)] bg-[var(--qp-surface)] px-2 font-mono"
                      />
                    </div>
                    <button
                      type="button"
                      onClick={handlePreviewFormula}
                      className="flex items-center gap-1 rounded-md border border-blue-500/40 bg-blue-500/10 px-3 py-1 font-medium text-blue-500 hover:bg-blue-500/20 dark:text-blue-400"
                    >
                      <Play className="h-3 w-3" />
                      <span>试算最近 5 期</span>
                    </button>
                  </div>

                  {previewData && (
                    <div className="mt-2.5 overflow-x-auto">
                      <div className="mb-1 text-[11px] text-emerald-500 dark:text-emerald-400">
                        语法校验通过 · 最小预热窗口：{previewData.required_lookback} 根 K 线
                      </div>
                      {previewData.preview.length > 0 ? (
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
                            {previewData.preview.map((r) => (
                              <tr key={r.bar_date} className="border-b border-[var(--qp-border)]">
                                <td className="py-1 pr-3 text-[var(--qp-muted)]">{r.bar_date}</td>
                                {previewData.output_names.map((n) => (
                                  <td key={n} className="tabular-nums py-1 pr-3 text-right">
                                    {r.values[n] ?? "--"}
                                  </td>
                                ))}
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      ) : (
                        <p className="text-[11px] text-[var(--qp-muted)]">
                          当前标的暂无足够本地 K 线数据，保存后同步行情即可计算出数。
                        </p>
                      )}
                    </div>
                  )}
                </div>

                <div className="flex justify-end pt-1">
                  <button
                    type="button"
                    disabled={submitting}
                    onClick={handleSaveAndMountFormula}
                    className="flex items-center gap-1.5 rounded-lg bg-blue-600 px-4 py-2 font-medium text-white hover:bg-blue-500 disabled:opacity-50"
                  >
                    <Plus className="h-3.5 w-3.5" />
                    <span>
                      {selectedFormulaId === "NEW"
                        ? "保存公式并添加列"
                        : "更新公式并添加列"}
                    </span>
                  </button>
                </div>
              </div>
            )}
          </div>
        </div>

        {/* Footer */}
        <div className="flex items-center justify-between border-t border-[var(--qp-border)] bg-[var(--qp-surface-2)]/40 px-5 py-2.5 text-xs">
          <span className="text-[11px] text-[var(--qp-muted)]">
            列的增删与顺序调整实时保存生效
          </span>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg border border-[var(--qp-border)] bg-[var(--qp-surface)] px-4 py-1.5 font-medium text-[var(--qp-text)] hover:bg-[var(--qp-surface-2)]"
          >
            完成
          </button>
        </div>
      </div>
    </div>
  );
}
