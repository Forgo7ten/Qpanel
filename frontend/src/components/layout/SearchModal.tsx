import { useEffect, useRef, useState } from "react";
import { Check, Plus, Search, X } from "lucide-react";
import { api, ApiClientError } from "../../api/client";
import type { SecuritySearchHit, WatchGroup } from "../../api/types";

export function SearchModal({
  open,
  onClose,
  groups,
  activeGroupId,
  existingUids,
  watchedGroupsByUid = {},
  onAdded,
}: {
  open: boolean;
  onClose: () => void;
  groups: WatchGroup[];
  activeGroupId: number | null;
  existingUids: Set<string>;
  watchedGroupsByUid?: Record<string, number[]>;
  onAdded: () => void;
}) {
  const [query, setQuery] = useState("");
  const [hits, setHits] = useState<SecuritySearchHit[]>([]);
  const [selectedGroups, setSelectedGroups] = useState<number[]>([]);
  const [addingUid, setAddingUid] = useState<string | null>(null);
  const [highlightIdx, setHighlightIdx] = useState(0);
  const [searching, setSearching] = useState(false);
  const [error, setError] = useState("");
  const searchSeqRef = useRef(0);

  useEffect(() => {
    if (!open) return;
    setQuery("");
    setError("");
    setHighlightIdx(0);
    setSelectedGroups(activeGroupId !== null ? [activeGroupId] : []);
  }, [open, activeGroupId]);

  useEffect(() => {
    if (!open) return;
    const seq = ++searchSeqRef.current;
    setSearching(true);
    const timer = setTimeout(() => {
      api
        .searchSecurities(query)
        .then((res) => {
          if (seq !== searchSeqRef.current) return;
          setHits(res);
          setHighlightIdx(0);
        })
        .catch(() => {})
        .finally(() => {
          if (seq === searchSeqRef.current) setSearching(false);
        });
    }, query ? 120 : 0);
    return () => clearTimeout(timer);
  }, [query, open]);

  if (!open) return null;

  const customGroups = groups.filter((g) => g.id !== null) as Array<WatchGroup & { id: number }>;

  const toggleGroup = (gid: number) => {
    setSelectedGroups((prev) =>
      prev.includes(gid) ? prev.filter((x) => x !== gid) : [...prev, gid]
    );
  };

  const handleAdd = async (uid: string) => {
    setError("");
    setAddingUid(uid);
    try {
      if (existingUids.has(uid) && selectedGroups.length > 0) {
        await api.updateWatchItemGroups(uid, selectedGroups);
      } else {
        await api.addWatchItem(uid, selectedGroups);
      }
      onAdded();
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "添加证券失败");
    } finally {
      setAddingUid(null);
    }
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === "Escape") {
      e.stopPropagation();
      onClose();
      return;
    }
    if (e.key === "ArrowDown" && hits.length > 0) {
      e.preventDefault();
      setHighlightIdx((i) => (i + 1) % hits.length);
    } else if (e.key === "ArrowUp" && hits.length > 0) {
      e.preventDefault();
      setHighlightIdx((i) => (i - 1 + hits.length) % hits.length);
    } else if (e.key === "Enter") {
      e.preventDefault();
      if (searching) {
        if (query.trim().length >= 6 && /^[A-Za-z]{0,2}\.?\d{6}$/.test(query.trim())) {
          handleAdd(query.trim());
        }
        return;
      }
      if (hits[highlightIdx]) {
        handleAdd(hits[highlightIdx].security_uid);
      } else if (query.trim().length >= 6) {
        handleAdd(query.trim());
      }
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center bg-black/60 pt-16 backdrop-blur-sm"
      onClick={onClose}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        onKeyDown={handleKeyDown}
        className="w-full max-w-xl rounded-xl border border-[var(--qp-border)] bg-[var(--qp-surface)] shadow-2xl"
      >
        <div className="flex items-center gap-2 border-b border-[var(--qp-border)] px-4 py-3">
          <Search className="h-4 w-4 text-[var(--qp-muted)]" />
          <input
            autoFocus
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="输入证券代码 (600519 / 920001 / SH.000300)、中文名称或拼音缩写 (gzmt / hs300)..."
            className="w-full bg-transparent text-sm outline-none"
          />
          <button
            type="button"
            onClick={onClose}
            className="rounded p-1 text-[var(--qp-muted)] hover:bg-[var(--qp-surface-2)]"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {error && (
          <div className="border-b border-red-500/30 bg-red-500/10 px-4 py-2 text-xs text-red-400">
            {error}
          </div>
        )}

        {customGroups.length > 0 && (
          <div className="flex flex-wrap items-center gap-1.5 border-b border-[var(--qp-border)] bg-[var(--qp-bg)] px-4 py-2 text-xs">
            <span className="text-[var(--qp-muted)]">归属分组：</span>
            {customGroups.map((g) => {
              const checked = selectedGroups.includes(g.id);
              return (
                <button
                  key={g.id}
                  type="button"
                  onClick={() => toggleGroup(g.id)}
                  className={`rounded-full px-2.5 py-0.5 transition ${
                    checked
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

        <div className="max-h-80 divide-y divide-[var(--qp-border)] overflow-y-auto">
          {hits.map((item, idx) => {
            const already = existingUids.has(item.security_uid);
            const curGroups = watchedGroupsByUid[item.security_uid] || [];
            const isHighlighted = idx === highlightIdx;
            return (
              <div
                key={item.security_uid}
                onMouseEnter={() => setHighlightIdx(idx)}
                className={`flex items-center justify-between px-4 py-2.5 text-sm transition ${
                  isHighlighted ? "bg-[var(--qp-row-hover)]" : ""
                }`}
              >
                <div className="flex items-center gap-2.5">
                  <span className="font-mono text-xs font-medium text-blue-500 dark:text-blue-400">
                    {item.security_uid}
                  </span>
                  <span className="font-medium">{item.name}</span>
                  <span className="rounded bg-[var(--qp-surface-2)] px-1.5 py-0.5 text-[10px] text-[var(--qp-muted)]">
                    {item.asset_type}
                  </span>
                  {already && curGroups.length > 0 && (
                    <span className="text-[11px] text-[var(--qp-muted)]">
                      已入 {curGroups.length} 组
                    </span>
                  )}
                </div>
                <button
                  type="button"
                  disabled={addingUid === item.security_uid}
                  onClick={() => handleAdd(item.security_uid)}
                  className={`flex items-center gap-1 rounded-md px-2.5 py-1 text-xs font-medium transition ${
                    already
                      ? "bg-emerald-500/15 text-emerald-500 hover:bg-emerald-500/25 dark:text-emerald-400"
                      : "bg-blue-600 text-white hover:bg-blue-500"
                  }`}
                >
                  {already ? (
                    <>
                      <Check className="h-3.5 w-3.5" />
                      <span>已自选 · 同步分组</span>
                    </>
                  ) : (
                    <>
                      <Plus className="h-3.5 w-3.5" />
                      <span>{addingUid === item.security_uid ? "添加中..." : "加入自选"}</span>
                    </>
                  )}
                </button>
              </div>
            );
          })}

          {query.trim().length >= 6 && hits.length === 0 && (
            <div className="flex items-center justify-between px-4 py-4 text-xs text-[var(--qp-muted)]">
              <span>未在本地代码表中找到“{query}”，可直接按证券代码注册并拉取行情：</span>
              <button
                type="button"
                onClick={() => handleAdd(query.trim())}
                className="rounded-md bg-blue-600 px-3 py-1.5 font-medium text-white hover:bg-blue-500"
              >
                直接添加 {query.trim().toUpperCase()}
              </button>
            </div>
          )}
        </div>

        <div className="flex items-center justify-between border-t border-[var(--qp-border)] bg-[var(--qp-bg)] px-4 py-2 text-[11px] text-[var(--qp-muted)]">
          <span>支持 ↑ / ↓ 选择，Enter 键一键加入自选，Esc 关闭</span>
          <span>共匹配 {hits.length} 条结果</span>
        </div>
      </div>
    </div>
  );
}
