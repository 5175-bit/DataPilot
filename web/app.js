const state = {
  token: localStorage.getItem("datapilot_token") || "",
  user: null,
  currentSessionId: null,
  isStreaming: false,
  dictInitialized: false,
  /** 每次登出自增；流式回调据此丢弃已失效会话的残余事件 */
  streamGeneration: 0,
  /** 用户是否停留在对话底部（决定流式输出时是否自动跟随滚动） */
  stickToBottom: true,
};

async function api(path, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (state.token) headers["Authorization"] = `Bearer ${state.token}`;
  const resp = await fetch(path, { ...options, headers });
  if (resp.status === 401) {
    logout();
    throw new Error("登录已失效，请重新登录");
  }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
  return data;
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function toast(message, type = "info", timeout = 3600) {
  let host = document.getElementById("toast-host");
  if (!host) {
    host = document.createElement("div");
    host.id = "toast-host";
    host.className = "toast-host";
    host.setAttribute("role", "status");
    host.setAttribute("aria-live", "polite");
    document.body.appendChild(host);
  }
  const el = document.createElement("div");
  el.className = `toast toast-${type}`;
  el.textContent = message;
  host.appendChild(el);
  requestAnimationFrame(() => el.classList.add("show"));
  setTimeout(() => {
    el.classList.remove("show");
    setTimeout(() => el.remove(), 260);
  }, timeout);
}

/** 包装次要数据加载：失败只提示，不中断主流程、不产生未处理的 Promise 拒绝 */
async function safeLoad(fn, label) {
  try {
    return await fn();
  } catch (err) {
    if (state.token) toast(`${label}加载失败：${err.message}`, "error");
    return null;
  }
}

/** 后端时间为 UTC（SQLite 读回时丢失时区后缀），统一按 UTC 解析 */
function parseServerTime(iso) {
  if (!iso) return null;
  const s = String(iso);
  const d = new Date(/(Z|[+-]\d\d:?\d\d)$/.test(s) ? s : `${s}Z`);
  return Number.isNaN(d.getTime()) ? null : d;
}

function formatRelativeTime(iso) {
  const d = parseServerTime(iso);
  if (!d) return "";
  const diff = (Date.now() - d.getTime()) / 1000;
  if (diff < 45) return "刚刚";
  if (diff < 3600) return `${Math.round(diff / 60)} 分钟前`;
  if (diff < 86400) return `${Math.round(diff / 3600)} 小时前`;
  if (diff < 86400 * 7) return `${Math.round(diff / 86400)} 天前`;
  return d.toLocaleDateString("zh-CN", { month: "2-digit", day: "2-digit" });
}

function formatFullTime(iso) {
  const d = parseServerTime(iso);
  return d ? d.toLocaleString("zh-CN", { hour12: false }) : "";
}

function formatMs(ms) {
  const n = Number(ms);
  if (!Number.isFinite(n)) return "—";
  return n >= 1000 ? `${(n / 1000).toFixed(n >= 10000 ? 1 : 2)} s` : `${Math.round(n)} ms`;
}

async function copyText(text, okMsg = "已复制到剪贴板") {
  try {
    await navigator.clipboard.writeText(text);
    toast(okMsg, "success", 1800);
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    toast(ok ? okMsg : "复制失败，请手动选择文本", ok ? "success" : "error", 1800);
  }
}

function setButtonBusy(btn, busy, busyText) {
  if (!btn) return;
  if (busy) {
    if (!btn.dataset.origHtml) btn.dataset.origHtml = btn.innerHTML;
    btn.disabled = true;
    btn.classList.add("is-busy");
    btn.innerHTML = `<span class="spinner" aria-hidden="true"></span><span>${esc(busyText || "处理中…")}</span>`;
  } else {
    btn.disabled = false;
    btn.classList.remove("is-busy");
    if (btn.dataset.origHtml) {
      btn.innerHTML = btn.dataset.origHtml;
      delete btn.dataset.origHtml;
    }
  }
}

function skeletonCards(n, cls = "kpi-card") {
  return Array.from({ length: n }, () => `<div class="${cls} skeleton-card"><div class="skeleton skeleton-line short"></div><div class="skeleton skeleton-line tall"></div></div>`).join("");
}

function formatInline(text) {
  const codeTokens = [];
  const withPlaceholders = String(text ?? "").replace(/`([^`]+)`/g, (_m, code) => {
    const idx = codeTokens.length;
    codeTokens.push(`<code>${esc(code)}</code>`);
    return `\x00CODE${idx}\x00`;
  });

  let html = esc(withPlaceholders)
    .replace(/\*\*\*([^*]+)\*\*\*/g, "<strong><em>$1</em></strong>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^\w*])\*([^\s*](?:[^*]*?[^\s*])?)\*(?=[^\w*]|$)/g, "$1<em>$2</em>")
    .replace(/\[((?:MET-\d+(?:\s*[,，、]\s*)?)+)\]/g, (_m, group) =>
      group
        .split(/[,，、]/)
        .map((id) => `<span class="cite-badge inline-cite">[${id.trim()}]</span>`)
        .join(" ")
    );

  return html.replace(/\x00CODE(\d+)\x00/g, (_m, idx) => codeTokens[Number(idx)] || "");
}

function splitTableCells(line) {
  let s = line.trim();
  if (s.startsWith("|")) s = s.slice(1);
  if (s.endsWith("|") && !s.endsWith("\\|")) s = s.slice(0, -1);
  const cells = [];
  let cur = "";
  for (let i = 0; i < s.length; i++) {
    if (s[i] === "\\" && s[i + 1] === "|") {
      cur += "|";
      i++;
    } else if (s[i] === "|") {
      cells.push(cur.trim());
      cur = "";
    } else {
      cur += s[i];
    }
  }
  cells.push(cur.trim());
  return cells;
}

function isTableSepLine(line) {
  const t = (line || "").trim();
  if (!t.includes("-") || !t.includes("|")) return false;
  return /^\|?\s*:?-{2,}:?(?:\s*\|\s*:?-{2,}:?)+\s*\|?$/.test(t);
}

function isPotentialTableRow(line) {
  const t = (line || "").trim();
  if (!t || t.startsWith(">") || t.startsWith("```") || isTableSepLine(t)) return false;
  const pipeCount = (t.replace(/\\\|/g, "").match(/\|/g) || []).length;
  return (t.startsWith("|") && pipeCount >= 2) || pipeCount >= 2;
}

function isNumericCellText(rawCell) {
  const cleaned = String(rawCell ?? "")
    .replace(/\*\*/g, "")
    .replace(/`/g, "")
    .replace(/^(?:R\$|\$|¥|￥)/i, "")
    .replace(/[%‰,，\s]/g, "")
    .trim();
  if (!cleaned || cleaned === "-" || cleaned === "—") return true;
  return /^[+-]?\d+(?:\.\d+)?(?:e[+-]?\d+)?$/i.test(cleaned);
}

function renderMarkdownTable(headers, aligns, rows) {
  const colCount = headers.length;
  const autoAligns = headers.map((_h, colIdx) => {
    if (aligns[colIdx]) return aligns[colIdx];
    if (!rows.length) return "left";
    const hasNumber = rows.some((r) => {
      const v = (r[colIdx] || "").trim();
      return v && v !== "-" && v !== "—" && /\d/.test(v);
    });
    const allNumeric =
      colIdx > 0 &&
      hasNumber &&
      rows.every((r) => isNumericCellText(r[colIdx] || ""));
    return allNumeric ? "right" : "left";
  });

  const thead = `<thead><tr>${headers
    .map((h, idx) => `<th class="align-${autoAligns[idx]}">${formatInline(h)}</th>`)
    .join("")}</tr></thead>`;

  const tbody = rows.length
    ? `<tbody>${rows
        .map(
          (r) =>
            `<tr>${headers
              .map((_h, idx) => `<td class="align-${autoAligns[idx]}">${formatInline(r[idx] ?? "")}</td>`)
              .join("")}</tr>`
        )
        .join("")}</tbody>`
    : "";

  return `<div class="md-table-wrap"><table class="md-table">${thead}${tbody}</table></div>`;
}

function matchListLine(line) {
  const m = line.match(/^(\s*)(?:([-*•])|(\d+)[.)])\s+(.+)$/);
  if (!m) return null;
  return {
    indent: m[1].replace(/\t/g, "  ").length,
    type: m[3] ? "ol" : "ul",
    num: m[3] ? Number(m[3]) : null,
    content: m[4].trim(),
  };
}

function formatAnswer(raw) {
  if (!raw) return "";
  const lines = String(raw).replace(/\r\n/g, "\n").split("\n");
  const out = [];
  let i = 0;

  const nextNonEmptyIdx = (from) => {
    let k = from;
    while (k < lines.length && !lines[k].trim()) k++;
    return k;
  };

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) {
      i++;
      continue;
    }

    const fenceMatch = trimmed.match(/^```([\w-]*)\s*$/);
    if (fenceMatch) {
      const lang = (fenceMatch[1] || "code").toUpperCase();
      const codeLines = [];
      i++;
      while (i < lines.length && !/^```\s*$/.test(lines[i].trim())) {
        codeLines.push(lines[i]);
        i++;
      }
      if (i < lines.length) i++;
      out.push(
        `<div class="md-code-wrap"><div class="md-code-head"><span>${esc(lang)}</span><button type="button" class="code-copy-btn" data-copy-code>复制</button></div><pre class="md-code-pre"><code>${esc(
          codeLines.join("\n")
        )}</code></pre></div>`
      );
      continue;
    }

    if (/^(?:---+|\*\*\*+|___+)$/.test(trimmed)) {
      out.push(`<hr class="md-hr" />`);
      i++;
      continue;
    }

    // 流式表格可能包含空行或尚未接收完整的表头。
    if (isPotentialTableRow(trimmed)) {
      const sepIdx = nextNonEmptyIdx(i + 1);
      if (sepIdx < lines.length && sepIdx - i <= 2 && isTableSepLine(lines[sepIdx])) {
        const headers = splitTableCells(trimmed);
        const sepCells = splitTableCells(lines[sepIdx]);
        const aligns = headers.map((_h, idx) => {
          const s = (sepCells[idx] || "").trim();
          if (s.startsWith(":") && s.endsWith(":")) return "center";
          if (s.endsWith(":")) return "right";
          if (s.startsWith(":")) return "left";
          return "";
        });

        const rows = [];
        i = sepIdx + 1;
        while (i < lines.length) {
          const cur = lines[i].trim();
          if (!cur) {
            const peek = i + 1 < lines.length ? lines[i + 1].trim() : "";
            if (peek && (isPotentialTableRow(peek) || isTableSepLine(peek))) {
              i++;
              continue;
            }
            break;
          }
          if (isTableSepLine(cur)) {
            i++;
            continue;
          }
          if (isPotentialTableRow(cur)) {
            rows.push(splitTableCells(cur));
            i++;
            continue;
          }
          break;
        }
        out.push(renderMarkdownTable(headers, aligns, rows));
        continue;
      }

      // 先预览表头，等待后续行。
      if (i === lines.length - 1 && trimmed.startsWith("|") && (trimmed.match(/\|/g) || []).length >= 3) {
        const headers = splitTableCells(trimmed);
        out.push(renderMarkdownTable(headers, headers.map(() => ""), []));
        i++;
        continue;
      }
    }

    // 流式输出末尾单独出现的表格分隔行暂不裸露渲染
    if (i === lines.length - 1 && isTableSepLine(trimmed)) {
      i++;
      continue;
    }

    const headingMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (headingMatch) {
      const level = headingMatch[1].length;
      if (level <= 2) out.push(`<h3 class="md-h2">${formatInline(headingMatch[2])}</h3>`);
      else if (level === 3) out.push(`<h3 class="md-h3">${formatInline(headingMatch[2])}</h3>`);
      else out.push(`<h4 class="md-h4">${formatInline(headingMatch[2])}</h4>`);
      i++;
      continue;
    }

    if (trimmed.startsWith(">")) {
      const quoteLines = [];
      while (i < lines.length && lines[i].trim().startsWith(">")) {
        quoteLines.push(lines[i].trim().replace(/^>\s?/, ""));
        i++;
      }
      out.push(
        `<blockquote class="md-blockquote">${quoteLines
          .filter(Boolean)
          .map((q) => `<p>${formatInline(q)}</p>`)
          .join("")}</blockquote>`
      );
      continue;
    }

    // 保留列表的起始编号和嵌套层级。
    const firstItem = matchListLine(line);
    if (firstItem) {
      const rootType = firstItem.type;
      const startAttr = rootType === "ol" && firstItem.num && firstItem.num > 1 ? ` start="${firstItem.num}"` : "";
      const items = [];

      while (i < lines.length) {
        const curLine = lines[i];
        if (!curLine.trim()) {
          const peekIdx = nextNonEmptyIdx(i + 1);
          const peekItem = peekIdx < lines.length && peekIdx - i <= 2 ? matchListLine(lines[peekIdx]) : null;
          if (peekItem && (peekItem.indent >= 2 || peekItem.type === rootType)) {
            i = peekIdx;
            continue;
          }
          break;
        }
        const parsed = matchListLine(curLine);
        if (!parsed) break;
        if (parsed.indent < 2 && parsed.type !== rootType && items.length > 0) break;

        if (parsed.indent >= 2 && items.length > 0) {
          items[items.length - 1].children.push(parsed);
        } else {
          items.push({ ...parsed, children: [] });
        }
        i++;
      }

      const listHtml = items
        .map((it) => {
          let subHtml = "";
          if (it.children.length) {
            const subTag = it.children[0].type;
            subHtml = `<${subTag} class="md-sublist">${it.children
              .map((c) => `<li>${formatInline(c.content)}</li>`)
              .join("")}</${subTag}>`;
          }
          return `<li><div class="md-li-body">${formatInline(it.content)}</div>${subHtml}</li>`;
        })
        .join("");

      out.push(`<${rootType} class="md-list md-${rootType}"${startAttr}>${listHtml}</${rootType}>`);
      continue;
    }

    out.push(`<p>${formatInline(trimmed)}</p>`);
    i++;
  }

  return out.join("");
}

function setSysBadgeText(text) {
  const el = document.querySelector("#sys-badge .status-text");
  if (el) el.textContent = text;
  else document.getElementById("sys-badge").textContent = text;
}

const TAB_NAMES = ["chat", "sql", "dict", "approvals", "traces"];

function switchTab(tabName, { updateHash = true } = {}) {
  if (!TAB_NAMES.includes(tabName)) tabName = "chat";
  document.querySelectorAll(".tab").forEach((t) => {
    const active = t.dataset.tab === tabName;
    t.classList.toggle("active", active);
    t.setAttribute("aria-selected", active ? "true" : "false");
    t.tabIndex = active ? 0 : -1;
  });
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tabName}`));
  if (updateHash && location.hash !== `#${tabName}`) history.replaceState(null, "", `#${tabName}`);
  if (!state.token) return;
  if (tabName === "sql") safeLoad(loadSchemaKPIs, "数仓概览");
  if (tabName === "approvals") safeLoad(loadApprovals, "审批列表");
  if (tabName === "traces") safeLoad(loadTraces, "观测日志");
  if (tabName === "dict" && !state.dictInitialized) {
    state.dictInitialized = true;
    document.getElementById("dict-form").requestSubmit();
  }
  if (tabName === "chat") requestAnimationFrame(() => document.getElementById("chat-input")?.focus({ preventScroll: true }));
}
window.switchTab = switchTab;

/** 退出 / 切换角色时彻底清空上一位用户的界面数据，避免下一个角色看到残留会话 */
function resetWorkspaceUI() {
  document.getElementById("chat-messages").innerHTML = "";
  document.getElementById("session-list").innerHTML = "";
  document.getElementById("sql-output").innerHTML = "";
  document.getElementById("dict-results").innerHTML = "";
  document.getElementById("approvals-container").innerHTML = "";
  document.getElementById("traces-tbody").innerHTML = "";
  document.getElementById("trace-summary").innerHTML = "";
  document.getElementById("kpi-strip").innerHTML = "";
  document.getElementById("schema-tree").innerHTML = "";
  document.getElementById("chat-input").value = "";
  autoGrowChatInput();
  const badge = document.getElementById("badge-pending-approvals");
  if (badge) badge.classList.add("hidden");
  updateJumpButton(false);
}

function logout() {
  state.token = "";
  state.user = null;
  state.currentSessionId = null;
  state.dictInitialized = false;
  state.streamGeneration += 1;
  localStorage.removeItem("datapilot_token");
  resetWorkspaceUI();
  switchTab("chat", { updateHash: false });
  history.replaceState(null, "", location.pathname);
  document.getElementById("login-view").classList.remove("hidden");
  document.getElementById("main-view").classList.add("hidden");
  document.getElementById("user-badge").classList.add("hidden");
  document.getElementById("btn-logout").classList.add("hidden");
  setSysBadgeText("未登录");
}

function renderEmptyHero() {
  return `
    <div class="empty-hero">
      <div class="empty-hero-icon">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M2 12h4l3-9 5 18 3-9h5"/></svg>
      </div>
      <h3>欢迎来到 DataPilot 假设驱动分析台</h3>
      <p>输入经营问题或点击下方典型案例，实时观看 Agent 提出竞争假设、执行只读 SQL + 双样本 t 检验，并在证据充足时自动下钻定位根因。</p>
      <div class="starter-grid">
        <button type="button" class="starter-card" data-q="最近平台不少订单给了1~2星差评，帮我通过多假设检验排查核心原因，并下钻定位最严重的州">
          <span class="starter-tag st-teal">多假设归因</span>
          <strong>差评激增根因破案</strong>
          <span>H1/H2 竞争检验 + H3 自动下钻重灾区州</span>
        </button>
        <button type="button" class="starter-card" data-q="分别分析商品价格、物流延迟和支付方式与差评的关系，能独立执行的分析并行查询，再汇总证据">
          <span class="starter-tag st-indigo">LangGraph 并行扇出</span>
          <strong>三路独立并行诊断</strong>
          <span>Send 多分支并发执行、单路超时重试与证据复核</span>
        </button>
        <button type="button" class="starter-card" data-q="分析一下订单取消率偏高是否与高运费负担占比(>25%)显著相关？">
          <span class="starter-tag st-blue">统计显著性</span>
          <strong>取消率 vs 运费负担</strong>
          <span>自动分组计算 Welch t 检验与 Cohen's d 效应量</span>
        </button>
        <button type="button" class="starter-card" data-q="请帮我导出所有1~2星差评订单的客户唯一标识与邮编底层明细CSV用于回访">
          <span class="starter-tag st-amber">安全治理 HITL</span>
          <strong>申请敏感明细导出</strong>
          <span>触发 PII 防线与 manager 审批挂起恢复流程</span>
        </button>
      </div>
    </div>`;
}

function askQuestion(q) {
  if (!q) return;
  if (state.isStreaming) {
    toast("当前分析仍在进行中，请稍候再发起新的问题", "warn");
    return;
  }
  const input = document.getElementById("chat-input");
  input.value = q;
  autoGrowChatInput();
  document.getElementById("chat-form").requestSubmit();
}

// 对话区滚动跟随
function isNearBottom(box, threshold = 80) {
  return box.scrollHeight - box.scrollTop - box.clientHeight < threshold;
}

function scrollChatToBottom(force = false) {
  const box = document.getElementById("chat-messages");
  if (!box) return;
  if (force) state.stickToBottom = true;
  if (state.stickToBottom) box.scrollTop = box.scrollHeight;
  updateJumpButton(!state.stickToBottom && state.isStreaming);
}

function updateJumpButton(show) {
  const btn = document.getElementById("btn-jump-latest");
  if (btn) btn.classList.toggle("visible", Boolean(show));
}

// 自适应高度的提问输入框
function autoGrowChatInput() {
  const el = document.getElementById("chat-input");
  if (!el || el.tagName !== "TEXTAREA") return;
  el.style.height = "auto";
  el.style.height = `${Math.min(el.scrollHeight, 160)}px`;
}

function formatPValue(p) {
  if (p == null || p === "") return "";
  const n = Number(p);
  if (!Number.isFinite(n)) return "";
  return n < 0.0001 && n > 0 ? n.toExponential(2) : n.toFixed(4);
}

function renderHypCard(h) {
  const isRefuted = h.verdict === "refuted";
  const isInconclusive = h.verdict === "inconclusive";
  const cls = isRefuted ? "refuted" : isInconclusive ? "inconclusive" : "";
  const badge = isRefuted
    ? `<span class="pill pill-rose">与假设不符</span>`
    : isInconclusive
      ? `<span class="pill pill-amber">证据不足</span>`
      : `<span class="pill pill-teal">数据支持</span>`;
  const pTxt = formatPValue(h.p_value);
  const pBadge = pTxt ? `<span class="hyp-pval">p = ${esc(pTxt)}</span>` : "";
  const hasEvidencePanel = h.evidence_id || h.sql_used;
  const evTitle = h.evidence_id ? `证据溯源 · ${esc(h.evidence_id)}` : "查看检验 SQL";
  return `
    <div class="hyp-card ${cls}">
      <div class="hyp-head">
        <div class="hyp-title"><span class="hyp-code">${esc(h.code)}</span>${formatInline(h.statement)}</div>
        <div class="hyp-badges">${pBadge}${badge}</div>
      </div>
      <div class="hyp-effect">${formatInline(h.effect_summary)}</div>
      ${
        hasEvidencePanel
          ? `<details class="hyp-evidence"><summary>${evTitle}</summary>${
              h.sql_used
                ? `<div class="hyp-sql-wrap"><div class="hyp-sql-actions"><button type="button" class="code-copy-btn" data-copy-code>复制 SQL</button><button type="button" class="code-copy-btn" data-open-sql>在 SQL 实验室运行</button></div><pre class="hyp-sql">${esc(h.sql_used)}</pre></div>`
                : `<div class="hyp-sql-empty">已关联工具执行记录 ${esc(h.evidence_id || "")}</div>`
            }</details>`
          : ""
      }
    </div>`;
}

function formatChartNumber(val, chart) {
  const isPct = /%|占比|率/.test(String(chart.title || "")) || /pct|rate|share/i.test(String(chart.y || ""));
  if (isPct) return `${val.toFixed(1)}%`;
  if (Number.isInteger(val)) return val.toLocaleString();
  if (Math.abs(val) >= 1000) return val.toLocaleString(undefined, { minimumFractionDigits: 1, maximumFractionDigits: 1 });
  return Number(val.toFixed(2)).toString();
}

function renderChart(chart) {
  if (!chart || !chart.rows || !chart.rows.length) return "";
  const maxVal = Math.max(...chart.rows.map((r) => Math.abs(Number(r[chart.y] || 0))), 1);
  const bars = chart.rows
    .map((r) => {
      const val = Number(r[chart.y] || 0);
      const pct = Math.min(100, Math.round((Math.abs(val) / maxVal) * 100));
      return `
        <div class="bar-row">
          <div class="bar-label" title="${esc(r[chart.x])}">${esc(r[chart.x])}</div>
          <div class="bar-track"><div class="bar-fill" style="width:${pct}%"></div></div>
          <div class="bar-val">${esc(formatChartNumber(val, chart))}</div>
        </div>`;
    })
    .join("");
  return `
    <div class="chart-box">
      <div class="chart-title">
        <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/></svg>
        ${esc(chart.title)}
      </div>
      ${bars}
    </div>`;
}

async function initAfterLogin() {
  // 仅身份校验失败才视为登录失败；其余数据加载各自容错，不会把用户踢回登录页
  state.user = await api("/api/auth/me");
  const sys = await api("/api/system").catch(() => null);
  document.getElementById("login-view").classList.add("hidden");
  document.getElementById("main-view").classList.remove("hidden");
  document.getElementById("user-badge").classList.remove("hidden");
  document.getElementById("btn-logout").classList.remove("hidden");
  document.getElementById("user-badge").textContent = `${state.user.display_name} · ${state.user.role}`;
  if (sys) {
    const modeTxt = sys.llm_real_api_ready ? `云端 LLM: ${sys.llm_model}` : `离线模拟模式 (配 .env 切真 API)`;
    setSysBadgeText(`${modeTxt} · SQL上限 ${sys.sql_max_rows}行`);
  } else {
    setSysBadgeText("系统状态未知");
  }
  const chatBox = document.getElementById("chat-messages");
  if (!state.currentSessionId && chatBox && !chatBox.children.length) {
    chatBox.innerHTML = renderEmptyHero();
  }
  document.getElementById("session-list").innerHTML = `<div class="skeleton skeleton-line"></div><div class="skeleton skeleton-line"></div><div class="skeleton skeleton-line"></div>`;
  const initialTab = location.hash.replace("#", "");
  switchTab(TAB_NAMES.includes(initialTab) ? initialTab : "chat");
  // 审批列表始终预加载：用于标签页上的待审批角标；数仓/日志在切换到对应标签时再懒加载
  await Promise.all([
    safeLoad(loadSessions, "诊断历史"),
    initialTab === "approvals" ? null : safeLoad(loadApprovals, "审批列表"),
  ]);
}

document.querySelectorAll(".quick-btn").forEach((b) => {
  b.addEventListener("click", () => {
    document.getElementById("login-username").value = b.dataset.user;
    document.getElementById("login-password").value = b.dataset.pass;
    document.getElementById("login-form").requestSubmit();
  });
});

document.getElementById("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const errEl = document.getElementById("login-error");
  const submitBtn = e.target.querySelector('button[type="submit"]');
  if (submitBtn?.disabled) return;
  errEl.classList.add("hidden");
  setButtonBusy(submitBtn, true, "正在登录…");
  document.querySelectorAll(".quick-btn").forEach((b) => (b.disabled = true));
  try {
    const res = await api("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({
        username: document.getElementById("login-username").value.trim(),
        password: document.getElementById("login-password").value,
      }),
    });
    state.token = res.access_token;
    localStorage.setItem("datapilot_token", state.token);
    document.getElementById("login-password").value = "";
    await initAfterLogin();
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove("hidden");
  } finally {
    setButtonBusy(submitBtn, false);
    document.querySelectorAll(".quick-btn").forEach((b) => (b.disabled = false));
  }
});

document.getElementById("btn-logout").addEventListener("click", () => {
  if (state.isStreaming && !confirm("当前分析仍在进行，确定要退出并切换角色吗？")) return;
  logout();
});

document.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => switchTab(tab.dataset.tab));
});

document.querySelector(".tabs").addEventListener("keydown", (e) => {
  const keys = ["ArrowLeft", "ArrowRight", "Home", "End"];
  if (!keys.includes(e.key)) return;
  e.preventDefault();
  const tabs = [...document.querySelectorAll(".tab")];
  const cur = tabs.findIndex((t) => t.classList.contains("active"));
  let next = cur;
  if (e.key === "ArrowLeft") next = (cur - 1 + tabs.length) % tabs.length;
  if (e.key === "ArrowRight") next = (cur + 1) % tabs.length;
  if (e.key === "Home") next = 0;
  if (e.key === "End") next = tabs.length - 1;
  switchTab(tabs[next].dataset.tab);
  tabs[next].focus();
});

window.addEventListener("hashchange", () => {
  if (!state.token) return;
  const name = location.hash.replace("#", "");
  if (TAB_NAMES.includes(name)) switchTab(name, { updateHash: false });
});

// 会话与 SSE 流式假设探索
const SESSION_STATUS_LABELS = {
  active: "就绪",
  waiting_approval: "等待审批",
};

const TRACE_STATUS_LABELS = {
  ok: "完成",
  waiting_approval: "等待审批",
  partial_evidence: "部分证据",
  insufficient_evidence: "证据不足",
  max_steps_reached: "达步数上限",
  blocked: "安全拦截",
  tool_error: "工具错误",
  model_error: "模型异常",
  summary_error: "汇总异常",
  runtime_error: "运行异常",
  resume_error: "恢复失败",
};

function formatTraceStatus(status) {
  return TRACE_STATUS_LABELS[status] ? `${TRACE_STATUS_LABELS[status]} (${status})` : String(status || "");
}

function toolLabel(entry) {
  if (!entry.branch_id) return entry.tool;
  return `${entry.branch_id} ${entry.title} · 第 ${entry.batch} 批 · 尝试 ${entry.attempt} · ${entry.tool}`;
}

function summarizeToolArgs(args) {
  if (!args || typeof args !== "object") return "";
  const parts = [];
  if (args.purpose) parts.push(`目的: ${args.purpose}`);
  if (args.query) parts.push(`检索: "${args.query}"`);
  if (args.code && args.statement) parts.push(`${args.code}: ${args.statement}`);
  if (args.mode) parts.push(`模式: ${args.mode}`);
  if (args.group_col && args.value_col) parts.push(`${args.group_col} → ${args.value_col}`);
  else if (args.col_x && args.col_y) parts.push(`${args.col_x} × ${args.col_y}`);
  else if (args.value_col) parts.push(`列: ${args.value_col}`);
  if (Array.isArray(args.tasks)) parts.push(`并行任务: ${args.tasks.map((t) => t.title || t.branch_id).join(" / ")}`);
  const sql = args.sql || args.sql_query;
  if (sql) parts.push(`SQL: ${String(sql).replace(/\s+/g, " ").slice(0, 140)}${String(sql).length > 140 ? "…" : ""}`);
  if (!parts.length) {
    const raw = JSON.stringify(args);
    return raw === "{}" ? "无参数" : raw.slice(0, 180);
  }
  return parts.join(" ｜ ");
}

function summarizeToolResult(res) {
  if (!res || typeof res !== "object") return String(res ?? "");
  const parts = [];
  if (res.evidence_id) parts.push(`[${res.evidence_id}]`);
  if (res.error) parts.push(res.error);
  else if (res.conclusion) parts.push(res.conclusion);
  else if (res.message) parts.push(res.message);
  else if (res.hypothesis) parts.push(`已记录 ${res.hypothesis.code} (${res.hypothesis.verdict})`);
  else if (Array.isArray(res.hits)) parts.push(`召回 ${res.hits.length} 条口径: ${res.hits.map((h) => h.id).join(", ") || "无"}`);
  else if (Array.isArray(res.tables)) parts.push(`加载 ${res.tables.length} 张业务表结构`);
  else if (res.row_count != null) {
    const cols = Array.isArray(res.columns) && res.columns.length ? `（列: ${res.columns.slice(0, 5).join(", ")}）` : "";
    parts.push(`返回 ${res.row_count} 行${cols}`);
  } else if (res.valid_count != null) {
    parts.push(`样本 ${res.valid_count}，中位数 ${res.median}，IQR 异常值 ${res.outlier_count ?? 0} 个`);
  }
  if (!parts.length) return JSON.stringify(res).slice(0, 220);
  return parts.join(" · ");
}

function renderToolResultStep(entry) {
  const res = entry.result || {};
  const ok = entry.ok !== undefined ? entry.ok : res.ok !== false;
  const lackEvidence = ok && res.has_evidence === false;
  const willRetry = !ok && Boolean(entry.will_retry);
  const badgeCls = ok ? (lackEvidence ? "sb-warn" : "sb-ok") : willRetry ? "sb-warn" : "sb-blocked";
  const label = ok ? (lackEvidence ? "缺少证据" : "OK") : willRetry ? "重试中" : res.blocked_by_ast_guard ? "BLOCKED" : "FAILED";
  const duration = entry.duration_ms != null ? ` <span class="step-dur">${entry.duration_ms}ms</span>` : "";
  return `<div class="step-item"><span class="step-badge ${badgeCls}">${label}</span><div class="step-body"><b>${esc(
    toolLabel(entry)
  )}</b>${duration}<span class="step-sep">→</span><span>${esc(summarizeToolResult(res))}</span></div></div>`;
}

async function loadSessions() {
  const list = await api("/api/sessions");
  const box = document.getElementById("session-list");
  box.innerHTML = list.length
    ? list
        .map((s) => {
          const isWaiting = s.status === "waiting_approval";
          const statusTxt = s.can_resume && !isWaiting ? "分析可继续" : SESSION_STATUS_LABELS[s.status] || s.status;
          const rel = formatRelativeTime(s.updated_at);
          return `
            <div class="session-item ${s.id === state.currentSessionId ? "active" : ""}" data-id="${esc(s.id)}" role="button" tabindex="0">
              <div class="session-title" title="${esc(s.title)}">${esc(s.title)}</div>
              <div class="session-meta">
                <span class="status-mini-dot ${isWaiting || s.can_resume ? "waiting" : ""}"></span>
                <span>${esc(statusTxt)}${isWaiting && s.can_resume ? " · 分析可继续" : ""}</span>
                ${rel ? `<span class="session-time" title="${esc(formatFullTime(s.updated_at))}">${esc(rel)}</span>` : ""}
              </div>
            </div>`;
        })
        .join("")
    : `<div class="session-empty">
         <div>暂无历史诊断</div>
         <span>发起第一次分析后，会话会自动保存在这里</span>
       </div>`;
}

function handleSessionActivate(e) {
  const item = e.target.closest(".session-item");
  if (!item) return;
  if (e.type === "keydown" && e.key !== "Enter" && e.key !== " ") return;
  e.preventDefault();
  if (state.isStreaming) {
    toast("分析进行中，完成后再切换会话", "warn");
    return;
  }
  if (item.dataset.id === state.currentSessionId) return;
  openSession(item.dataset.id).catch((err) => toast(`会话加载失败：${err.message}`, "error"));
}
document.getElementById("session-list").addEventListener("click", handleSessionActivate);
document.getElementById("session-list").addEventListener("keydown", handleSessionActivate);

const COPY_ICON = `<svg class="icon-sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>`;

function appendMessageActions(msgEl, getText) {
  if (msgEl.querySelector(".msg-actions")) return;
  const bar = document.createElement("div");
  bar.className = "msg-actions";
  bar.innerHTML = `<button type="button" class="msg-action-btn" title="复制回答正文（Markdown）">${COPY_ICON}<span>复制回答</span></button>`;
  bar.querySelector("button").addEventListener("click", () => copyText(getText(), "回答已复制"));
  msgEl.appendChild(bar);
}

async function openSession(sid) {
  state.currentSessionId = sid;
  document.querySelectorAll("#session-list .session-item").forEach((el) => el.classList.toggle("active", el.dataset.id === sid));
  const box = document.getElementById("chat-messages");
  box.innerHTML = `<div class="chat-loading"><span class="spinner"></span><span>正在载入会话…</span></div>`;
  const [data] = await Promise.all([api(`/api/sessions/${sid}`), safeLoad(loadSessions, "诊断历史")]);
  if (state.currentSessionId !== sid) return;
  box.innerHTML = "";
  for (const m of data.messages) {
    const div = document.createElement("div");
    div.className = `msg msg-${m.role === "user" ? "user" : "assistant"}`;
    if (m.role === "user") {
      div.textContent = m.content;
    } else {
      let html = "";
      if (m.tool_calls && m.tool_calls.length) {
        html += `<details class="trace-details"><summary>工具与统计检验记录（${m.tool_calls.length} 步）</summary><div class="steps-wrap">${m.tool_calls
          .map((t) => renderToolResultStep(t))
          .join("")}</div></details>`;
      }
      if (m.hypotheses && m.hypotheses.length) {
        html += `<div class="hyp-grid">${m.hypotheses.map(renderHypCard).join("")}</div>`;
      }
      if (m.chart && m.chart.rows) {
        html += renderChart(m.chart);
      }
      html += `<div class="answer-text">${formatAnswer(m.content)}</div>`;
      if (m.citations && m.citations.length) {
        html += `<div class="citation-row">${m.citations.map((c) => `<span class="cite-badge" title="${esc(c.text)}">[${esc(c.id)}] ${esc(c.title)}</span>`).join("")}</div>`;
      }
      div.innerHTML = html;
      if (m.content && m.content.trim()) appendMessageActions(div, () => m.content);
    }
    box.appendChild(div);
    if (m.resume_thread_id) {
      const banner = document.createElement("div");
      banner.className = "hitl-banner";
      banner.innerHTML = `
        <span>这次分析中断了，可以从已保存的进度继续。</span>
        <button type="button" class="btn btn-sm btn-primary">继续分析</button>`;
      const button = banner.querySelector("button");
      button.addEventListener("click", () => continueQuestion(button, sid, m.resume_thread_id));
      box.appendChild(banner);
    }
  }
  if (!data.messages.length) box.innerHTML = renderEmptyHero();
  scrollChatToBottom(true);
}

async function continueQuestion(button, sid, threadId) {
  if (state.isStreaming) return;
  state.isStreaming = true;
  const sendBtn = document.getElementById("btn-send-chat");
  sendBtn.disabled = true;
  setButtonBusy(button, true, "正在继续分析…");
  try {
    await api(`/api/sessions/${sid}/runs/${threadId}/resume`, { method: "POST" });
    toast("分析已从断点继续完成", "success");
  } catch (err) {
    toast(err.message, "error", 5000);
  } finally {
    state.isStreaming = false;
    sendBtn.disabled = false;
    setButtonBusy(button, false);
    if (state.token) {
      const refresh = state.currentSessionId === sid ? safeLoad(() => openSession(sid), "会话") : safeLoad(loadSessions, "诊断历史");
      await Promise.all([refresh, safeLoad(loadTraces, "观测日志"), safeLoad(loadApprovals, "审批列表")]);
    }
  }
}

document.getElementById("btn-new-session").addEventListener("click", () => {
  if (state.isStreaming) {
    toast("分析进行中，完成后再新建诊断", "warn");
    return;
  }
  state.currentSessionId = null;
  document.getElementById("chat-messages").innerHTML = renderEmptyHero();
  document.querySelectorAll("#session-list .session-item").forEach((el) => el.classList.remove("active"));
  document.getElementById("chat-input").focus();
});

document.querySelectorAll("#tab-chat .prompt-chips .chip").forEach((c) => {
  c.addEventListener("click", () => askQuestion(c.dataset.q));
});

const chatMessagesEl = document.getElementById("chat-messages");
chatMessagesEl.addEventListener("click", (e) => {
  const starter = e.target.closest(".starter-card");
  if (starter) return askQuestion(starter.dataset.q);
  const goto = e.target.closest("[data-goto-tab]");
  if (goto) switchTab(goto.dataset.gotoTab);
});
chatMessagesEl.addEventListener(
  "scroll",
  () => {
    state.stickToBottom = isNearBottom(chatMessagesEl);
    updateJumpButton(!state.stickToBottom && state.isStreaming);
  },
  { passive: true }
);
document.getElementById("btn-jump-latest").addEventListener("click", () => scrollChatToBottom(true));

// 提问输入框：Enter 发送、Shift+Enter 换行；中文输入法组字期间不触发发送
const chatInputEl = document.getElementById("chat-input");
chatInputEl.addEventListener("input", autoGrowChatInput);
chatInputEl.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault();
    document.getElementById("chat-form").requestSubmit();
  }
});

document.getElementById("chat-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (state.isStreaming) return;
  const input = document.getElementById("chat-input");
  const sendBtn = document.getElementById("btn-send-chat");
  const message = input.value.trim();
  if (!message) return;
  input.value = "";
  autoGrowChatInput();
  const generation = state.streamGeneration;

  const box = document.getElementById("chat-messages");
  const hero = box.querySelector(".empty-hero, .empty-hint");
  if (hero) hero.remove();

  const uDiv = document.createElement("div");
  uDiv.className = "msg msg-user";
  uDiv.textContent = message;
  box.appendChild(uDiv);

  const aDiv = document.createElement("div");
  aDiv.className = "msg msg-assistant";
  aDiv.innerHTML = `
    <div class="msg-streaming-bar">
      <span class="pulse-dot"></span>
      <span>正在自主探索与统计检验...</span>
    </div>
    <details class="trace-details" open>
      <summary>实时自主探索轨迹（SSE）</summary>
      <div class="steps-wrap"></div>
    </details>
    <div class="hyp-grid"></div>
    <div class="hitl-wrap"></div>
    <div class="chart-wrap"></div>
    <div class="answer-text"></div>
    <div class="citation-row"></div>
    <div class="meta-bar"></div>
  `;
  box.appendChild(aDiv);
  scrollChatToBottom(true);

  const streamBar = aDiv.querySelector(".msg-streaming-bar");
  const stepsWrap = aDiv.querySelector(".steps-wrap");
  const hypWrap = aDiv.querySelector(".hyp-grid");
  const hitlWrap = aDiv.querySelector(".hitl-wrap");
  const chartWrap = aDiv.querySelector(".chart-wrap");
  const answerEl = aDiv.querySelector(".answer-text");
  const citeEl = aDiv.querySelector(".citation-row");
  const metaEl = aDiv.querySelector(".meta-bar");

  let rawAnswer = "";
  let receivedDone = false;
  let renderScheduled = false;
  const streamLabel = streamBar?.querySelector("span:last-child");
  const setStreamLabel = (txt) => {
    if (streamLabel && txt) streamLabel.textContent = String(txt).length > 48 ? `${String(txt).slice(0, 48)}…` : String(txt);
  };
  // 流式 Markdown 渲染按帧合并：避免每个 token 都全量重新解析长文本造成卡顿
  const flushAnswer = () => {
    renderScheduled = false;
    answerEl.innerHTML = formatAnswer(rawAnswer);
    scrollChatToBottom();
  };
  const scheduleAnswerRender = () => {
    if (renderScheduled) return;
    renderScheduled = true;
    requestAnimationFrame(flushAnswer);
  };
  state.isStreaming = true;
  state.stickToBottom = true;
  answerEl.classList.add("streaming");
  if (sendBtn) setButtonBusy(sendBtn, true, "分析中…");

  try {
    const resp = await fetch("/api/chat/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${state.token}` },
      body: JSON.stringify({ message, session_id: state.currentSessionId }),
    });
    if (!resp.ok) {
      const failure = await resp.json().catch(() => ({}));
      throw new Error(failure.detail || `请求失败 (HTTP ${resp.status})`);
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buf = "";

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (generation !== state.streamGeneration) {
        // 用户已登出或切换角色：停止消费旧流，避免向新用户界面写入残留内容
        reader.cancel().catch(() => {});
        break;
      }
      buf += decoder.decode(value, { stream: true });
      const frames = buf.split("\n\n");
      buf = frames.pop() || "";

      for (const frame of frames) {
        let evt = "message";
        let dStr = "";
        for (const line of frame.split("\n")) {
          if (line.startsWith("event:")) evt = line.slice(6).trim();
          if (line.startsWith("data:")) dStr += line.slice(5).trim();
        }
        if (!dStr) continue;
        const d = JSON.parse(dStr);

        if (evt === "session") {
          const isNew = state.currentSessionId !== d.session_id;
          state.currentSessionId = d.session_id;
          if (isNew) safeLoad(loadSessions, "诊断历史");
        } else if (evt === "thought") {
          setStreamLabel(d.message);
          stepsWrap.insertAdjacentHTML(
            "beforeend",
            `<div class="step-item"><span class="step-badge sb-thought">${esc(d.node)}</span><div class="step-body">${esc(d.message)}</div></div>`
          );
        } else if (evt === "tool_call") {
          setStreamLabel(`正在调用 ${toolLabel(d)}…`);
          stepsWrap.insertAdjacentHTML(
            "beforeend",
            `<div class="step-item"><span class="step-badge sb-tool">CALL</span><div class="step-body"><b>${esc(toolLabel(d))}</b><span class="step-sep">·</span><span class="step-args">${esc(summarizeToolArgs(d.arguments))}</span></div></div>`
          );
        } else if (evt === "tool_result") {
          stepsWrap.insertAdjacentHTML("beforeend", renderToolResultStep(d));
        } else if (evt === "hypothesis") {
          hypWrap.insertAdjacentHTML("beforeend", renderHypCard(d));
        } else if (evt === "chart") {
          chartWrap.innerHTML = renderChart(d);
        } else if (evt === "approval_required") {
          hitlWrap.innerHTML = `
            <div class="hitl-banner">
              <div>⏸️ 触发敏感明细导出审批（单号：<code>${esc(d.approval_id)}</code>）—— 状态机已记录检查点暂停，请切换 <code>manager</code> 审批后下载 CSV。</div>
              <button type="button" class="btn btn-sm btn-primary" data-goto-tab="approvals">前往审批中心 →</button>
            </div>`;
        } else if (evt === "citation") {
          citeEl.innerHTML = (d.citations || [])
            .map((c) => `<span class="cite-badge" title="${esc(c.text)}">[${esc(c.id)}] ${esc(c.title)}</span>`)
            .join("");
        } else if (evt === "reset_text") {
          rawAnswer = "";
          answerEl.textContent = "";
        } else if (evt === "error") {
          hitlWrap.innerHTML = `<div class="hitl-banner danger">${esc(d.message)}</div>`;
        } else if (evt === "done") {
          receivedDone = true;
        } else if (evt === "token") {
          if (!rawAnswer) setStreamLabel("正在撰写分析结论…");
          rawAnswer += d.delta;
          scheduleAnswerRender();
        } else if (evt === "trace") {
          const traceDetails = aDiv.querySelector(".trace-details");
          if (traceDetails && d.tool_count === 0 && !stepsWrap.children.length) {
            traceDetails.classList.add("hidden");
          }
          const statusChipCls =
            d.status === "ok"
              ? "meta-chip-ok"
              : d.status === "waiting_approval" || d.status === "partial_evidence" || d.status === "max_steps_reached"
                ? "meta-chip-warn"
                : "meta-chip-err";
          metaEl.innerHTML = `
            <span class="meta-chip ${statusChipCls}">状态: ${esc(TRACE_STATUS_LABELS[d.status] || d.status)}</span>
            <span class="meta-chip">引擎: ${esc(d.engine)}</span>
            <span class="meta-chip">模型: ${esc(d.model)}</span>
            <span class="meta-chip">检验假设: ${d.hypotheses_tested} 个</span>
            <span class="meta-chip">工具调用: ${d.tool_count} 次</span>
            ${d.total_tokens ? `<span class="meta-chip">Tokens: ${Number(d.total_tokens).toLocaleString()}</span>` : ""}
            <span class="meta-chip">TTFT: ${esc(formatMs(d.ttft_ms))}</span>
            <span class="meta-chip">总耗时: ${esc(formatMs(d.latency_ms))}</span>
          `;
        }
        const traceSummary = aDiv.querySelector(".trace-details summary");
        if (traceSummary && stepsWrap.children.length) {
          traceSummary.textContent = `实时自主探索轨迹（SSE · ${stepsWrap.children.length} 步）`;
        }
        scrollChatToBottom();
      }
    }
    if (generation !== state.streamGeneration) return;
    if (rawAnswer) flushAnswer();
    if (!receivedDone) throw new Error("连接提前结束，请检查会话历史与日志。");
  } catch (err) {
    if (generation === state.streamGeneration) {
      hitlWrap.innerHTML = `<div class="hitl-banner danger">请求出错：${esc(err.message)}</div>`;
    }
  } finally {
    if (streamBar) streamBar.remove();
    answerEl.classList.remove("streaming");
    if (generation === state.streamGeneration) {
      if (rawAnswer.trim()) appendMessageActions(aDiv, () => rawAnswer);
      state.isStreaming = false;
      setButtonBusy(sendBtn, false);
      updateJumpButton(false);
      if (state.token) {
        await Promise.all([
          safeLoad(loadSessions, "诊断历史"),
          safeLoad(loadApprovals, "审批列表"),
          safeLoad(loadTraces, "观测日志"),
        ]);
      }
    } else {
      state.isStreaming = false;
      setButtonBusy(sendBtn, false);
      updateJumpButton(false);
    }
  }
});

// SQL 安全实验室
function insertIntoSqlEditor(snippet) {
  const editor = document.getElementById("sql-editor");
  if (!editor || !snippet) return;
  const start = editor.selectionStart ?? editor.value.length;
  const end = editor.selectionEnd ?? editor.value.length;
  const before = editor.value.slice(0, start);
  const after = editor.value.slice(end);
  const padLeft = before && !/[\s,(.]/.test(before.slice(-1)) ? " " : "";
  editor.value = `${before}${padLeft}${snippet}${after}`;
  const pos = start + padLeft.length + snippet.length;
  editor.focus();
  editor.setSelectionRange(pos, pos);
  toast(`已插入 ${snippet}`, "info", 1400);
}

async function loadSchemaKPIs() {
  const strip = document.getElementById("kpi-strip");
  if (strip && !strip.children.length) strip.innerHTML = skeletonCards(5);
  const data = await api("/api/schema");
  const k = data.kpis;
  strip.innerHTML = `
    <div class="kpi-card">
      <div class="kpi-label"><span>有效履约 GMV</span><code>MET-001</code></div>
      <div class="kpi-value">R$${Number(k.valid_gmv).toLocaleString()}</div>
    </div>
    <div class="kpi-card accent-indigo">
      <div class="kpi-label"><span>总订单规模</span><code>Olist 9表</code></div>
      <div class="kpi-value">${Number(k.total_orders).toLocaleString()}</div>
    </div>
    <div class="kpi-card accent-amber">
      <div class="kpi-label"><span>延迟签收率</span><code>MET-004</code></div>
      <div class="kpi-value v-amber">${k.late_rate_pct}%</div>
    </div>
    <div class="kpi-card accent-rose">
      <div class="kpi-label"><span>订单取消率</span><code>MET-006</code></div>
      <div class="kpi-value v-rose">${k.cancel_rate_pct ?? 0}%</div>
    </div>
    <div class="kpi-card accent-blue">
      <div class="kpi-label"><span>整体满意度均分</span><code>MET-003</code></div>
      <div class="kpi-value v-teal">${k.avg_review_score} <span style="font-size:13px;font-weight:600;color:var(--muted);">/ 5.0</span></div>
    </div>
  `;

  const tables = data.tables || [];
  const countEl = document.getElementById("schema-table-count");
  if (countEl) countEl.textContent = `${tables.length} 张表`;
  const treeEl = document.getElementById("schema-tree");
  if (treeEl) {
    treeEl.innerHTML = tables
      .map((t, idx) => {
        const cols = Array.isArray(t.columns)
          ? t.columns.map((c) => (typeof c === "string" ? c : c.name))
          : String(t.cols || "")
              .split(",")
              .map((s) => s.trim())
              .filter(Boolean);
        const rowCnt = t.rows ?? t.row_count;
        const tName = t.table || t.name;
        return `
          <details class="schema-table-item" ${idx === 0 ? "open" : ""}>
            <summary>
              <span>${esc(tName)}</span>
              <span class="muted" style="font-size:11px;">${rowCnt != null ? `${Number(rowCnt).toLocaleString()} 行` : `${cols.length} 列`}</span>
            </summary>
            <div class="schema-cols">
              ${cols
                .map((col) => {
                  const isPii = col.includes("[PII]");
                  const rawName = col.replace(/\s*(\[PII\]|\([^)]*\))/g, "").trim();
                  return `<button type="button" class="schema-col-tag ${isPii ? "is-pii" : ""}" data-insert-col="${esc(rawName)}" title="点击插入字段 ${esc(rawName)}">${esc(col)}</button>`;
                })
                .join("")}
            </div>
          </details>`;
      })
      .join("");
  }
}

document.getElementById("schema-tree")?.addEventListener("click", (e) => {
  const colBtn = e.target.closest("[data-insert-col]");
  if (colBtn) insertIntoSqlEditor(colBtn.dataset.insertCol);
});

document.getElementById("btn-copy-sql")?.addEventListener("click", () => {
  const sql = document.getElementById("sql-editor").value.trim();
  if (!sql) return toast("编辑器为空", "warn");
  copyText(sql, "SQL 已复制");
});

document.getElementById("btn-clear-sql")?.addEventListener("click", () => {
  const editor = document.getElementById("sql-editor");
  editor.value = "";
  editor.focus();
});

document.querySelectorAll(".sql-preset").forEach((b) => {
  b.addEventListener("click", () => {
    document.getElementById("sql-editor").value = b.dataset.sql;
    document.getElementById("btn-run-sql").click();
  });
});

document.getElementById("sql-editor").addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
    e.preventDefault();
    document.getElementById("btn-run-sql").click();
  }
});

document.getElementById("btn-run-sql").addEventListener("click", async () => {
  const runBtn = document.getElementById("btn-run-sql");
  if (runBtn.disabled) return;
  const sql = document.getElementById("sql-editor").value.trim();
  const out = document.getElementById("sql-output");
  if (!sql) return toast("请先输入 SQL 查询语句", "warn");
  setButtonBusy(runBtn, true, "审查执行中…");
  out.innerHTML = `<div class="chat-loading"><span class="spinner"></span><span>正在经 SQLGlot AST 静态审查并执行只读查询…</span></div>`;
  try {
    const res = await api("/api/sql/preview", { method: "POST", body: JSON.stringify({ sql, include_explain: true }) });
    if (!res.allowed) {
      out.innerHTML = `<div class="hitl-banner danger"><div>🛡️ <b>SQLGlot AST 静态防线已拦截：</b>${esc(res.reason)}</div></div>`;
      return;
    }
    if (res.execution_error) {
      out.innerHTML = `<div class="hitl-banner"><div>SQL 执行错误：${esc(res.execution_error)}</div></div>`;
      return;
    }
    const cols = res.columns || [];
    const previewRows = (res.rows || []).slice(0, 30);
    const numCols = new Set(
      cols.filter(
        (c, idx) =>
          idx > 0 &&
          previewRows.length > 0 &&
          previewRows.some((r) => typeof r[c] === "number") &&
          previewRows.every((r) => r[c] == null || typeof r[c] === "number")
      )
    );
    const tableHtml = cols.length
      ? `<div class="table-wrap"><table class="data-table"><thead><tr>${cols
          .map((c) => `<th class="${numCols.has(c) ? "num" : ""}">${esc(c)}</th>`)
          .join("")}</tr></thead><tbody>${previewRows
          .map(
            (r) =>
              `<tr>${cols
                .map((c) => {
                  const v = r[c];
                  if (v === null || v === undefined) return `<td class="${numCols.has(c) ? "num" : ""}"><span class="null-badge">NULL</span></td>`;
                  return `<td class="${numCols.has(c) ? "num" : ""}">${esc(v)}</td>`;
                })
                .join("")}</tr>`
          )
          .join("")}</tbody></table></div>`
      : `<div class="muted">查询返回 0 行</div>`;
    const explainHtml =
      res.explain_plan && res.explain_plan.length
        ? `<div class="muted">🔍 <strong>EXPLAIN QUERY PLAN：</strong><code>${esc(res.explain_plan.join(" | "))}</code></div>`
        : "";
    out.innerHTML = `
      <div class="sql-meta-box">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
          <strong style="color:var(--emerald);font-size:13px;">✅ AST 静态审核通过 · 返回 ${res.row_count ?? res.rows.length} 行${
            (res.row_count ?? res.rows.length) > 30 ? "（展示前 30 行）" : ""
          }</strong>
          <div style="display:flex;align-items:center;gap:6px;">
            ${res.limit_applied ? `<span class="pill pill-teal">已注入安全 LIMIT</span>` : ""}
            <button type="button" class="btn btn-sm" data-copy-text="${esc(res.safe_sql)}">复制安全 SQL</button>
          </div>
        </div>
        <code class="sql-code-preview">${esc(res.safe_sql)}</code>
        ${explainHtml}
      </div>
      ${tableHtml}
    `;
  } catch (err) {
    out.innerHTML = `<div class="hitl-banner danger"><div>请求失败：${esc(err.message)}</div></div>`;
  } finally {
    setButtonBusy(runBtn, false);
  }
});

// 口径字典检索
document.querySelectorAll(".dict-preset").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.getElementById("dict-query").value = btn.dataset.q;
    document.getElementById("dict-form").requestSubmit();
  });
});

document.getElementById("dict-method").addEventListener("change", () => {
  if (document.getElementById("dict-query").value.trim()) {
    document.getElementById("dict-form").requestSubmit();
  }
});

document.getElementById("dict-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const q = document.getElementById("dict-query").value.trim();
  const method = document.getElementById("dict-method").value;
  if (!q) return toast("请输入要检索的指标或业务口径", "warn");
  const submitBtn = e.target.querySelector('button[type="submit"]');
  const resultsEl = document.getElementById("dict-results");
  setButtonBusy(submitBtn, true, "检索中…");
  resultsEl.innerHTML = skeletonCards(4, "dict-card");
  try {
    const res = await api(`/api/dictionary/search?q=${encodeURIComponent(q)}&method=${method}&k=4`);
    resultsEl.innerHTML = res.hits.length
      ? res.hits
          .map((h, i) => {
            const breakdown = Object.entries(h.score_breakdown || {})
              .map(([k, v]) => `<span class="meta-chip">${esc(k)}: <b>${esc(v)}</b></span>`)
              .join("");
            return `
              <div class="dict-card">
                <div class="dict-card-head">
                  <div>
                    <span class="dict-rank">#${i + 1}</span>
                    <code>${esc(h.id)}</code>
                    <strong style="margin-left:6px;font-size:14.5px;">${esc(h.title)}</strong>
                  </div>
                  <span class="pill pill-teal">${esc(h.method)} · ${h.score}</span>
                </div>
                <div class="dict-text">${formatInline(h.text)}</div>
                <div class="score-pills">
                  <span class="pill pill-indigo">领域: ${esc(h.domain)}</span>
                  ${breakdown}
                </div>
              </div>`;
          })
          .join("")
      : `<div class="card muted" style="text-align:center;padding:28px;">未召回相关口径条目，请尝试更换关键词或检索模式。</div>`;
  } catch (err) {
    resultsEl.innerHTML = `<div class="hitl-banner danger"><div>口径检索失败：${esc(err.message)}</div></div>`;
  } finally {
    setButtonBusy(submitBtn, false);
  }
});

// 导出审批中心
async function loadApprovals() {
  const list = await api("/api/approvals");
  const pendingCount = list.filter((a) => a.status === "pending").length;
  const badge = document.getElementById("badge-pending-approvals");
  if (badge) {
    badge.textContent = String(pendingCount);
    badge.classList.toggle("hidden", pendingCount === 0);
  }

  const box = document.getElementById("approvals-container");
  if (!list.length) {
    box.innerHTML = `<div class="card muted" style="text-align:center;padding:32px;">暂无敏感导出申请。可在「假设驱动分析台」点击「申请敏感明细导出」体验 HITL 挂起与审批下载。</div>`;
    return;
  }
  box.innerHTML = list
    .map((a) => {
      const canDecide = state.user && state.user.role === "manager" && a.status === "pending";
      const cls = a.status === "pending" ? "pill-amber" : a.status === "approved" ? "pill-teal" : "pill-rose";
      const statusLabel = a.status === "pending" ? "待审核 Pending" : a.status === "approved" ? "已批准 Approved" : "已驳回 Rejected";
      const retryBtn = a.can_resume
        ? `<button type="button" class="btn btn-sm btn-primary" onclick="resumeAnalysis(this, '${esc(a.id)}')">继续未完成的分析</button>`
        : "";
      const resumeLabel = a.resume_status === "running" ? "正在继续分析"
        : a.can_resume ? "审批决定已保存，可继续分析"
        : ["model_error", "summary_error", "resume_error"].includes(a.resume_status) ? "续跑未完成，已达到重试上限"
        : "";
      const dlBtn =
        a.status === "approved"
          ? `<button type="button" class="btn btn-sm btn-primary" onclick="downloadCsv(this, '${esc(a.id)}')">⬇️ 下载已批准 CSV (${a.row_count}行)</button>`
          : "";
      const relTime = formatRelativeTime(a.created_at);
      return `
        <div class="approval-card">
          <div class="approval-head">
            <div style="display:flex;align-items:center;flex-wrap:wrap;gap:8px;">
              <strong style="font-size:14.5px;">导出单 <code>${esc(a.id)}</code></strong>
              <span class="pill pill-muted-light">共 ${a.row_count} 行明细</span>
              ${relTime ? `<span class="muted" style="font-size:12px;" title="${esc(formatFullTime(a.created_at))}">${esc(relTime)}</span>` : ""}
            </div>
            <span class="pill ${cls}">${statusLabel}</span>
          </div>
          <div style="font-size:13.5px;color:var(--ink-2);"><strong>申请用途：</strong>${esc(a.purpose)}</div>
          <div class="sql-preview-box">
            <button type="button" class="code-copy-btn sql-preview-copy" data-copy-text="${esc(a.sql_query)}">复制 SQL</button>
            <code class="sql-code-preview">${esc(a.sql_query)}</code>
          </div>
          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;">
            <span class="muted"><strong>主管审批备注：</strong>${esc(a.reviewer_note || "等待数据安全主管复核")}</span>
            ${dlBtn}
          </div>
          <div class="approval-foot">
            <span class="muted">
              ${a.verified_export ? "🔒 下载前将校验申请时的明细指纹快照" : "📄 历史申请，仅核对导出行数"}
              ${resumeLabel ? " · <strong>" + esc(resumeLabel) + "</strong>" : ""}
            </span>
            ${retryBtn}
          </div>
          ${
            canDecide
              ? `<div class="approval-actions">
                   <input id="note-${esc(a.id)}" type="text" placeholder="填写审批意见（例：已核实用途合规，批准导出回访）" />
                   <button type="button" class="btn btn-primary" onclick="decideExport(this, '${esc(a.id)}','approved')">批准导出并恢复会话</button>
                   <button type="button" class="btn btn-danger" onclick="decideExport(this, '${esc(a.id)}','rejected')">驳回申请</button>
                 </div>`
              : ""
          }
        </div>`;
    })
    .join("");
}

window.decideExport = async function (btn, id, decision) {
  const noteEl = document.getElementById(`note-${id}`);
  const actionWrap = btn?.closest(".approval-actions");
  if (actionWrap) actionWrap.querySelectorAll("button").forEach((b) => (b.disabled = true));
  setButtonBusy(btn, true, decision === "approved" ? "审批并恢复中…" : "驳回处理中…");
  try {
    const result = await api(`/api/approvals/${id}/decision`, { method: "POST", body: JSON.stringify({ decision, note: noteEl ? noteEl.value : "" }) });
    if (result.resume_status && result.resume_status !== "ok") {
      toast(`审批决定已保存，后续分析状态为 ${TRACE_STATUS_LABELS[result.resume_status] || result.resume_status}`, "warn", 5000);
    } else {
      toast(decision === "approved" ? "已批准导出并恢复分析会话" : "已驳回该敏感导出申请", "success");
    }
    await Promise.all([safeLoad(loadApprovals, "审批列表"), safeLoad(loadSessions, "诊断历史"), safeLoad(loadTraces, "观测日志")]);
    if (state.currentSessionId && !state.isStreaming) await safeLoad(() => openSession(state.currentSessionId), "会话");
  } catch (error) {
    toast(error.message, "error", 5000);
    await safeLoad(loadApprovals, "审批列表");
  } finally {
    setButtonBusy(btn, false);
  }
};

window.resumeAnalysis = async function (button, id) {
  setButtonBusy(button, true, "正在恢复分析…");
  try {
    const result = await api(`/api/approvals/${id}/resume`, { method: "POST" });
    if (result.resume_status !== "ok") {
      toast(`续跑状态：${TRACE_STATUS_LABELS[result.resume_status] || result.resume_status}`, "warn", 5000);
    } else {
      toast("分析已恢复完成", "success");
    }
    if (state.currentSessionId && !state.isStreaming) await safeLoad(() => openSession(state.currentSessionId), "会话");
  } catch (error) {
    toast(error.message, "error", 5000);
  } finally {
    setButtonBusy(button, false);
    await Promise.all([safeLoad(loadApprovals, "审批列表"), safeLoad(loadSessions, "诊断历史"), safeLoad(loadTraces, "观测日志")]);
  }
};

window.downloadCsv = async function (btnOrId, maybeId) {
  const btn = typeof btnOrId === "string" ? null : btnOrId;
  const id = typeof btnOrId === "string" ? btnOrId : maybeId;
  setButtonBusy(btn, true, "导出中…");
  try {
    const resp = await fetch(`/api/approvals/${id}/download`, { headers: { Authorization: `Bearer ${state.token}` } });
    if (!resp.ok) {
      const error = await resp.json().catch(() => ({}));
      toast(error.detail || "下载失败", "error", 4500);
      return;
    }
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `datapilot-export-${id}.csv`;
    a.click();
    URL.revokeObjectURL(url);
    toast(`已开始下载 datapilot-export-${id}.csv`, "success");
  } catch (err) {
    toast(`下载失败：${err.message}`, "error");
  } finally {
    setButtonBusy(btn, false);
  }
};

document.getElementById("btn-refresh-approvals").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  setButtonBusy(btn, true, "刷新中…");
  await safeLoad(loadApprovals, "审批列表");
  setButtonBusy(btn, false);
});

// Trace
async function loadTraces() {
  const summaryEl = document.getElementById("trace-summary");
  if (summaryEl && !summaryEl.children.length) summaryEl.innerHTML = skeletonCards(4);
  const list = await api("/api/traces?limit=30");
  if (summaryEl) {
    const total = list.length;
    const avgLatency = total ? Math.round(list.reduce((s, t) => s + Number(t.latency_ms || 0), 0) / total) : 0;
    const avgTtft = total ? Math.round(list.reduce((s, t) => s + Number(t.ttft_ms || 0), 0) / total) : 0;
    const totalTokens = list.reduce((s, t) => s + Number(t.total_tokens || 0), 0);
    summaryEl.innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label"><span>近 30 次探索记录</span><code>Traces</code></div>
        <div class="kpi-value">${total}</div>
      </div>
      <div class="kpi-card accent-indigo">
        <div class="kpi-label"><span>平均正文首字延迟</span><code>TTFT</code></div>
        <div class="kpi-value">${esc(formatMs(avgTtft))}</div>
      </div>
      <div class="kpi-card accent-blue">
        <div class="kpi-label"><span>平均总耗时</span><code>Latency</code></div>
        <div class="kpi-value">${esc(formatMs(avgLatency))}</div>
      </div>
      <div class="kpi-card accent-amber">
        <div class="kpi-label"><span>累计 Token 消耗</span><code>Usage</code></div>
        <div class="kpi-value">${totalTokens.toLocaleString()}</div>
      </div>
    `;
  }

  document.getElementById("traces-tbody").innerHTML = list.length
    ? list
        .map(
          (t) => `
        <tr>
          <td><code class="copyable-code" data-copy-text="${esc(t.id)}" title="点击复制 Trace ID">${esc(t.id)}</code></td>
          <td>${esc(t.engine)}</td>
          <td>${esc(t.model)}</td>
          <td><span class="pill ${
            t.status === "ok"
              ? "pill-teal"
              : t.status === "waiting_approval" || t.status === "partial_evidence" || t.status === "max_steps_reached"
                ? "pill-amber"
                : "pill-rose"
          }">${esc(formatTraceStatus(t.status))}</span></td>
          <td class="num">${t.hypotheses_tested}</td>
          <td class="num">${t.tool_count}</td>
          <td class="num">${Number(t.total_tokens || 0).toLocaleString()}</td>
          <td class="num">${esc(formatMs(t.ttft_ms))}</td>
          <td class="num">${esc(formatMs(t.latency_ms))}</td>
          <td class="muted" style="white-space:nowrap;" title="${esc(formatFullTime(t.created_at))}">${esc(formatRelativeTime(t.created_at) || "—")}</td>
        </tr>`
        )
        .join("")
    : `<tr><td colspan="10" class="muted" style="text-align:center;padding:24px;">暂无观测日志</td></tr>`;
}

document.getElementById("btn-refresh-traces").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  setButtonBusy(btn, true, "刷新中…");
  await safeLoad(loadTraces, "观测日志");
  setButtonBusy(btn, false);
});

// 全局复制 / SQL 实验室联动委托
document.addEventListener("click", (e) => {
  const copyBtn = e.target.closest("[data-copy-code]");
  if (copyBtn) {
    const pre = copyBtn.closest(".md-code-wrap, .hyp-sql-wrap")?.querySelector("pre");
    if (pre) copyText(pre.textContent, "代码已复制");
    return;
  }
  const openSqlBtn = e.target.closest("[data-open-sql]");
  if (openSqlBtn) {
    const pre = openSqlBtn.closest(".hyp-sql-wrap")?.querySelector("pre");
    if (pre) {
      document.getElementById("sql-editor").value = pre.textContent.trim();
      switchTab("sql");
      document.getElementById("btn-run-sql").click();
      toast("已载入该假设检验 SQL 并执行", "info");
    }
    return;
  }
  const copyTextEl = e.target.closest("[data-copy-text]");
  if (copyTextEl) {
    copyText(copyTextEl.dataset.copyText);
  }
});

if (state.token) {
  initAfterLogin().catch((err) => {
    if (state.token) toast(`初始化失败：${err.message}`, "error", 5000);
  });
}
