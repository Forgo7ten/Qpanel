import { useEffect, useMemo, useRef, useState } from "react";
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
  horizontalListSortingStrategy,
  useSortable,
  verticalListSortingStrategy,
} from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import {
  createColumnHelper,
  flexRender,
  getCoreRowModel,
  getSortedRowModel,
  useReactTable,
  type Row,
  type SortingState,
} from "@tanstack/react-table";
import {
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  BellPlus,
  Columns3,
  Eye,
  FolderPlus,
  GripVertical,
  Pencil,
  Plus,
  RotateCcw,
  Trash2,
} from "lucide-react";
import { api, ApiClientError } from "../../api/client";
import type { TableColumnSpec, WatchGroup, WatchTableData, WatchTableRow } from "../../api/types";

const columnHelper = createColumnHelper<WatchTableRow>();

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

function formatCellNumber(
  val: number,
  spec: TableColumnSpec,
  assetType?: string,
  refPrice?: number | null,
  inferredDecimals?: number
): string {
  if (spec.column_type === "FORMULA") {
    return val.toFixed(spec.decimals ?? 2);
  }
  if (spec.indicator_key === "MACD") {
    return val.toFixed(3);
  }
  if (spec.indicator_key === "MA" || spec.indicator_key === "PMA") {
    return val.toFixed(getPriceDecimals(assetType, refPrice, inferredDecimals));
  }
  return val.toFixed(2);
}

function SortableGroupTab({
  group,
  active,
  onSelect,
  onStartRename,
  onDelete,
}: {
  group: WatchGroup & { id: number };
  active: boolean;
  onSelect: () => void;
  onStartRename: () => void;
  onDelete: () => void;
}) {
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({
    id: `grp_${group.id}`,
  });

  const style = {
    transform: CSS.Translate.toString(transform),
    transition,
    opacity: isDragging ? 0.6 : 1,
    zIndex: isDragging ? 30 : undefined,
  };

  return (
    <div ref={setNodeRef} style={style} className="group flex items-center">
      <div
        className={`flex h-7 items-center rounded-md text-xs font-medium transition ${
          active
            ? "bg-blue-600 text-white shadow-sm"
            : "bg-[var(--qp-surface-2)] text-[var(--qp-muted)] hover:text-[var(--qp-text)]"
        }`}
      >
        <button
          type="button"
          {...attributes}
          {...listeners}
          title="按住左右拖拽调整分组顺序"
          className="cursor-grab pl-1.5 pr-0.5 opacity-45 hover:opacity-100 active:cursor-grabbing"
        >
          <GripVertical className="h-3 w-3" />
        </button>
        <button
          type="button"
          onClick={onSelect}
          onDoubleClick={onStartRename}
          className="flex h-full items-center gap-1.5 pr-2.5 pl-1"
        >
          <span>{group.name}</span>
          <span className="tabular-nums opacity-75">({group.item_count})</span>
        </button>
      </div>
      {active && (
        <div className="ml-1 flex items-center gap-0.5">
          <button
            type="button"
            title="重命名分组"
            onClick={onStartRename}
            className="rounded p-1 text-[var(--qp-muted)] hover:bg-[var(--qp-surface-2)] hover:text-[var(--qp-text)]"
          >
            <Pencil className="h-3 w-3" />
          </button>
          <button
            type="button"
            title="删除该分组（组内证券仍保留在「全部」列表中）"
            onClick={onDelete}
            className="rounded p-1 text-[var(--qp-muted)] hover:bg-red-500/15 hover:text-red-400"
          >
            <Trash2 className="h-3 w-3" />
          </button>
        </div>
      )}
    </div>
  );
}

function SortableStockTableRow({
  row,
  dragDisabled,
  onSelectStockRow,
}: {
  row: Row<WatchTableRow>;
  dragDisabled: boolean;
  onSelectStockRow: (row: WatchTableRow) => void;
}) {
  const uid = row.original.security_uid;
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({
    id: `row_${uid}`,
    disabled: dragDisabled,
  });

  const style: React.CSSProperties = {
    transform: CSS.Translate.toString(transform),
    transition,
    opacity: isDragging ? 0.75 : 1,
    position: isDragging ? "relative" : undefined,
    zIndex: isDragging ? 25 : undefined,
  };

  return (
    <tr
      ref={setNodeRef}
      style={style}
      onClick={() => onSelectStockRow(row.original)}
      className="qp-tr-row cursor-pointer transition"
    >
      {row.getVisibleCells().map((cell) => {
        const isSticky = cell.column.id === "security";
        return (
          <td
            key={cell.id}
            className={`whitespace-nowrap px-3 py-2.5 ${isSticky ? "qp-sticky-col" : ""}`}
          >
            {isSticky ? (
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  {...attributes}
                  {...listeners}
                  disabled={dragDisabled}
                  onClick={(e) => e.stopPropagation()}
                  title={
                    dragDisabled
                      ? "当前处于列排序查看态，点击上方「恢复自定义顺序」后可自由拖拽行序"
                      : "按住上下拖拽调整本组证券顺序"
                  }
                  className={`rounded p-0.5 ${
                    dragDisabled
                      ? "cursor-not-allowed opacity-20"
                      : "cursor-grab text-[var(--qp-muted)] opacity-40 hover:bg-[var(--qp-surface-2)] hover:opacity-100 active:cursor-grabbing"
                  }`}
                >
                  <GripVertical className="h-3.5 w-3.5" />
                </button>
                <div className="min-w-0 flex-1">
                  {flexRender(cell.column.columnDef.cell, cell.getContext())}
                </div>
              </div>
            ) : (
              flexRender(cell.column.columnDef.cell, cell.getContext())
            )}
          </td>
        );
      })}
    </tr>
  );
}

export function WatchWorkspace({
  groups,
  activeGroupId,
  onSelectGroup,
  tableData,
  onReload,
  onOpenSearch,
  onOpenAddColumn,
  onSelectStockRow,
  onBatchAlertGroup,
  onSortedRowsChange,
  onNotify,
}: {
  groups: WatchGroup[];
  activeGroupId: number | null;
  onSelectGroup: (gid: number | null) => void;
  tableData: WatchTableData;
  onReload: () => void | Promise<void>;
  onOpenSearch: () => void;
  onOpenAddColumn: () => void;
  onSelectStockRow: (row: WatchTableRow) => void;
  onBatchAlertGroup: (groupId: number | null) => void;
  onSortedRowsChange?: (rows: WatchTableRow[]) => void;
  onNotify?: (msg: string, isError?: boolean) => void;
}) {
  const [sorting, setSorting] = useState<SortingState>([]);
  const [showSubDetails, setShowSubDetails] = useState(false);
  const [creatingGroup, setCreatingGroup] = useState(false);
  const [newGroupName, setNewGroupName] = useState("");
  const [renamingGroupId, setRenamingGroupId] = useState<number | null>(null);
  const [renameText, setRenameText] = useState("");
  const [draggingGroup, setDraggingGroup] = useState(false);
  const [draggingRow, setDraggingRow] = useState(false);
  const renameSubmittingRef = useRef(false);
  const frozenGroupsRef = useRef<WatchGroup[]>(groups);
  const frozenTableDataRef = useRef<WatchTableData>(tableData);

  const isDraggingAny = draggingGroup || draggingRow;
  if (!isDraggingAny) {
    frozenGroupsRef.current = groups;
    frozenTableDataRef.current = tableData;
  }
  const effectiveGroups = isDraggingAny ? frozenGroupsRef.current : groups;
  const effectiveTableData = isDraggingAny ? frozenTableDataRef.current : tableData;

  const sensors = useSensors(useSensor(PointerSensor, { activationConstraint: { distance: 5 } }));
  const activeGroupObj =
    effectiveGroups.find((g) => g.id === activeGroupId) || effectiveGroups[0];
  const customGroups = useMemo(
    () => effectiveGroups.filter((g): g is WatchGroup & { id: number } => g.id !== null),
    [effectiveGroups]
  );

  const handleDragEndGroups = async (ev: DragEndEvent) => {
    const { active, over } = ev;
    if (!over || active.id === over.id) {
      setDraggingGroup(false);
      return;
    }
    const oldIds = customGroups.map((g) => `grp_${g.id}`);
    const oldIdx = oldIds.indexOf(String(active.id));
    const newIdx = oldIds.indexOf(String(over.id));
    if (oldIdx === -1 || newIdx === -1) {
      setDraggingGroup(false);
      return;
    }
    const reorderedCustom = arrayMove(customGroups, oldIdx, newIdx);
    const allTab = effectiveGroups.find((g) => g.id === null);
    frozenGroupsRef.current = allTab ? [allTab, ...reorderedCustom] : reorderedCustom;
    const nextGroupIds = reorderedCustom.map((g) => g.id);
    try {
      await api.reorderGroups(nextGroupIds);
      await Promise.resolve(onReload());
    } catch (err) {
      onNotify?.(err instanceof ApiClientError ? err.message : "分组排序保存失败", true);
    } finally {
      setDraggingGroup(false);
    }
  };

  const handleDragEndTable = async (ev: DragEndEvent) => {
    const { active, over } = ev;
    if (!over || active.id === over.id) {
      setDraggingRow(false);
      return;
    }
    const aStr = String(active.id);
    const oStr = String(over.id);

    if (aStr.startsWith("row_") && oStr.startsWith("row_")) {
      const oldUids = effectiveTableData.rows.map((r) => r.security_uid);
      const oldIdx = oldUids.indexOf(aStr.slice(4));
      const newIdx = oldUids.indexOf(oStr.slice(4));
      if (oldIdx === -1 || newIdx === -1) {
        setDraggingRow(false);
        return;
      }
      const nextRows = arrayMove(effectiveTableData.rows, oldIdx, newIdx);
      frozenTableDataRef.current = { ...effectiveTableData, rows: nextRows };
      const nextUids = nextRows.map((r) => r.security_uid);
      try {
        await api.reorderWatchItems(nextUids, activeGroupId);
        await Promise.resolve(onReload());
      } catch (err) {
        onNotify?.(err instanceof ApiClientError ? err.message : "股票行顺序保存失败", true);
      } finally {
        setDraggingRow(false);
      }
      return;
    }
    setDraggingRow(false);
  };

  const handleCreateGroup = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newGroupName.trim()) return;
    try {
      const created = await api.createGroup(newGroupName.trim());
      setNewGroupName("");
      setCreatingGroup(false);
      if (created.id !== null) {
        onSelectGroup(created.id);
      } else {
        onReload();
      }
    } catch (err) {
      onNotify?.(err instanceof ApiClientError ? err.message : "新建分组失败", true);
    }
  };

  const handleRenameSubmit = async (gid: number) => {
    if (renameSubmittingRef.current) return;
    renameSubmittingRef.current = true;
    try {
      const trimmed = renameText.trim();
      const orig = groups.find((g) => g.id === gid)?.name;
      if (trimmed && trimmed !== orig) {
        await api.updateGroup(gid, { name: trimmed });
        onReload();
      }
      setRenamingGroupId(null);
    } catch (err) {
      onNotify?.(err instanceof ApiClientError ? err.message : "分组重命名失败", true);
    } finally {
      renameSubmittingRef.current = false;
    }
  };

  const handleToggleCustomColumns = async () => {
    if (activeGroupId === null || !activeGroupObj) return;
    try {
      await api.updateGroup(activeGroupId, {
        use_custom_columns: !activeGroupObj.use_custom_columns,
      });
      onReload();
    } catch (err) {
      onNotify?.(err instanceof ApiClientError ? err.message : "切换列视图失败", true);
    }
  };

  const columns = useMemo(() => {
    const baseCols = [
      columnHelper.accessor("security_uid", {
        id: "security",
        sortDescFirst: false,
        header: () => <span>证券标的</span>,
        cell: (info) => {
          const r = info.row.original;
          return (
            <div className="flex items-center justify-between gap-2">
              <div>
                <div className="flex items-center gap-1.5 font-semibold text-[var(--qp-text)]">
                  <span>{r.name}</span>
                  {r.asset_type !== "STOCK" && (
                    <span className="rounded bg-blue-500/15 px-1 py-0.5 text-[10px] font-medium text-blue-500 dark:text-blue-400">
                      {r.asset_type}
                    </span>
                  )}
                  {r.is_suspended && (
                    <span className="rounded bg-amber-500/20 px-1 py-0.5 text-[10px] font-medium text-amber-500">
                      停牌
                    </span>
                  )}
                </div>
                <div className="font-mono text-[11px] text-[var(--qp-muted)]">{r.security_uid}</div>
              </div>
            </div>
          );
        },
      }),
      columnHelper.accessor((r) => (r.is_suspended ? undefined : (r.change_pct ?? undefined)), {
        id: "quote_price",
        sortDescFirst: true,
        sortUndefined: "last",
        header: () => <span>现价 / 涨跌幅</span>,
        cell: (info) => {
          const r = info.row.original;
          const pct = r.change_pct;
          const cls =
            r.is_suspended || pct === null
              ? "text-[var(--qp-muted)]"
              : pct > 0
                ? "qp-up-text"
                : pct < 0
                  ? "qp-down-text"
                  : "text-[var(--qp-text)]";
          return (
            <div className="tabular-nums text-right">
              <div className={`font-mono text-sm font-semibold ${cls}`}>
                {r.price !== null
                  ? r.price.toFixed(getPriceDecimals(r.asset_type, r.price, r.price_decimals))
                  : "--"}
              </div>
              <div className={`font-mono text-[11px] ${cls}`}>
                {r.is_suspended
                  ? "停牌"
                  : pct !== null
                    ? `${pct > 0 ? "+" : ""}${pct.toFixed(2)}%`
                    : "--"}
              </div>
            </div>
          );
        },
      }),
    ];

    const dynCols = effectiveTableData.columns.map((spec) => {
      const isDividendCol = spec.indicator_key.toUpperCase() === "TTM_YIELD";
      return columnHelper.accessor(
        (r) => {
          const cell = r.cells[String(spec.id)];
          if (!cell || cell.primary === null) return undefined;
          return cell.primary;
        },
        {
          id: `col_${spec.id}`,
          enableSorting: isDividendCol,
          sortDescFirst: true,
          sortUndefined: "last",
          meta: { spec },
          header: () => spec.display_name,
          cell: (info) => {
            const cell = info.row.original.cells[String(spec.id)];
            if (!cell || (cell.primary === null && cell.badge === "--")) {
              return <div className="text-right font-mono text-xs text-[var(--qp-muted)]">--</div>;
            }
            const pillToneClass = {
              positive: "qp-badge-positive",
              negative: "qp-badge-negative",
              warning: "qp-badge-warning",
              neutral: "qp-badge-neutral",
            }[cell.tone];
            const routineToneClass = {
              positive: "qp-routine-positive",
              negative: "qp-routine-negative",
              warning: "qp-routine-warning",
              neutral: "qp-routine-neutral",
            }[cell.tone];

            const isEvent = cell.emphasis === "event";
            const eventTag = cell.event_tag ?? (isEvent ? cell.badge : null);
            const secondaryText =
              cell.secondary_text !== undefined ? cell.secondary_text : isEvent ? "" : cell.badge;

            const isBooleanFormula =
              spec.column_type === "FORMULA" && spec.output_format === "boolean";

            if (cell.primary === null || isBooleanFormula) {
              return (
                <div className="flex h-10 flex-col items-end justify-center text-right">
                  {isEvent && eventTag ? (
                    <span className={`rounded px-1.5 py-0.5 text-[11px] font-medium ${pillToneClass}`}>
                      {eventTag}
                    </span>
                  ) : (
                    <span className={`text-xs ${routineToneClass}`}>{secondaryText || cell.badge}</span>
                  )}
                </div>
              );
            }

            return (
              <div className="group/cell tabular-nums relative flex flex-col items-end gap-0.5 text-right">
                <div className="font-mono text-sm font-medium leading-5 text-[var(--qp-text)]">
                  {formatCellNumber(
                    cell.primary,
                    spec,
                    info.row.original.asset_type,
                    info.row.original.price,
                    info.row.original.price_decimals
                  )}
                  {cell.unit || ""}
                </div>
                <div className="flex min-h-[18px] items-center justify-end gap-1.5">
                  {secondaryText && (
                    <span className={`font-mono text-[11px] leading-4 ${routineToneClass}`}>
                      {secondaryText}
                    </span>
                  )}
                  {isEvent && eventTag && (
                    <span
                      className={`rounded px-1.5 py-[1px] text-[10.5px] font-medium leading-4 ${pillToneClass}`}
                    >
                      {eventTag}
                    </span>
                  )}
                </div>
                {showSubDetails && cell.sub_text && (
                  <div className="font-mono text-[10px] leading-tight text-[var(--qp-muted)]">
                    {cell.sub_text}
                  </div>
                )}
                {!showSubDetails && cell.sub_text && (
                  <div
                    className={`pointer-events-none invisible absolute right-0 z-30 whitespace-nowrap rounded-md border border-[var(--qp-border)] bg-[var(--qp-surface)] px-2 py-1 font-mono text-[11px] text-[var(--qp-text)] opacity-0 shadow-lg transition-opacity duration-100 group-hover/cell:visible group-hover/cell:opacity-100 ${
                      info.row.index === 0 ? "top-full mt-1" : "bottom-full mb-1"
                    }`}
                  >
                    {cell.sub_text}
                  </div>
                )}
              </div>
            );
          },
        }
      );
    });

    const actionCol = columnHelper.display({
      id: "row_actions",
      enableSorting: false,
      header: () => <span>操作</span>,
      cell: (info) => {
        const r = info.row.original;
        return (
          <div className="flex items-center justify-end gap-1" onClick={(e) => e.stopPropagation()}>
            <button
              type="button"
              title={activeGroupId !== null ? "移出当前分组" : "从全部关注列表中移除"}
              onClick={async () => {
                try {
                  await api.removeWatchItem(r.security_uid, activeGroupId);
                  onReload();
                } catch (err) {
                  onNotify?.(err instanceof ApiClientError ? err.message : "移除失败", true);
                }
              }}
              className="rounded p-1 text-[var(--qp-muted)] hover:bg-red-500/15 hover:text-red-400"
            >
              <Trash2 className="h-3.5 w-3.5" />
            </button>
          </div>
        );
      },
    });

    return [...baseCols, ...dynCols, actionCol];
  }, [effectiveTableData.columns, activeGroupId, showSubDetails, onReload, onNotify]);

  const table = useReactTable({
    data: effectiveTableData.rows,
    columns,
    state: { sorting },
    onSortingChange: setSorting,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
  });

  const sortedTableRows = table.getRowModel().rows;
  useEffect(() => {
    onSortedRowsChange?.(sortedTableRows.map((r) => r.original));
  }, [sortedTableRows, onSortedRowsChange]);

  useEffect(() => {
    if (sorting.length === 0) return;
    const activeCol = table.getColumn(sorting[0].id);
    if (!activeCol || !activeCol.getCanSort()) {
      setSorting([]);
    }
  }, [sorting, table, effectiveTableData.columns]);

  const stats = useMemo(() => {
    let up = 0;
    let down = 0;
    let flat = 0;
    for (const r of effectiveTableData.rows) {
      if (r.is_suspended || r.change_pct === null) {
        flat += 1;
      } else if (r.change_pct > 0) {
        up += 1;
      } else if (r.change_pct < 0) {
        down += 1;
      } else {
        flat += 1;
      }
    }
    return { up, down, flat };
  }, [effectiveTableData.rows]);

  const rowDragIds = sortedTableRows.map((r) => `row_${r.original.security_uid}`);
  const isSortedView = sorting.length > 0;
  const allGroup = effectiveGroups.find((g) => g.id === null);

  return (
    <div className="flex w-full flex-col">
      {/* Group Tabs + Breadth Stats + Table Controls Bar (100% Full Width) */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--qp-border)] bg-[var(--qp-surface)] px-3 py-2 md:px-4">
        <div className="flex flex-wrap items-center gap-1.5">
          {allGroup && (
            <button
              type="button"
              onClick={() => onSelectGroup(null)}
              className={`flex h-7 items-center gap-1.5 rounded-md px-2.5 text-xs font-medium transition ${
                activeGroupId === null
                  ? "bg-blue-600 text-white shadow-sm"
                  : "bg-[var(--qp-surface-2)] text-[var(--qp-muted)] hover:text-[var(--qp-text)]"
              }`}
            >
              <span>{allGroup.name}</span>
              <span className="tabular-nums opacity-75">({allGroup.item_count})</span>
            </button>
          )}

          <DndContext
            sensors={sensors}
            collisionDetection={closestCenter}
            onDragStart={() => setDraggingGroup(true)}
            onDragCancel={() => setDraggingGroup(false)}
            onDragEnd={handleDragEndGroups}
          >
            <SortableContext
              items={customGroups.map((g) => `grp_${g.id}`)}
              strategy={horizontalListSortingStrategy}
            >
              {customGroups.map((g) => {
                if (renamingGroupId === g.id) {
                  return (
                    <form
                      key={g.id}
                      onSubmit={(e) => {
                        e.preventDefault();
                        handleRenameSubmit(g.id);
                      }}
                      className="flex items-center gap-1"
                    >
                      <input
                        autoFocus
                        value={renameText}
                        onChange={(e) => setRenameText(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === "Escape") {
                            e.stopPropagation();
                            setRenamingGroupId(null);
                          }
                        }}
                        onBlur={() => handleRenameSubmit(g.id)}
                        className="h-7 w-28 rounded border border-blue-500 bg-[var(--qp-bg)] px-2 text-xs outline-none"
                      />
                    </form>
                  );
                }
                return (
                  <SortableGroupTab
                    key={g.id}
                    group={g}
                    active={g.id === activeGroupId}
                    onSelect={() => onSelectGroup(g.id)}
                    onStartRename={() => {
                      setRenamingGroupId(g.id);
                      setRenameText(g.name);
                    }}
                    onDelete={async () => {
                      try {
                        await api.deleteGroup(g.id);
                        onSelectGroup(null);
                      } catch (err) {
                        onNotify?.(
                          err instanceof ApiClientError ? err.message : "删除分组失败",
                          true
                        );
                      }
                    }}
                  />
                );
              })}
            </SortableContext>
          </DndContext>

          {creatingGroup ? (
            <form onSubmit={handleCreateGroup} className="flex items-center gap-1">
              <input
                autoFocus
                value={newGroupName}
                onChange={(e) => setNewGroupName(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Escape") setCreatingGroup(false);
                }}
                placeholder="新分组名称..."
                className="h-7 w-28 rounded border border-blue-500 bg-[var(--qp-bg)] px-2 text-xs outline-none"
              />
              <button
                type="submit"
                className="h-7 rounded bg-blue-600 px-2 text-xs font-medium text-white"
              >
                确定
              </button>
              <button
                type="button"
                onClick={() => setCreatingGroup(false)}
                className="h-7 rounded px-1.5 text-xs text-[var(--qp-muted)]"
              >
                取消
              </button>
            </form>
          ) : (
            <button
              type="button"
              onClick={() => setCreatingGroup(true)}
              className="flex h-7 items-center gap-1 rounded-md border border-dashed border-[var(--qp-border)] px-2 text-xs text-[var(--qp-muted)] hover:border-blue-500 hover:text-blue-400"
            >
              <FolderPlus className="h-3.5 w-3.5" />
              <span>新建分组</span>
            </button>
          )}

          {effectiveTableData.rows.length > 0 && (
            <div className="ml-2 hidden items-center gap-2 rounded-md border border-[var(--qp-border)] bg-[var(--qp-bg)] px-2.5 py-1 font-mono text-[11px] lg:flex">
              <span className="qp-up-text">涨 {stats.up}</span>
              <span className="text-[var(--qp-muted)]">平 {stats.flat}</span>
              <span className="qp-down-text">跌 {stats.down}</span>
            </div>
          )}
        </div>

        {/* Right Table Action Controls */}
        <div className="flex flex-wrap items-center gap-2 text-xs">
          {isSortedView && (
            <button
              type="button"
              onClick={() => setSorting([])}
              className="flex h-7 items-center gap-1 rounded-md border border-blue-500/40 bg-blue-500/10 px-2.5 text-blue-500 hover:bg-blue-500/20 dark:text-blue-400"
            >
              <RotateCcw className="h-3 w-3" />
              <span>恢复自定义行序</span>
            </button>
          )}

          <button
            type="button"
            onClick={() => setShowSubDetails((v) => !v)}
            title="默认固定双行紧凑视图（鼠标悬停单元格查看临界/预测等参考），点击可全表统一展开参考行"
            className={`flex h-7 items-center gap-1 rounded-md border px-2.5 transition ${
              showSubDetails
                ? "border-blue-500/40 bg-blue-500/10 text-blue-500 dark:text-blue-400"
                : "border-[var(--qp-border)] text-[var(--qp-muted)] hover:text-[var(--qp-text)]"
            }`}
          >
            <Eye className="h-3.5 w-3.5" />
            <span>{showSubDetails ? "收起参考" : "展开参考"}</span>
          </button>

          {activeGroupId !== null && (
            <button
              type="button"
              onClick={handleToggleCustomColumns}
              className={`flex h-7 items-center gap-1 rounded-md border px-2.5 transition ${
                effectiveTableData.use_custom_columns
                  ? "border-amber-500/40 bg-amber-500/10 text-amber-500 dark:text-amber-400"
                  : "border-[var(--qp-border)] text-[var(--qp-muted)] hover:text-[var(--qp-text)]"
              }`}
            >
              <Columns3 className="h-3.5 w-3.5" />
              <span>{effectiveTableData.use_custom_columns ? "本组独立列" : "继承全局列"}</span>
            </button>
          )}

          <button
            type="button"
            onClick={() => onBatchAlertGroup(activeGroupId)}
            className="flex h-7 items-center gap-1 rounded-md border border-[var(--qp-border)] bg-[var(--qp-surface-2)] px-2.5 font-medium text-[var(--qp-text)] hover:border-blue-500/50"
          >
            <BellPlus className="h-3.5 w-3.5 text-blue-500 dark:text-blue-400" />
            <span>{activeGroupId !== null ? "本组批量预警" : "全部证券批量预警"}</span>
          </button>

          <button
            type="button"
            onClick={onOpenAddColumn}
            className="flex h-7 items-center gap-1 rounded-md border border-blue-500/40 bg-blue-600/15 px-2.5 font-medium text-blue-600 hover:bg-blue-600/25 dark:text-blue-400"
          >
            <Columns3 className="h-3.5 w-3.5" />
            <span>列管理 ({effectiveTableData.columns.length})</span>
          </button>

          <button
            type="button"
            onClick={onOpenSearch}
            className="flex h-7 items-center gap-1 rounded-md bg-blue-600 px-2.5 font-medium text-white hover:bg-blue-500"
          >
            <Plus className="h-3.5 w-3.5" />
            <span>添加证券</span>
          </button>
        </div>
      </div>

      {/* Full-Width Horizontal Scrollable Data Table with Sticky First Column, Drag Columns & Drag Rows */}
      <div className="w-full overflow-x-auto">
        <DndContext
          sensors={sensors}
          collisionDetection={closestCenter}
          onDragStart={() => setDraggingRow(true)}
          onDragCancel={() => setDraggingRow(false)}
          onDragEnd={handleDragEndTable}
        >
          <table className="w-full border-collapse text-sm">
            <thead>
              {table.getHeaderGroups().map((hg) => (
                <tr key={hg.id}>
                  {hg.headers.map((header) => {
                    const colId = header.column.id;
                    const metaSpec = (
                      header.column.columnDef.meta as { spec?: TableColumnSpec } | undefined
                    )?.spec;
                    const isSticky = colId === "security";
                    const isSortable = header.column.getCanSort();
                    const sortDir = header.column.getIsSorted();

                    const isDividendCol = Boolean(
                      metaSpec && metaSpec.indicator_key.toUpperCase() === "TTM_YIELD"
                    );
                    const tfLabel = metaSpec
                      ? { "1d": "日", "1w": "周", "1M": "月" }[metaSpec.timeframe] ||
                        metaSpec.timeframe
                      : "";
                    const showTfTag =
                      Boolean(metaSpec) &&
                      !isDividendCol &&
                      !/^(日线|周线|月线)/.test(metaSpec!.display_name);
                    const showAdjTag =
                      Boolean(metaSpec) &&
                      !isDividendCol &&
                      metaSpec!.adjust_policy !== "INHERIT";

                    return (
                      <th
                        key={header.id}
                        onClick={isSortable ? () => header.column.toggleSorting() : undefined}
                        className={`qp-th whitespace-nowrap border-b border-[var(--qp-border)] px-3 py-2.5 text-xs font-semibold text-[var(--qp-muted)] select-none ${
                          isSticky ? "qp-sticky-col text-left" : "text-right"
                        } ${isSortable ? "cursor-pointer hover:text-[var(--qp-text)]" : ""}`}
                      >
                        <div
                          className={`flex items-center gap-1 ${
                            isSticky ? "justify-start pl-5" : "justify-end"
                          }`}
                        >
                          {showTfTag && (
                            <span className="rounded bg-blue-500/15 px-1 py-0.5 text-[10px] font-medium text-blue-500 dark:text-blue-400">
                              {tfLabel}
                            </span>
                          )}
                          {showAdjTag && (
                            <span className="rounded bg-amber-500/15 px-1 py-0.5 text-[10px] font-medium text-amber-600 dark:text-amber-400">
                              {metaSpec!.adjust_policy === "qfq" ? "前复" : "不复"}
                            </span>
                          )}
                          <span className={metaSpec ? "font-semibold text-[var(--qp-text)]" : ""}>
                            {flexRender(header.column.columnDef.header, header.getContext())}
                          </span>
                          {isSortable &&
                            (sortDir === "asc" ? (
                              <ArrowUp className="h-3 w-3 text-blue-500" />
                            ) : sortDir === "desc" ? (
                              <ArrowDown className="h-3 w-3 text-blue-500" />
                            ) : (
                              <ArrowUpDown className="h-3 w-3 opacity-35" />
                            ))}
                        </div>
                      </th>
                    );
                  })}
                </tr>
              ))}
            </thead>

            <tbody className="divide-y divide-[var(--qp-border)] bg-[var(--qp-surface)]">
              {sortedTableRows.length === 0 ? (
                <tr>
                  <td
                    colSpan={columns.length}
                    className="px-6 py-16 text-center text-xs text-[var(--qp-muted)]"
                  >
                    当前分组暂无自选证券。点击右上角「添加证券」或按{" "}
                    <kbd className="rounded border border-[var(--qp-border)] px-1.5 py-0.5 font-mono">
                      Ctrl+K
                    </kbd>{" "}
                    搜索代码或拼音首字母（如 <code className="font-mono">600519</code> /{" "}
                    <code className="font-mono">gzmt</code> / <code className="font-mono">000300</code>）即可添加。
                  </td>
                </tr>
              ) : (
                <SortableContext items={rowDragIds} strategy={verticalListSortingStrategy}>
                  {sortedTableRows.map((row) => (
                    <SortableStockTableRow
                      key={row.id}
                      row={row}
                      dragDisabled={isSortedView}
                      onSelectStockRow={onSelectStockRow}
                    />
                  ))}
                </SortableContext>
              )}
            </tbody>
          </table>
        </DndContext>
      </div>
    </div>
  );
}
