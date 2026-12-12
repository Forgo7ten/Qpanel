import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const FRONTEND_DIR = path.resolve(__dirname, "..");
const GUIDE_SRC_DIR = path.resolve(FRONTEND_DIR, "..", "docs", "guide");
const PUBLIC_DIR = path.resolve(FRONTEND_DIR, "public");

const CHAPTER_ORDER = [
  { file: "README.md", slug: "overview", shortTitle: "总览与常见问题" },
  {
    file: "01-watchlist-and-workspace.md",
    slug: "01-watchlist-and-workspace",
    shortTitle: "01 · 看盘工作台与分组",
  },
  {
    file: "02-indicators-and-cell-logic.md",
    slug: "02-indicators-and-cell-logic",
    shortTitle: "02 · 指标与单元格状态",
  },
  {
    file: "03-kline-drawer-and-formulas.md",
    slug: "03-kline-drawer-and-formulas",
    shortTitle: "03 · K线抽屉与公式工坊",
  },
  {
    file: "04-alerts-webhooks-and-settings.md",
    slug: "04-alerts-webhooks-and-settings",
    shortTitle: "04 · 预警引擎与Webhook",
  },
];

const FILE_TO_SLUG = Object.fromEntries(CHAPTER_ORDER.map((c) => [c.file, c.slug]));

function escapeHtml(str) {
  return str
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function unescapeHtml(str) {
  return str
    .replace(/&quot;/g, '"')
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&amp;/g, "&");
}

function normalizeAnchorHash(rawHash) {
  if (!rawHash) return "";
  const decoded = unescapeHtml(rawHash).trim().replace(/^#/, "");
  if (!decoded) return "";
  if (decoded.startsWith("sec-")) return decoded;
  const clean =
    decoded
      .replace(/`([^`]+)`/g, "$1")
      .replace(/[^\p{L}\p{N}]+/gu, "-")
      .replace(/^-+|-+$/g, "")
      .toLowerCase() || "section";
  return `sec-${clean}`;
}

function slugifyHeading(text, used) {
  const clean = text
    .replace(/`([^`]+)`/g, "$1")
    .replace(/[^\p{L}\p{N}]+/gu, "-")
    .replace(/^-+|-+$/g, "")
    .toLowerCase() || "section";
  let id = `sec-${clean}`;
  let n = 2;
  while (used.has(id)) {
    id = `sec-${clean}-${n++}`;
  }
  used.add(id);
  return id;
}

function readBracedArg(src, startIdx) {
  let i = startIdx;
  while (i < src.length && src[i] === " ") i++;
  if (src[i] !== "{") {
    return { content: src[i] || "", nextIdx: Math.min(src.length, i + 1) };
  }
  let depth = 0;
  let j = i;
  for (; j < src.length; j++) {
    if (src[j] === "\\" && j + 1 < src.length) {
      j++;
      continue;
    }
    if (src[j] === "{") depth++;
    else if (src[j] === "}") {
      depth--;
      if (depth === 0) {
        return { content: src.slice(i + 1, j), nextIdx: j + 1 };
      }
    }
  }
  return { content: src.slice(i + 1), nextIdx: src.length };
}

function latexToHtml(tex) {
  let out = "";
  let i = 0;
  while (i < tex.length) {
    const ch = tex[i];
    if (ch === "\\") {
      const rest = tex.slice(i + 1);
      if (rest.startsWith("text")) {
        const arg = readBracedArg(tex, i + 5);
        const rawText = arg.content
          .replace(/\\_/g, "_")
          .replace(/\\%/g, "%")
          .replace(/\\\{/g, "{")
          .replace(/\\\}/g, "}");
        out += `<span class="qp-math-text">${escapeHtml(rawText)}</span>`;
        i = arg.nextIdx;
        continue;
      }
      if (rest.startsWith("frac")) {
        const num = readBracedArg(tex, i + 5);
        const den = readBracedArg(tex, num.nextIdx);
        out += `<span class="qp-math-frac"><span class="qp-math-num">${latexToHtml(
          num.content
        )}</span><span class="qp-math-den">${latexToHtml(den.content)}</span></span>`;
        i = den.nextIdx;
        continue;
      }
      if (rest.startsWith("sqrt")) {
        const arg = readBracedArg(tex, i + 5);
        out += `√<span class="qp-math-sqrt">${latexToHtml(arg.content)}</span>`;
        i = arg.nextIdx;
        continue;
      }
      if (rest.startsWith("bar")) {
        const arg = readBracedArg(tex, i + 4);
        out += `<span class="qp-math-bar">${latexToHtml(arg.content)}</span>`;
        i = arg.nextIdx;
        continue;
      }
      const cmdMatch = rest.match(/^([a-zA-Z]+|[_%{} ])/);
      if (cmdMatch) {
        const cmd = cmdMatch[1];
        const symMap = {
          sum: "∑",
          times: " × ",
          cdot: " · ",
          le: " ≤ ",
          ge: " ≥ ",
          in: " ∈ ",
          iff: " ⇔ ",
          Delta: "Δ",
          alpha: "α",
          max: "max",
          min: "min",
          dots: "…",
          left: "",
          right: "",
          _: "_",
          "%": "%",
          "{": "{",
          "}": "}",
          " ": " ",
        };
        out += symMap[cmd] !== undefined ? symMap[cmd] : escapeHtml(cmd);
        i += 1 + cmd.length;
        continue;
      }
      i++;
      continue;
    }
    if (ch === "_" || ch === "^") {
      const tag = ch === "_" ? "sub" : "sup";
      const arg = readBracedArg(tex, i + 1);
      out += `<${tag}>${latexToHtml(arg.content)}</${tag}>`;
      i = arg.nextIdx;
      continue;
    }
    out += escapeHtml(ch);
    i++;
  }
  return out;
}

function compileMermaidToHtml(source) {
  const lines = source
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter((l) => l && !l.startsWith("%%"));
  if (lines.length === 0) return "";

  const first = lines[0];
  if (first.startsWith("stateDiagram")) {
    const steps = [];
    for (const line of lines.slice(1)) {
      const m = line.match(/^(\[\*\]|[A-Za-z0-9_]+)\s*-->\s*(\[\*\]|[A-Za-z0-9_]+)\s*:\s*(.+)$/);
      if (m) {
        const from = m[1] === "[*]" ? "初始" : m[1];
        const to = m[2] === "[*]" ? "结束" : m[2];
        steps.push(
          `<div class="qp-flow-step"><span class="qp-flow-node">${escapeHtml(
            from
          )}</span><span class="qp-flow-arrow">→</span><span class="qp-flow-node qp-flow-node-target">${escapeHtml(
            to
          )}</span><span class="qp-flow-cond">${escapeHtml(m[3])}</span></div>`
        );
      }
    }
    return `<div class="qp-flow-box"><div class="qp-flow-title">状态流转示意</div><div class="qp-flow-list">${steps.join(
      ""
    )}</div></div>`;
  }

  const nodeLabels = new Map();
  const registerNodeToken = (raw) => {
    const t = raw.trim();
    const m =
      t.match(/^([A-Za-z0-9_]+)\["([^"]+)"\]$/) ||
      t.match(/^([A-Za-z0-9_]+)\{"([^"]+)"\}$/) ||
      t.match(/^([A-Za-z0-9_]+)\[([^\]]+)\]$/) ||
      t.match(/^([A-Za-z0-9_]+)\{([^}]+)\}$/);
    if (m) {
      const isDecision = t.includes("{");
      nodeLabels.set(m[1], { label: m[2], isDecision });
      return m[1];
    }
    return t;
  };

  const groups = [];
  let currentGroup = { title: "流程示意", edges: [] };

  for (const line of lines.slice(1)) {
    if (line.startsWith("subgraph ")) {
      if (currentGroup.edges.length > 0) groups.push(currentGroup);
      const sg = line.slice(9).trim();
      const m = sg.match(/^([A-Za-z0-9_]+)\["([^"]+)"\]$/);
      if (m) {
        nodeLabels.set(m[1], { label: m[2], isDecision: false });
        currentGroup = { title: m[2], edges: [] };
      } else {
        currentGroup = { title: sg.replace(/"/g, ""), edges: [] };
      }
      continue;
    }
    if (line === "end") {
      if (currentGroup.edges.length > 0) groups.push(currentGroup);
      currentGroup = { title: "阶段衔接", edges: [] };
      continue;
    }

    let edgeMatch =
      line.match(/^(.+?)\s*--\s*"([^"]+)"\s*-->\s*(.+)$/) ||
      line.match(/^(.+?)\s*==>\s*\|"([^"]+)"\|\s*(.+)$/) ||
      line.match(/^(.+?)\s*-->\s*\|"?([^"|]+)"?\|\s*(.+)$/);
    if (edgeMatch) {
      const fromId = registerNodeToken(edgeMatch[1]);
      const cond = edgeMatch[2].trim();
      const toId = registerNodeToken(edgeMatch[3]);
      currentGroup.edges.push({ fromId, cond, toId });
      continue;
    }

    // Chain or single arrow without label: A --> B --> C
    if (line.includes("-->") || line.includes("==>")) {
      const parts = line.split(/\s*(?:-->|==>)\s*/);
      for (let k = 0; k < parts.length - 1; k++) {
        const fromId = registerNodeToken(parts[k]);
        const toId = registerNodeToken(parts[k + 1]);
        currentGroup.edges.push({ fromId, cond: "", toId });
      }
    }
  }
  if (currentGroup.edges.length > 0) groups.push(currentGroup);

  const renderNode = (id) => {
    const info = nodeLabels.get(id) || { label: id, isDecision: false };
    const cls = info.isDecision ? "qp-flow-node qp-flow-node-decision" : "qp-flow-node";
    return `<span class="${cls}">${escapeHtml(info.label)}</span>`;
  };

  return groups
    .map(
      (g) =>
        `<div class="qp-flow-box"><div class="qp-flow-title">${escapeHtml(
          g.title
        )}</div><div class="qp-flow-list">${g.edges
          .map(
            (e) =>
              `<div class="qp-flow-step">${renderNode(e.fromId)}${
                e.cond
                  ? `<span class="qp-flow-cond-badge">${escapeHtml(e.cond)}</span>`
                  : ""
              }<span class="qp-flow-arrow">→</span>${renderNode(e.toId)}</div>`
          )
          .join("")}</div></div>`
    )
    .join("");
}

function renderInline(raw) {
  const tokens = [];
  const stash = (html) => {
    const key = `\u0000TOK${tokens.length}\u0000`;
    tokens.push(html);
    return key;
  };

  // 1. Protect inline code spans first
  let s = raw.replace(/`([^`]+)`/g, (_, code) =>
    stash(`<code class="qp-guide-code">${escapeHtml(code)}</code>`)
  );

  // 2. Protect inline math $...$
  s = s.replace(/\$([^$\n]+)\$/g, (_, tex) =>
    stash(`<span class="qp-math-inline">${latexToHtml(tex)}</span>`)
  );

  // 3. Protect explicit <br> / <br/> in table cells before escaping raw < and >
  s = s.replace(/<br\s*\/?>/gi, () => stash("<br />"));

  // 4. Escape remaining HTML characters
  s = escapeHtml(s);

  // 5. Links [label](href) (href was already escaped in step 4, so unescape before parsing & single-escape on output)
  s = s.replace(/\[([^\]]+)\]\(([^)]+)\)/g, (_, labelHtml, escapedHref) => {
    const rawHref = unescapeHtml(escapedHref).trim();
    const [filePart, hashPart] = rawHref.split("#");
    const cleanFile = filePart.replace(/^\.\//, "");
    const targetSlug = FILE_TO_SLUG[cleanFile];
    const inner = renderInlineTokens(labelHtml, tokens);
    const normAnchor = normalizeAnchorHash(hashPart || "");
    if (targetSlug) {
      const hashAttr = normAnchor ? ` data-guide-anchor="${escapeHtml(normAnchor)}"` : "";
      return stash(
        `<a href="#guide:${targetSlug}" data-guide-slug="${targetSlug}"${hashAttr} class="qp-guide-link">${inner}</a>`
      );
    }
    if (!cleanFile && normAnchor) {
      return stash(
        `<a href="#${escapeHtml(normAnchor)}" data-guide-anchor="${escapeHtml(normAnchor)}" class="qp-guide-link">${inner}</a>`
      );
    }
    const safeHref = /^(https?:|mailto:|\/)/i.test(rawHref) ? rawHref : "#";
    return stash(
      `<a href="${escapeHtml(safeHref)}" target="_blank" rel="noreferrer" class="qp-guide-link">${inner}</a>`
    );
  });

  return renderInlineTokens(s, tokens);
}

function renderInlineTokens(str, tokens) {
  // Bold & italic
  let s = str.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  // Restore stashed tokens (may nest once via links)
  for (let pass = 0; pass < 2; pass++) {
    s = s.replace(/\u0000TOK(\d+)\u0000/g, (_, idx) => tokens[Number(idx)] ?? "");
  }
  return s;
}

function splitTableRow(line) {
  let trimmed = line.trim();
  if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
  if (trimmed.endsWith("|")) trimmed = trimmed.slice(0, -1);
  const cells = [];
  let cur = "";
  let inCode = false;
  let inMath = false;
  for (let i = 0; i < trimmed.length; i++) {
    const ch = trimmed[i];
    if (ch === "\\" && i + 1 < trimmed.length) {
      cur += ch + trimmed[i + 1];
      i++;
      continue;
    }
    if (ch === "`") inCode = !inCode;
    else if (ch === "$" && !inCode) inMath = !inMath;
    if (ch === "|" && !inCode && !inMath) {
      cells.push(cur.trim());
      cur = "";
    } else {
      cur += ch;
    }
  }
  cells.push(cur.trim());
  return cells;
}

function compileMarkdownChapter(md, fallbackTitle) {
  const lines = md.replace(/\r\n/g, "\n").split("\n");
  const htmlParts = [];
  const toc = [];
  const usedIds = new Set();
  let chapterTitle = fallbackTitle;

  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) {
      i++;
      continue;
    }

    // Fenced code block
    const fenceMatch = trimmed.match(/^```([A-Za-z0-9_-]*)$/);
    if (fenceMatch) {
      const lang = fenceMatch[1].toLowerCase();
      const buf = [];
      i++;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        buf.push(lines[i]);
        i++;
      }
      if (i < lines.length) i++;
      const blockContent = buf.join("\n");
      if (lang === "mermaid") {
        htmlParts.push(compileMermaidToHtml(blockContent));
      } else {
        htmlParts.push(
          `<pre class="qp-guide-pre"><code>${escapeHtml(blockContent)}</code></pre>`
        );
      }
      continue;
    }

    // Block math $$...$$
    if (trimmed.startsWith("$$")) {
      let tex = "";
      if (trimmed.endsWith("$$") && trimmed.length > 4) {
        tex = trimmed.slice(2, -2);
        i++;
      } else {
        const buf = [trimmed.slice(2)];
        i++;
        while (i < lines.length && !lines[i].trim().endsWith("$$")) {
          buf.push(lines[i]);
          i++;
        }
        if (i < lines.length) {
          buf.push(lines[i].trim().slice(0, -2));
          i++;
        }
        tex = buf.join("\n");
      }
      htmlParts.push(`<div class="qp-math-block">${latexToHtml(tex.trim())}</div>`);
      continue;
    }

    // Horizontal rule
    if (/^---+$/.test(trimmed)) {
      htmlParts.push('<hr class="qp-guide-hr" />');
      i++;
      continue;
    }

    // Headings (# ~ ######)
    const hMatch = trimmed.match(/^(#{1,6})\s+(.+)$/);
    if (hMatch) {
      const level = hMatch[1].length;
      const rawHeading = hMatch[2].trim();
      const plainHeading = rawHeading.replace(/`([^`]+)`/g, "$1").replace(/\*\*/g, "");
      if (level === 1) {
        chapterTitle = plainHeading;
      }
      const id = slugifyHeading(plainHeading, usedIds);
      if (level === 2 || level === 3) {
        toc.push({ id, level, text: plainHeading });
      }
      htmlParts.push(
        `<h${level} id="${id}" class="qp-guide-h${level}">${renderInline(rawHeading)}</h${level}>`
      );
      i++;
      continue;
    }

    // Blockquote / GitHub Alert
    if (trimmed.startsWith(">")) {
      const qLines = [];
      while (i < lines.length && lines[i].trim().startsWith(">")) {
        qLines.push(lines[i].trim().replace(/^>\s?/, ""));
        i++;
      }
      const firstLine = qLines[0] || "";
      const alertMatch = firstLine.match(/^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*(.*)$/);
      if (alertMatch) {
        const kind = alertMatch[1].toLowerCase();
        const restFirst = alertMatch[2].trim();
        const labelMap = {
          note: "说明",
          tip: "提示",
          important: "重点",
          warning: "注意",
          caution: "警示",
        };
        const bodyLines = restFirst ? [restFirst, ...qLines.slice(1)] : qLines.slice(1);
        const bodyHtml = bodyLines
          .filter((l) => l.trim() !== "")
          .map((l) => `<p>${renderInline(l)}</p>`)
          .join("");
        htmlParts.push(
          `<div class="qp-guide-alert qp-guide-alert-${kind}"><div class="qp-guide-alert-title">${labelMap[kind]}</div><div class="qp-guide-alert-body">${bodyHtml}</div></div>`
        );
      } else {
        const bodyHtml = qLines
          .filter((l) => l.trim() !== "")
          .map((l) => `<p>${renderInline(l)}</p>`)
          .join("");
        htmlParts.push(`<blockquote class="qp-guide-quote">${bodyHtml}</blockquote>`);
      }
      continue;
    }

    // GFM Table
    if (
      trimmed.includes("|") &&
      i + 1 < lines.length &&
      /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$/.test(lines[i + 1])
    ) {
      const headers = splitTableRow(lines[i]);
      const aligns = splitTableRow(lines[i + 1]).map((a) => {
        if (a.startsWith(":") && a.endsWith(":")) return "center";
        if (a.endsWith(":")) return "right";
        return "left";
      });
      i += 2;
      const bodyRows = [];
      while (i < lines.length && lines[i].trim().includes("|") && lines[i].trim() !== "") {
        bodyRows.push(splitTableRow(lines[i]));
        i++;
      }
      const thHtml = headers
        .map(
          (h, idx) =>
            `<th style="text-align:${aligns[idx] || "left"}">${renderInline(h)}</th>`
        )
        .join("");
      const trHtml = bodyRows
        .map(
          (cols) =>
            `<tr>${headers
              .map(
                (_, idx) =>
                  `<td style="text-align:${aligns[idx] || "left"}">${renderInline(
                    cols[idx] ?? ""
                  )}</td>`
              )
              .join("")}</tr>`
        )
        .join("");
      htmlParts.push(
        `<div class="qp-guide-table-wrap"><table class="qp-guide-table"><thead><tr>${thHtml}</tr></thead><tbody>${trHtml}</tbody></table></div>`
      );
      continue;
    }

    // Ordered / Unordered List (recursively compiles indented tables, alerts, code blocks, math, and sub-lists)
    const listMatch = line.match(/^(\s*)([-*]|\d+\.)\s+(.+)$/);
    if (listMatch) {
      const baseIndent = listMatch[1].length;
      const isOrdered = /\d+\./.test(listMatch[2]);
      const tag = isOrdered ? "ol" : "ul";
      const items = [];

      while (i < lines.length) {
        if (lines[i].trim() === "") {
          let k = i + 1;
          while (k < lines.length && lines[k].trim() === "") k++;
          if (k < lines.length) {
            const nextM = lines[k].match(/^(\s*)([-*]|\d+\.)\s+(.+)$/);
            if (
              nextM &&
              nextM[1].length === baseIndent &&
              /\d+\./.test(nextM[2]) === isOrdered
            ) {
              i = k;
            } else {
              break;
            }
          } else {
            break;
          }
        }
        const curLine = lines[i];
        const m = curLine.match(/^(\s*)([-*]|\d+\.)\s+(.+)$/);
        if (!m || m[1].length !== baseIndent || /\d+\./.test(m[2]) !== isOrdered) break;
        const firstLineHtml = renderInline(m[3].trim());
        const childLines = [];
        i++;

        while (i < lines.length) {
          const nextRaw = lines[i];
          const nextTrim = nextRaw.trim();
          if (!nextTrim) {
            // Look ahead past blank lines to see if an indented child block continues this list item
            let k = i + 1;
            while (k < lines.length && lines[k].trim() === "") k++;
            if (k < lines.length) {
              const leadSpaces = (lines[k].match(/^(\s*)/)?.[1] || "").length;
              if (leadSpaces > baseIndent) {
                childLines.push("");
                i++;
                continue;
              }
            }
            break;
          }
          const leadSpaces = (nextRaw.match(/^(\s*)/)?.[1] || "").length;
          if (leadSpaces > baseIndent) {
            const stripLen = Math.min(leadSpaces, baseIndent + 3);
            childLines.push(nextRaw.slice(stripLen));
            i++;
            continue;
          }
          break;
        }

        let childHtml = "";
        if (childLines.some((l) => l.trim() !== "")) {
          childHtml = compileMarkdownChapter(childLines.join("\n"), "").html;
        }
        items.push(`<li><div>${firstLineHtml}</div>${childHtml}</li>`);
      }

      htmlParts.push(`<${tag} class="qp-guide-list">${items.join("")}</${tag}>`);
      continue;
    }

    // Paragraph
    const pBuf = [trimmed];
    i++;
    while (
      i < lines.length &&
      lines[i].trim() !== "" &&
      !lines[i].trim().startsWith("#") &&
      !lines[i].trim().startsWith("```") &&
      !lines[i].trim().startsWith("$$") &&
      !lines[i].trim().startsWith(">") &&
      !/^---+$/.test(lines[i].trim()) &&
      !lines[i].match(/^(\s*)([-*]|\d+\.)\s+/) &&
      !(
        lines[i].trim().includes("|") &&
        i + 1 < lines.length &&
        /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$/.test(lines[i + 1])
      )
    ) {
      pBuf.push(lines[i].trim());
      i++;
    }
    htmlParts.push(`<p class="qp-guide-p">${renderInline(pBuf.join(" "))}</p>`);
  }

  const html = htmlParts.join("\n");
  const plainText = unescapeHtml(html.replace(/<[^>]+>/g, " "))
    .replace(/\s+/g, " ")
    .trim();

  return { title: chapterTitle, toc, html, plainText };
}

export function compileGuideDocs() {
  if (!fs.existsSync(GUIDE_SRC_DIR)) {
    return;
  }
  fs.mkdirSync(PUBLIC_DIR, { recursive: true });
  const chapters = [];
  for (const item of CHAPTER_ORDER) {
    const filePath = path.join(GUIDE_SRC_DIR, item.file);
    if (!fs.existsSync(filePath)) continue;
    const rawMd = fs.readFileSync(filePath, "utf8");
    const compiled = compileMarkdownChapter(rawMd, item.shortTitle);
    chapters.push({
      slug: item.slug,
      shortTitle: item.shortTitle,
      title: compiled.title,
      toc: compiled.toc,
      html: compiled.html,
      plainText: compiled.plainText,
    });
  }

  const outPath = path.join(PUBLIC_DIR, "guide-bundle.json");
  fs.writeFileSync(
    outPath,
    JSON.stringify({ chapters }, null, 0),
    "utf8"
  );
  return chapters.length;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const count = compileGuideDocs();
  console.log(`Compiled ${count ?? 0} guide chapters into public/guide-bundle.json`);
}
