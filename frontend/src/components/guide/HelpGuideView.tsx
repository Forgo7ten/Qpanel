import { useEffect, useMemo, useState } from "react";
import { BookOpen, ChevronLeft, ChevronRight, ListTree, Loader2, Search } from "lucide-react";

interface GuideTocItem {
  id: string;
  level: number;
  text: string;
}

interface GuideChapter {
  slug: string;
  shortTitle: string;
  title: string;
  toc: GuideTocItem[];
  html: string;
  plainText: string;
}

let cachedBundle: GuideChapter[] | null = null;

export function HelpGuideView() {
  const [chapters, setChapters] = useState<GuideChapter[]>(cachedBundle || []);
  const [activeSlug, setActiveSlug] = useState<string>("overview");
  const [searchText, setSearchText] = useState("");
  const [loading, setLoading] = useState(!cachedBundle);
  const [error, setError] = useState("");

  useEffect(() => {
    if (cachedBundle) return;
    let cancelled = false;
    setLoading(true);
    fetch("/guide-bundle.json")
      .then((res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return res.json() as Promise<{ chapters: GuideChapter[] }>;
      })
      .then((data) => {
        if (cancelled) return;
        cachedBundle = data.chapters || [];
        setChapters(cachedBundle);
        if (cachedBundle.length > 0) {
          setActiveSlug(cachedBundle[0].slug);
        }
      })
      .catch(() => {
        if (!cancelled) setError("未能加载静态帮助文档资源");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const searchHits = useMemo(() => {
    const q = searchText.trim().toLowerCase();
    if (!q) return [];
    return chapters
      .map((ch) => {
        const lower = ch.plainText.toLowerCase();
        const pos = lower.indexOf(q);
        if (pos === -1 && !ch.title.toLowerCase().includes(q)) return null;
        const start = Math.max(0, pos - 28);
        const snippet =
          pos >= 0
            ? `${start > 0 ? "…" : ""}${ch.plainText.slice(start, pos + q.length + 52)}…`
            : ch.shortTitle;
        return { slug: ch.slug, shortTitle: ch.shortTitle, snippet };
      })
      .filter((x): x is { slug: string; shortTitle: string; snippet: string } => x !== null);
  }, [chapters, searchText]);

  const activeIndex = Math.max(
    0,
    chapters.findIndex((c) => c.slug === activeSlug)
  );
  const activeChapter = chapters[activeIndex] || null;

  const selectChapter = (slug: string, anchorId?: string) => {
    setActiveSlug(slug);
    window.requestAnimationFrame(() => {
      if (anchorId) {
        const el = document.getElementById(anchorId);
        if (el) {
          el.scrollIntoView({ behavior: "smooth", block: "start" });
          return;
        }
      }
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
  };

  if (loading) {
    return (
      <div className="flex min-h-[60vh] items-center justify-center gap-2 text-xs text-[var(--qp-muted)]">
        <Loader2 className="h-4 w-4 animate-spin text-blue-500" />
        <span>正在加载帮助文档...</span>
      </div>
    );
  }

  if (error || !activeChapter) {
    return (
      <div className="mx-auto max-w-4xl p-6 text-center text-xs text-[var(--qp-muted)]">
        {error || "暂无帮助文档内容"}
      </div>
    );
  }

  const prevChapter = activeIndex > 0 ? chapters[activeIndex - 1] : null;
  const nextChapter = activeIndex < chapters.length - 1 ? chapters[activeIndex + 1] : null;

  return (
    <div className="mx-auto grid max-w-7xl grid-cols-1 gap-5 p-4 md:grid-cols-12 md:p-6">
      {/* Left Chapter Navigation & Full-Text Filter */}
      <aside className="md:col-span-3 xl:col-span-3">
        <div className="sticky top-16 space-y-3 rounded-xl border border-[var(--qp-border)] bg-[var(--qp-surface)] p-3.5 text-xs">
          <div className="flex items-center gap-2 font-semibold text-[var(--qp-text)]">
            <BookOpen className="h-4 w-4 text-blue-500" />
            <span>使用指南与指标说明</span>
          </div>

          <div className="relative">
            <Search className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-[var(--qp-muted)]" />
            <input
              value={searchText}
              onChange={(e) => setSearchText(e.target.value)}
              placeholder="搜索指标/术语/状态..."
              className="h-7 w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] pr-2.5 pl-8 text-xs outline-none focus:border-blue-500"
            />
          </div>

          {searchText.trim() ? (
            <div className="space-y-1.5">
              <div className="text-[11px] text-[var(--qp-muted)]">
                匹配章节 ({searchHits.length})
              </div>
              {searchHits.length === 0 ? (
                <div className="rounded-lg bg-[var(--qp-bg)] px-2.5 py-2 text-[11px] text-[var(--qp-muted)]">
                  未找到包含「{searchText.trim()}」的章节
                </div>
              ) : (
                searchHits.map((hit) => (
                  <button
                    key={hit.slug}
                    type="button"
                    onClick={() => selectChapter(hit.slug)}
                    className={`w-full rounded-lg border px-2.5 py-2 text-left transition ${
                      hit.slug === activeChapter.slug
                        ? "border-blue-500/40 bg-blue-600/10 text-[var(--qp-text)]"
                        : "border-[var(--qp-border)] bg-[var(--qp-bg)] hover:border-blue-500/30"
                    }`}
                  >
                    <div className="font-semibold text-blue-500 dark:text-blue-400">
                      {hit.shortTitle}
                    </div>
                    <div className="mt-0.5 line-clamp-2 text-[11px] text-[var(--qp-muted)]">
                      {hit.snippet}
                    </div>
                  </button>
                ))
              )}
            </div>
          ) : (
            <nav className="space-y-1">
              {chapters.map((ch) => {
                const active = ch.slug === activeChapter.slug;
                return (
                  <button
                    key={ch.slug}
                    type="button"
                    onClick={() => selectChapter(ch.slug)}
                    className={`flex w-full items-center rounded-lg px-2.5 py-2 text-left font-medium transition ${
                      active
                        ? "bg-blue-600 text-white shadow-sm"
                        : "text-[var(--qp-muted)] hover:bg-[var(--qp-surface-2)] hover:text-[var(--qp-text)]"
                    }`}
                  >
                    <span className="truncate">{ch.shortTitle}</span>
                  </button>
                );
              })}
            </nav>
          )}
        </div>
      </aside>

      {/* Main Pre-Compiled Static HTML Content */}
      <section className="md:col-span-9 xl:col-span-7">
        <article className="rounded-xl border border-[var(--qp-border)] bg-[var(--qp-surface)] p-5 shadow-sm md:p-7">
          <div
            className="qp-guide-prose"
            onClick={(e) => {
              const anchor = (e.target as HTMLElement).closest(
                "a[data-guide-slug], a[data-guide-anchor]"
              );
              if (anchor) {
                e.preventDefault();
                const slug = anchor.getAttribute("data-guide-slug") || activeChapter.slug;
                const hash = anchor.getAttribute("data-guide-anchor") || undefined;
                selectChapter(slug, hash);
              }
            }}
            dangerouslySetInnerHTML={{ __html: activeChapter.html }}
          />

          <div className="mt-8 flex items-center justify-between gap-3 border-t border-[var(--qp-border)] pt-4 text-xs">
            {prevChapter ? (
              <button
                type="button"
                onClick={() => selectChapter(prevChapter.slug)}
                className="flex items-center gap-1.5 rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2 font-medium text-[var(--qp-text)] hover:border-blue-500/40"
              >
                <ChevronLeft className="h-3.5 w-3.5" />
                <span>{prevChapter.shortTitle}</span>
              </button>
            ) : (
              <div />
            )}

            {nextChapter ? (
              <button
                type="button"
                onClick={() => selectChapter(nextChapter.slug)}
                className="flex items-center gap-1.5 rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2 font-medium text-[var(--qp-text)] hover:border-blue-500/40"
              >
                <span>{nextChapter.shortTitle}</span>
                <ChevronRight className="h-3.5 w-3.5" />
              </button>
            ) : (
              <div />
            )}
          </div>
        </article>
      </section>

      {/* Right On-Page Section Outline */}
      <aside className="hidden xl:col-span-2 xl:block">
        <div className="sticky top-16 max-h-[calc(100vh-5.5rem)] overflow-y-auto rounded-xl border border-[var(--qp-border)] bg-[var(--qp-surface)] p-3.5 text-xs">
          <div className="mb-2 flex items-center gap-1.5 font-semibold text-[var(--qp-text)]">
            <ListTree className="h-3.5 w-3.5 text-blue-500" />
            <span>本页目录</span>
          </div>
          {activeChapter.toc.length === 0 ? (
            <div className="text-[11px] text-[var(--qp-muted)]">无子章节</div>
          ) : (
            <ul className="space-y-1 text-[11px]">
              {activeChapter.toc.map((item) => (
                <li key={item.id}>
                  <button
                    type="button"
                    onClick={() => {
                      const el = document.getElementById(item.id);
                      el?.scrollIntoView({ behavior: "smooth", block: "start" });
                    }}
                    className={`w-full truncate rounded px-1.5 py-1 text-left text-[var(--qp-muted)] transition hover:bg-[var(--qp-surface-2)] hover:text-[var(--qp-text)] ${
                      item.level === 3 ? "pl-3.5 opacity-85" : "font-medium"
                    }`}
                  >
                    {item.text}
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      </aside>
    </div>
  );
}
