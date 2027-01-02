/* Techne token-usage dashboard (no dependencies; refreshes per turn via SSE). */
(function () {
  "use strict";

  const metaTokenEl = document.querySelector('meta[name="techne-token"]');
  const TOKEN = metaTokenEl ? (metaTokenEl.getAttribute("content") || "") : (window.__TECHNE_TOKEN__ || "");
  const PALETTE = [
    "#1d5fd6", "#0d9488", "#d97706", "#7c3aed", "#db2777", "#16a34a",
    "#ea580c", "#0891b2", "#9333ea", "#65a30d", "#dc2626", "#4f46e5",
  ];
  const OTHER_COLOR = "#94a3b8";
  const nf = new Intl.NumberFormat("zh-CN");
  const moneyFmt = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const moneyExactFmt = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 4 });

  const MISSING = "__techne_missing__";
  const modelLabel = (v) => v === MISSING ? "未知模型" : v;
  const projectLabel = (v) => v === MISSING ? "未标注" : v;
  function projectName(v) {
    const text = projectLabel(v).trim();
    if (!text || text === "—") return text || "—";
    const parts = text.replace(/\\/g, "/").replace(/\/+$/, "").split("/");
    return parts[parts.length - 1] || text;
  }
  const state = {
    range: "all",
    from: "",
    to: "",
    clients: new Set(),
    model: "",
    project: "",
    bridge: "dedupe",
    metric: "total",
    heatMetric: "token",
    distMetric: "token",
    q: "",
    meta: null,
    data: null,
    clientColors: new Map(),
    modelColors: new Map(),
    live: "connecting",
    watchEnabled: true,
    detail: null, detailSeq: 0, skillView: false, selectedSkill: "",
    modelSort: { key: "total", dir: "desc" },
    modelExpanded: false,
    convSort: "total",
    convOffset: 0,
    convLimit: 50,
    reportSeq: 0,
    clientMenuDirty: false,
    liveDirty: false,
  };

  const $ = (id) => document.getElementById(id);

  function esc(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#039;");
  }
  function fmt(n) { return nf.format(Math.round(Number(n) || 0)); }
  function trimNum(v, digits) {
    let s = Number(v).toFixed(digits);
    if (s.indexOf(".") >= 0) s = s.replace(/0+$/, "").replace(/\.$/, "");
    return s;
  }
  /** Compact Chinese units: 1.23亿 / 4.53万; small values stay exact with grouping. */
  function compact(n) {
    n = Number(n) || 0;
    const a = Math.abs(n);
    if (a >= 1e8) return trimNum(n / 1e8, a >= 1e10 ? 0 : a >= 1e9 ? 1 : 2) + "亿";
    if (a >= 1e4) return trimNum(n / 1e4, a >= 1e6 ? 0 : a >= 1e5 ? 1 : 2) + "万";
    return fmt(n);
  }
  function money(value) {
    if (value == null || Number.isNaN(Number(value))) return "—";
    const v = Number(value);
    if (v === 0) return "$0.00";
    if (Math.abs(v) < 0.01) return "$" + v.toFixed(4);
    return "$" + moneyFmt.format(v);
  }
  function moneyExact(value) {
    if (value == null || Number.isNaN(Number(value))) return "—";
    const v = Number(value);
    if (v !== 0 && Math.abs(v) < 0.01) return "$" + v.toFixed(6).replace(/0+$/, "").replace(/\.$/, "");
    return "$" + moneyExactFmt.format(v);
  }
  function moneyShort(value) {
    if (value == null || Number.isNaN(Number(value))) return "—";
    const v = Number(value);
    const a = Math.abs(v);
    if (a >= 1e8) return "$" + trimNum(v / 1e8, 2) + "亿";
    if (a >= 1e4) return "$" + trimNum(v / 1e4, 2) + "万";
    return money(v);
  }
  function pct(v) { return ((Number(v) || 0) * 100).toFixed(1) + "%"; }
  const pad = (n) => String(n).padStart(2, "0");
  function fmtDateTime(ms) {
    if (!ms) return "—";
    const d = new Date(ms);
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }
  function fmtDayTime(ms) {
    if (!ms) return "—";
    const d = new Date(ms);
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }
  function fmtSmartTime(ms) {
    if (!ms) return "—";
    const d = new Date(ms);
    const nowYear = new Date().getFullYear();
    if (d.getFullYear() === nowYear) {
      return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
    }
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }
  function fmtFull(ms) {
    if (!ms) return "—";
    const d = new Date(ms);
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }
  function conversationTitle(row) {
    const title = (row.title || "").trim();
    if (title) return title;
    return "（未命名）" + String(row.conversation_id || "").slice(0, 8);
  }
  function clientColor(client) {
    if (!state.clientColors.has(client)) {
      const idx = state.clientColors.size;
      state.clientColors.set(client, idx < PALETTE.length ? PALETTE[idx] : OTHER_COLOR);
    }
    return state.clientColors.get(client);
  }
  function modelColor(name) {
    if (!name || name === "其他") return OTHER_COLOR;
    if (state.modelColors.has(name)) return state.modelColors.get(name);
    return OTHER_COLOR;
  }
  function rebuildModelColors(list) {
    if (!list || !list.length) return;
    list.forEach((name) => {
      if (!name || name === "其他" || state.modelColors.has(name)) return;
      const idx = state.modelColors.size;
      state.modelColors.set(name, idx < PALETTE.length ? PALETTE[idx] : OTHER_COLOR);
    });
  }
  function cssVar(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }
  function debounce(fn, ms) {
    let timer = null;
    return function () {
      clearTimeout(timer);
      const args = arguments;
      timer = setTimeout(() => fn.apply(null, args), ms);
    };
  }

  async function api(path, options) {
    const res = await fetch(path, Object.assign({ cache: "no-store" }, options || {}));
    let body = null;
    try { body = await res.json(); } catch (err) { body = null; }
    if (!res.ok) throw new Error((body && body.error) || `请求失败（${res.status}）`);
    return body;
  }

  function buildParams(includeQ) {
    const p = new URLSearchParams();
    if (state.range === "custom") {
      if (state.from) p.set("since", state.from);
      if (state.to) p.set("until", state.to);
    } else if (state.range === "today") {
      p.set("since", "today");
    } else if (state.range === "7d") {
      p.set("since", "7d");
    } else if (state.range === "30d") {
      p.set("since", "30d");
    } else if (state.range === "year" || state.range === "last-year") {
      p.set("since", state.range);
      if (state.range === "last-year") p.set("until", "last-year");
    }
    if (state.clients.size) p.set("client", Array.from(state.clients).join(","));
    if (state.model === MISSING) p.set("missing_model", "1");
    else if (state.model) p.set("model", state.model);
    if (state.project === MISSING) p.set("missing_project", "1");
    else if (state.project) p.set("project_path", state.project);
    p.set("bridge_policy", state.bridge);
    if (includeQ) {
      if (state.q) p.set("q", state.q);
      p.set("limit", String(state.convLimit));
      p.set("offset", String(state.convOffset));
      p.set("sort", state.convSort);
    }
    return p;
  }

  function liveLabel() {
    if (!state.watchEnabled) return "手动同步模式";
    if (state.live === "on") return "自动汇总中";
    if (state.live === "off") return "自动汇总重连中…";
    return "正在连接自动汇总…";
  }

  let syncFlashTimer = null;

  function renderSyncState(extra, flash) {
    const bits = [liveLabel()];
    if (state.meta && state.meta.last_sync) bits.push("上次更新：" + fmtDateTime(state.meta.last_sync));
    else bits.push("尚未同步");
    if (state.meta && state.meta.bridge_suppressed) bits.push("ACP 去重 " + state.meta.bridge_suppressed + " 笔");
    if (extra) bits.push(extra);
    const text = bits.join(" · ");
    const el = $("sync-state");
    const textEl = el.querySelector(".sync-text");
    if (textEl) textEl.textContent = text;
    else el.textContent = text;
    el.setAttribute("data-tip", text);
    el.classList.toggle("live", state.watchEnabled && state.live === "on");
    if (flash) {
      el.classList.add("flash");
      clearTimeout(syncFlashTimer);
      syncFlashTimer = setTimeout(() => el.classList.remove("flash"), 1400);
    }
  }

  // ---- floating tooltip for compact values ------------------------------

  let floatTip = null;

  function hideFloatTip() {
    if (floatTip) floatTip.classList.add("hidden");
  }

  function bindFloatTip() {
    floatTip = $("float-tip");
    if (!floatTip) {
      floatTip = document.createElement("div");
      floatTip.id = "float-tip";
      floatTip.className = "float-tip hidden";
      floatTip.setAttribute("role", "tooltip");
      document.body.appendChild(floatTip);
    }
    const tipTarget = (ev) => (ev.target && ev.target.closest ? ev.target.closest("[data-tip]") : null);
    document.addEventListener("mouseover", (ev) => {
      const el = tipTarget(ev);
      const text = el ? el.getAttribute("data-tip") : "";
      if (!text) { hideFloatTip(); return; }
      floatTip.textContent = text;
      floatTip.classList.remove("hidden");
    });
    document.addEventListener("mousemove", (ev) => {
      if (!floatTip || floatTip.classList.contains("hidden")) return;
      const rect = floatTip.getBoundingClientRect();
      let x = ev.clientX + 14;
      let y = ev.clientY + 16;
      if (x + rect.width > window.innerWidth - 8) x = ev.clientX - rect.width - 12;
      if (y + rect.height > window.innerHeight - 8) y = ev.clientY - rect.height - 12;
      floatTip.style.left = Math.max(8, x) + "px";
      floatTip.style.top = Math.max(8, y) + "px";
    });
    document.addEventListener("mouseout", (ev) => {
      const el = tipTarget(ev);
      if (!el) return;
      if (ev.relatedTarget && el.contains(ev.relatedTarget)) return;
      hideFloatTip();
    });
    document.addEventListener("scroll", hideFloatTip, true);
  }

  // ---- filters ----------------------------------------------------------

  function renderClientMenu() {
    updateClientSummary();
    const details = $("client-select");
    if (details.open) { state.clientMenuDirty = true; return; }
    state.clientMenuDirty = false;
    const clients = (state.meta && state.meta.clients) || [];
    const menu = $("client-menu");
    menu.innerHTML = clients.map((c) => {
      const name = c.client;
      return `<label>
        <input type="checkbox" value="${esc(name)}" ${state.clients.has(name) ? "checked" : ""}>
        <span class="dot" style="background:${clientColor(name)}"></span>
        <span>${esc(name)}</span>
        <span class="count tip-target" data-tip="${esc(fmt(c.total) + " tokens · " + fmt(c.calls) + " 次调用")}">${compact(c.total)}</span>
      </label>`;
    }).join("") || '<div class="muted" style="padding:6px 8px">暂无客户端数据</div>';
    menu.querySelectorAll("input[type=checkbox]").forEach((box) => {
      box.addEventListener("change", () => {
        if (box.checked) state.clients.add(box.value);
        else state.clients.delete(box.value);
        state.convOffset = 0;
        updateClientSummary();
        loadReport();
      });
    });
  }

  function updateClientSummary() {
    const n = state.clients.size;
    const text = n === 0 ? "全部客户端" : (n === 1 ? Array.from(state.clients)[0] : `已选 ${n} 个客户端`);
    $("client-summary-text").textContent = text;
    $("client-summary").title = text;
  }

  function syncSelectTitle(select) {
    const opt = select.options[select.selectedIndex];
    select.title = opt ? opt.textContent : "";
  }

  function setSelectValue(select, value, label) {
    if (!select) return;
    value = value || "";
    if (value && !Array.from(select.options).some((o) => o.value === value)) {
      select.add(new Option(label || value, value), select.options[1] || null);
    }
    select.value = value;
    syncSelectTitle(select);
  }

  function renderModelOptions() {
    const select = $("model-select");
    if (document.activeElement === select) return;
    const models = (state.meta && state.meta.models) || [];
    select.innerHTML = '<option value="">全部模型</option>' + models.map((m) => {
      const name = m.model || "（未知模型）";
      return `<option value="${esc(m.model || MISSING)}">${esc(name)}（${compact(m.total)}）</option>`;
    }).join("");
    setSelectValue(select, state.model, modelLabel(state.model));
  }

  function renderProjectOptions() {
    const select = $("project-select");
    if (document.activeElement === select) return;
    const projects = (state.meta && state.meta.projects) || [];
    select.innerHTML = '<option value="">全部项目</option>' + projects.map((p) => {
      const full = projectLabel(p.project_path || MISSING);
      return `<option value="${esc(p.project_path || MISSING)}" title="${esc(full)}">${esc(projectName(full))}（${compact(p.total)}）</option>`;
    }).join("");
    setSelectValue(select, state.project, projectName(state.project));
  }

  async function loadMeta() {
    state.meta = await api("/api/meta");
    state.watchEnabled = !(state.meta && state.meta.watch && state.meta.watch.enabled === false);
    const metaModels = (state.meta && state.meta.models) || [];
    rebuildModelColors(metaModels.map((m) => m.model || "未知模型"));
    renderClientMenu();
    renderModelOptions();
    renderProjectOptions();
    renderSyncState();
  }

  function renderSkills(rows) {
    $("skills-note").textContent = rows.length
      ? "点击技能名称查看客户端与每日趋势。后续工具表示加载后又发出了工具请求，无法据此确认任务成功。"
      : "当前筛选下没有技能证据。可识别 WorkBuddy、Antigravity、Codex 和 Claude 系日志。";
    $("skills-body").innerHTML = rows.map((r) => `<tr>
      <td><button type="button">${esc(r.skill)}</button></td>
      ${[r.invocations, r.reads, r.turns].map((v) => `<td class="num">${fmt(v)}</td>`).join("")}
      <td class="num">${r.turns ? pct(r.natural_turns / r.turns) : "—"}</td>
      ${[r.inferred, r.ambiguous_turns, r.followup_turns].map((v) => `<td class="num">${fmt(v)}</td>`).join("")}
      <td class="num">${r.tokens ? `<span class="tip-target" data-tip="${esc(fmt(r.tokens) + " tokens")}">${esc(compact(r.tokens))}</span>` : "0"}</td>
    </tr>`).join("");
    const detail = $("skill-details");
    detail.innerHTML = "";
    const buttons = [...$("skills-body").querySelectorAll("button")];
    function select(r) {
      state.selectedSkill = r.skill;
      buttons.forEach((b, i) => b.closest("tr").classList.toggle("active", rows[i] === r));
      const days = Object.entries(r.daily);
      const peak = Math.max(1, ...Object.values(r.daily));
      const counts = Object.entries(r.clients).map(([c, n]) => `<span>${esc(c)} · ${fmt(n)} 轮</span>`).join("");
      const bars = days.map(([day, n]) => `<i class="tip-target" data-tip="${esc(day)} · ${fmt(n)} 轮" style="height:${Math.max(4, Math.round(68 * n / peak))}px"></i>`).join("");
      const axis = days.length
        ? `<div class="skill-axis"><span>${esc(days[0][0])}</span><span>仅显示活跃日 · 单日峰值 ${fmt(peak)} 轮</span><span>${esc(days[days.length - 1][0])}</span></div>`
        : "";
      detail.innerHTML = `<div class="skill-detail-head"><strong>${esc(r.skill)}</strong><span class="muted">${days.length} 个活跃日</span></div>
        <div class="skill-grid">${counts}</div>
        ${days.length ? `<div class="skill-chart-box"><div class="skill-days">${bars}</div>${axis}</div>` : ""}
        ${r.skill === "git-commit" ? `<div class="muted" style="font-size:12px">脚本前已有 Git 检查 ${fmt(r.prefetch_turns)} 轮 · 同轮重复检查同类命令 ${fmt(r.repeated_tools)} 次（含必要复查）</div>` : ""}`;
    }
    buttons.forEach((b, i) => b.addEventListener("click", () => select(rows[i])));
    if (rows.length) select(rows.find((r) => r.skill === state.selectedSkill) || rows[0]);
  }

  function switchView(skills) {
    state.skillView = skills;
    $("overview-panel").classList.toggle("hidden", skills);
    $("skills-panel").classList.toggle("hidden", !skills);
    for (const [id, active] of [["view-overview", !skills], ["view-skills", skills]]) {
      $(id).classList.toggle("active", active);
      $(id).setAttribute("aria-pressed", String(active));
      $(id).setAttribute("aria-selected", String(active));
    }
    loadReport();
  }

  async function loadReport() {
    const seq = ++state.reportSeq;
    const params = buildParams(true);
    document.body.classList.add("report-loading");
    try {
      if (state.skillView) {
        const result = await api("/api/skills?" + buildParams(false).toString());
        if (seq !== state.reportSeq) return;
        const hasFilters = renderActiveFilters();
        $("filters-note").textContent = "";
        $("filter-meta").classList.toggle("hidden", !hasFilters);
        renderSkills(result.skills);
        return;
      }
      const data = await api("/api/report?" + params.toString());
      if (seq !== state.reportSeq) return;
      state.data = data;
      renderAll();
    } catch (err) {
      if (seq !== state.reportSeq) return;
      showToast("加载失败：" + err.message);
    } finally {
      if (seq === state.reportSeq) document.body.classList.remove("report-loading");
    }
  }

  function renderActiveFilters() {
    const box = $("active-filters");
    if (!box) return;
    const items = [];
    state.clients.forEach((c) => items.push({
      label: "客户端：" + c,
      clear: () => {
        state.clients.delete(c);
        renderClientMenu();
        state.convOffset = 0;
        loadReport();
      },
    }));
    if (state.model) items.push({
      label: "模型：" + modelLabel(state.model),
      clear: () => { state.model = ""; setSelectValue($("model-select"), ""); state.convOffset = 0; loadReport(); },
    });
    if (state.project) items.push({
      label: "项目：" + projectName(state.project),
      title: projectLabel(state.project),
      clear: () => { state.project = ""; setSelectValue($("project-select"), ""); state.convOffset = 0; loadReport(); },
    });
    if (state.range !== "all") {
      const names = { today: "今日", "7d": "近 7 天", "30d": "近 30 天", year: "今年", "last-year": "去年", custom: (state.from || "") + " ~ " + (state.to || "") };
      items.push({
        label: "时间：" + (names[state.range] || state.range),
        clear: () => {
          state.range = "all";
          document.querySelectorAll("#range-seg button").forEach((b) => b.classList.toggle("active", b.dataset.range === "all"));
          $("custom-range").classList.add("hidden");
          document.querySelector(".filters-row").classList.remove("custom-open");
          state.convOffset = 0;
          loadReport();
        },
      });
    }
    if (state.q) items.push({
      label: "搜索：" + state.q,
      clear: () => { state.q = ""; $("conv-search").value = ""; state.convOffset = 0; loadReport(); },
    });
    box.classList.toggle("hidden", items.length === 0);
    box.innerHTML = items.map((it, i) =>
      `<button type="button" class="filter-chip" data-fidx="${i}" title="${esc(it.title || "点击移除此筛选")}">${esc(it.label)}<span aria-hidden="true">×</span></button>`
    ).join("") + (items.length > 1 ? '<span class="muted filter-hint">点击标签可移除</span>' : "");
    box.querySelectorAll(".filter-chip").forEach((btn) => {
      btn.addEventListener("click", () => items[Number(btn.dataset.fidx)].clear());
    });
    return items.length > 0;
  }

  function renderAll() {
    if (!state.data) return;
    const byModel = state.data.by_model || [];
    rebuildModelColors(byModel.map((r) => r.k || "未知模型"));
    const hasFilters = renderActiveFilters();
    renderKpis();
    renderSparklines();
    renderChart();
    renderHeatmap();
    renderModelTimeline();
    renderDistributions();
    renderClientRanking();
    renderProjectDist();
    renderModelTable();
    renderConversations();
    const hasData = Boolean(state.data.totals && state.data.totals.calls);
    const noteEl = $("filters-note");
    if (!hasData) {
      noteEl.textContent = "当前筛选下没有记录。可点击右上角「同步数据」后重试。";
    } else if (hasFilters) {
      noteEl.textContent = `${state.data.period || "全部时间"} · 调用 ${compact(state.data.totals.calls)} 次 · 会话 ${fmt(state.data.totals.conversations)} 个`;
    } else {
      noteEl.textContent = "";
    }
    $("filter-meta").classList.toggle("hidden", !hasFilters && hasData);
  }

  // ---- KPI cards --------------------------------------------------------

  const KPI_ICONS = {
    token: '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3 3 8l9 5 9-5-9-5Z"/><path d="m3 12 9 5 9-5"/><path d="m3 16 9 5 9-5"/></svg>',
    calls: '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12h4l2-7 4 14 2-7h6"/></svg>',
    cost: '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M14.5 8.5c-.6-.9-1.7-1.3-2.9-1.1-1.6.3-2.4 1.7-1.6 2.8.8 1.1 3.9.9 4.7 2.3.7 1.3-.4 2.6-2 2.8-1.3.2-2.5-.3-3.1-1.2M12 5.5v13"/></svg>',
    hit: '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="4.5"/><circle cx="12" cy="12" r="1.2" fill="currentColor" stroke="none"/></svg>',
  };

  function renderKpis() {
    const t = state.data.totals;
    const hasEst = t.priced_calls > 0;
    const hasRep = t.reported_cost_calls > 0;
    let costValue = "—", costSub = "未匹配到本地价目表", costTip = "", costInfo = "";
    if (hasEst) {
      costValue = moneyShort(t.cost_est);
      costTip = `估算费用 ${moneyExact(t.cost_est)} · 覆盖 ${fmt(t.priced_calls)}/${fmt(t.calls)} 次调用`;
      const covPct = t.total ? pct(t.priced_tokens / t.total) : "0.0%";
      costSub = `覆盖 ${covPct} · ${compact(t.priced_calls)}/${compact(t.calls)} 次`;
      const infoBits = [`本地价目估算 · 覆盖 ${fmt(t.priced_calls)}/${fmt(t.calls)} 次调用`];
      if (hasRep) infoBits.push(`客户端上报 ${money(t.cost_reported)}`);
      if (t.unpriced_tokens) {
        infoBits.push(`未定价 ${compact(t.unpriced_tokens)}（模型缺失 ${compact(t.unknown_model_tokens)}，价目缺失 ${compact(t.unpriced_tokens - t.unknown_model_tokens)}）`);
      }
      costInfo = infoBits.join(" · ");
    } else if (hasRep) {
      costValue = moneyShort(t.cost_reported);
      costTip = `客户端上报费用 ${moneyExact(t.cost_reported)}`;
      costSub = "来自客户端上报（非估算）";
      costInfo = "费用来自客户端上报记录";
    }
    const infoIcon = (tip) => tip
      ? `<span class="kpi-info tip-target" data-tip="${esc(tip)}" aria-label="${esc(tip)}">i</span>`
      : "";
    const part = (cls, label, val) =>
      `<span class="kpi-part"><i class="dot ${cls}"></i>${label} <b class="tip-target" data-tip="${esc(fmt(val) + " tokens")}">${esc(compact(val))}</b></span>`;
    const kpis = [
      `<div class="kpi">
        <div class="kpi-top"><span class="kpi-label">累计 Token${infoIcon("输出含思考 token；合计 = 未缓存 + 缓存读 + 缓存写 + 输出")}</span><span class="kpi-ico">${KPI_ICONS.token}</span></div>
        <div class="kpi-value tip-target" data-tip="${esc(fmt(t.total) + " tokens")}">${esc(compact(t.total))}</div>
        <div class="kpi-parts">
          ${part("input", "未缓存", t.input_uncached)}
          ${part("cache-read", "缓存读", t.cache_read)}
          ${part("cache-write", "缓存写", t.cache_write)}
          ${part("output", "输出", t.output)}
        </div>
        <div class="kpi-spark" id="spark-token"></div>
      </div>`,
      `<div class="kpi">
        <div class="kpi-top"><span class="kpi-label">调用次数</span><span class="kpi-ico">${KPI_ICONS.calls}</span></div>
        <div class="kpi-value tip-target" data-tip="${esc(fmt(t.calls) + " 次调用")}">${esc(compact(t.calls))}</div>
        <div class="kpi-sub"><span class="tip-target" data-tip="${esc(fmt(t.conversations) + " 个会话")}">${esc(compact(t.conversations))} 个会话</span> · ${t.clients} 个客户端</div>
        <div class="kpi-spark" id="spark-calls"></div>
      </div>`,
      `<div class="kpi">
        <div class="kpi-top"><span class="kpi-label">缓存命中率${infoIcon("命中越高，重复上下文越省")}</span><span class="kpi-ico">${KPI_ICONS.hit}</span></div>
        <div class="kpi-value tip-target" data-tip="${esc("缓存读 " + fmt(t.cache_read) + " / 输入总量 " + fmt(t.input_total))}">${esc(pct(t.cache_hit_rate))}</div>
        <div class="kpi-sub">缓存读 <span class="tip-target" data-tip="${esc(fmt(t.cache_read) + " tokens")}">${esc(compact(t.cache_read))}</span> / 输入 <span class="tip-target" data-tip="${esc(fmt(t.input_total) + " tokens")}">${esc(compact(t.input_total))}</span></div>
        <div class="kpi-spark" id="spark-hit"></div>
      </div>`,
      `<div class="kpi">
        <div class="kpi-top"><span class="kpi-label">费用${hasEst ? "（估算）" : ""}${infoIcon(costInfo)}</span><span class="kpi-ico">${KPI_ICONS.cost}</span></div>
        <div class="kpi-value${costTip ? " tip-target" : ""}"${costTip ? ` data-tip="${esc(costTip)}"` : ""}>${esc(costValue)}</div>
        <div class="kpi-sub" title="${esc(costInfo || costSub)}">${esc(costSub)}</div>
        <div class="kpi-spark" id="spark-cost"></div>
      </div>`,
    ];
    $("kpis").innerHTML = kpis.join("");
  }

  function renderSpark(id, values) {
    const el = $(id);
    if (!el) return;
    const vals = values.map((v) => Number(v) || 0);
    if (vals.length < 2 || vals.every((v) => !v)) {
      el.innerHTML = '<div class="spark-empty">暂无趋势数据</div>';
      return;
    }
    const w = 100, h = 30;
    const max = Math.max.apply(null, vals);
    const pts = vals.map((v, i) => {
      const x = (i / (vals.length - 1)) * w;
      const y = h - 2 - (max > 0 ? (v / max) : 0) * (h - 6);
      return [x, y];
    });
    const line = pts.map((p) => `${p[0].toFixed(1)},${p[1].toFixed(1)}`).join(" ");
    const area = `0,${h - 1} ${line} ${w},${h - 1}`;
    el.innerHTML = `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" aria-hidden="true">
      <polygon class="spark-area" points="${area}"></polygon>
      <polyline class="spark-line" points="${line}"></polyline>
    </svg>`;
  }

  function renderSparklines() {
    const rows = (state.data && state.data.daily) || [];
    renderSpark("spark-token", rows.map((r) => r.total));
    renderSpark("spark-calls", rows.map((r) => r.calls));
    renderSpark("spark-cost", rows.map((r) => r.cost_est));
    renderSpark("spark-hit", rows.map((r) => {
      const billed = (r.input_uncached || 0) + (r.cache_read || 0) + (r.cache_write || 0);
      return billed > 0 ? (r.cache_read || 0) / billed : 0;
    }));
  }

  // ---- heatmap (full-width grid) ----------------------------------------

  function heatValue(cell) {
    if (state.heatMetric === "calls") return cell.n || 0;
    if (state.heatMetric === "cost") return cell.c || 0;
    return cell.t || 0;
  }

  function heatColor(value, max) {
    if (!(value > 0)) return "var(--heat-empty)";
    const f = Math.sqrt(value / (max || 1));
    const tier = f > 0.66 ? 100 : f > 0.33 ? 70 : f > 0.12 ? 46 : 24;
    return `color-mix(in srgb, var(--heat) ${tier}%, var(--heat-base))`;
  }

  function renderHeatmap() {
    const heat = state.data && state.data.heat;
    const box = $("heat");
    const tip = $("heat-tip");
    const note = $("heat-note");
    const range = $("heat-range");
    tip.classList.add("hidden");
    if (!heat || !heat.days.length) {
      box.innerHTML = '<div class="chart-empty">当前筛选下暂无热力数据</div>';
      note.textContent = "";
      range.textContent = "";
      return;
    }
    const days = heat.days;
    const cells = heat.cells;
    const rows = heat.buckets;
    const wrap = $("heat-wrap");
    const avail = Math.max(Math.floor(wrap.clientWidth) || 540, 320);
    const gap = 3, labelW = 28, rightPad = 18;
    const cw = Math.max(8, (avail - labelW - rightPad - gap * (days.length - 1)) / days.length);
    const ch = Math.max(14, Math.min(24, cw * 1.1));
    const width = Math.max(avail, Math.ceil(labelW + rightPad + days.length * cw + (days.length - 1) * gap));
    const height = 4 + rows * ch + (rows - 1) * gap + 22;
    const rx = Math.min(3.5, Math.max(2, cw * 0.2));
    let max = 0;
    cells.forEach((row) => row.forEach((c) => { max = Math.max(max, heatValue(c)); }));

    let svg = `<svg width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" role="img" aria-label="用量热力图">`;
    cells.forEach((row, di) => {
      row.forEach((c, bi) => {
        const x = labelW + di * (cw + gap);
        const y = 4 + bi * (ch + gap);
        svg += `<rect class="heat-cell" x="${x.toFixed(2)}" y="${y.toFixed(2)}" width="${cw.toFixed(2)}" height="${ch.toFixed(2)}" rx="${rx.toFixed(1)}" fill="${heatColor(heatValue(c), max)}" data-d="${di}" data-b="${bi}"></rect>`;
      });
    });
    const maxLabels = Math.max(3, Math.floor((width - labelW - rightPad) / 68));
    const labelEvery = Math.max(1, Math.ceil(days.length / maxLabels));
    let lastLabelX = -100;
    days.forEach((d, di) => {
      const isLast = di === days.length - 1;
      if (di % labelEvery !== 0 && !isLast) return;
      const x = labelW + di * (cw + gap) + cw / 2;
      if (isLast && x - lastLabelX < 42) return;
      lastLabelX = x;
      svg += `<text x="${x.toFixed(2)}" y="${height - 5}" text-anchor="middle">${esc(String(d).slice(5))}</text>`;
    });
    for (let bi = 0; bi < rows; bi++) {
      const y = 4 + bi * (ch + gap) + ch / 2 + 3.5;
      svg += `<text x="${labelW - 6}" y="${y.toFixed(2)}" text-anchor="end">${pad(bi * 4)}</text>`;
    }
    svg += "</svg>";
    box.innerHTML = svg;

    box.querySelectorAll(".heat-cell").forEach((r) => {
      r.addEventListener("mousemove", (ev) => {
        const di = Number(r.dataset.d), bi = Number(r.dataset.b);
        const c = cells[di][bi];
        const h0 = pad(bi * 4), h1 = pad(bi * 4 + 4);
        tip.innerHTML = `<div class="tip-title">${esc(days[di].slice(5))} ${h0}:00 - ${h1}:00</div>
          <div class="tip-row"><span>Token</span><b>${fmt(c.t)}</b></div>
          <div class="tip-row"><span>请求</span><b>${fmt(c.n)}</b></div>
          <div class="tip-row"><span>估算费用</span><b>${c.c > 0 ? money(c.c) : "—"}</b></div>`;
        tip.classList.remove("hidden");
        const rect = wrap.getBoundingClientRect();
        let left = ev.clientX - rect.left + wrap.scrollLeft + 14;
        const top = ev.clientY - rect.top + wrap.scrollTop + 12;
        if (left + tip.offsetWidth > wrap.scrollLeft + wrap.clientWidth - 6) {
          left = ev.clientX - rect.left + wrap.scrollLeft - tip.offsetWidth - 14;
        }
        tip.style.left = Math.max(4, left) + "px";
        tip.style.top = Math.max(4, top) + "px";
      });
      r.addEventListener("mouseleave", () => tip.classList.add("hidden"));
    });

    note.textContent = `按天 × 4 小时时段 · 最多 ${days.length} 天`;
    range.textContent = `${days[0]} ~ ${days[days.length - 1]}`;
    const swatches = [24, 46, 70, 100].map((a) =>
      `<i style="background:color-mix(in srgb, var(--heat) ${a}%, var(--heat-base))"></i>`).join("");
    $("heat-legend").innerHTML = `<span>低</span>${swatches}<span>高</span>`;
  }

  // ---- model activity timeline ------------------------------------------

  function renderModelTimeline() {
    const tl = state.data && state.data.model_daily;
    const box = $("model-timeline");
    const note = $("tl-note");
    if (!tl || !tl.models.length) {
      box.innerHTML = '<div class="empty">当前筛选下暂无模型数据</div>';
      note.textContent = "";
      return;
    }
    const days = tl.days;
    const n = days.length;
    const rows = tl.models.map((rawModel, mi) => {
      const model = rawModel === "（未知模型）" || !rawModel ? "未知模型" : rawModel;
      const series = tl.series[mi] || [];
      const modelTotal = series.reduce((acc, v) => acc + (Number(v) || 0), 0);
      const activePct = Math.round(((tl.active_days[mi] || 0) / Math.max(1, n)) * 100);
      return { model, series, modelTotal, activePct };
    }).sort((a, b) => (b.activePct - a.activePct) || (b.modelTotal - a.modelTotal));

    const avail = Math.max(Math.floor(box.clientWidth) || 540, 360);
    const gap = 2.5, labelW = avail < 460 ? 116 : 138, rightW = 42;
    const cw = Math.max(7, (avail - labelW - rightW - gap * (n - 1)) / Math.max(1, n));
    const ch = 13, rowGap = 8, top = 4;
    const gridW = n * cw + Math.max(0, n - 1) * gap;
    const width = Math.max(avail, Math.ceil(labelW + gridW + rightW));
    const height = top + rows.length * (ch + rowGap) - rowGap + 22;
    const maxChars = avail < 460 ? 16 : 20;

    let svg = `<svg width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" role="img" aria-label="模型活跃时间线">`;
    rows.forEach((item, mi) => {
      const { model, series, modelTotal, activePct } = item;
      const rowMax = Math.max.apply(null, series.concat([0]));
      const y = top + mi * (ch + rowGap);
      const label = model.length > maxChars ? model.slice(0, maxChars - 1) + "…" : model;
      svg += `<text x="0" y="${(y + ch / 2 + 3.5).toFixed(1)}" data-tip="${esc(`${model} · 合计 ${fmt(modelTotal)} tokens · 活跃 ${activePct}%`)}">${esc(label)}</text>`;
      series.forEach((v, di) => {
        const x = labelW + di * (cw + gap);
        let fill = "var(--heat-empty)";
        if (v > 0) {
          const f = Math.sqrt(v / (rowMax || 1));
          const tier = f > 0.66 ? 100 : f > 0.33 ? 70 : f > 0.12 ? 46 : 24;
          fill = `color-mix(in srgb, var(--heat) ${tier}%, var(--heat-base))`;
        }
        const tip = `${model} · ${days[di].slice(5)}：${fmt(v)} tokens`;
        svg += `<rect x="${x.toFixed(2)}" y="${y}" width="${cw.toFixed(2)}" height="${ch}" rx="2.5" fill="${fill}" data-tip="${esc(tip)}"></rect>`;
      });
      svg += `<text x="${(labelW + gridW + rightW - 2).toFixed(1)}" y="${(y + ch / 2 + 3.5).toFixed(1)}" text-anchor="end" class="tl-pct">${activePct}%</text>`;
    });
    const maxLabels = Math.max(3, Math.floor(gridW / 64));
    const labelEvery = Math.max(1, Math.ceil(n / maxLabels));
    let lastLabelX = -100;
    days.forEach((d, di) => {
      const isLast = di === n - 1;
      if (di % labelEvery !== 0 && !isLast) return;
      const x = labelW + di * (cw + gap) + cw / 2;
      if (isLast && x - lastLabelX < 40) return;
      lastLabelX = x;
      svg += `<text x="${x.toFixed(2)}" y="${height - 5}" text-anchor="middle">${esc(String(d).slice(5))}</text>`;
    });
    svg += "</svg>";
    box.innerHTML = svg;
    note.textContent = `${rows.length} 个模型 · ${n} 天`;
  }

  // ---- donut charts (model token/cost + project distributions) ----------

  function topSlices(rows, valueKey, topN, nameOf) {
    const items = (rows || []).map((r) => ({
      name: nameOf ? nameOf(r) : (r.k || "（未知）"),
      value: Number(r[valueKey]) || 0,
      row: r,
    })).filter((it) => it.value > 0).sort((a, b) => b.value - a.value);
    const head = items.slice(0, topN);
    const rest = items.slice(topN);
    if (rest.length) {
      const sum = rest.reduce((acc, it) => acc + it.value, 0);
      const calls = rest.reduce((acc, it) => acc + (Number(it.row && it.row.calls) || 0), 0);
      const priced = rest.filter((it) => it.row.cost_est != null);
      const cost = priced.length ? priced.reduce((acc, it) => acc + it.row.cost_est, 0) : null;
      head.push({ name: "其他", value: sum, other: true, count: rest.length, row: { calls: calls, cost_est: cost } });
    }
    const total = head.reduce((acc, it) => acc + it.value, 0);
    return { items: head, total: total, allCount: items.length };
  }

  function donutSvg(segs, total, centerValue, centerLabel, ariaLabel) {
    const r = 46, cx = 60, cy = 60, C = 2 * Math.PI * r;
    let offset = 0;
    const arcs = segs.map((s) => {
      const frac = total > 0 ? s.value / total : 0;
      if (frac <= 0) return "";
      const gapLen = segs.length > 1 ? Math.min(1.6, frac * C * 0.25) : 0;
      const len = Math.max(0.5, frac * C - gapLen);
      const el = `<circle class="donut-seg" cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="${s.color}" stroke-width="15" stroke-dasharray="${len.toFixed(2)} ${(C - len).toFixed(2)}" stroke-dashoffset="${(-offset).toFixed(2)}" transform="rotate(-90 ${cx} ${cy})" data-tip="${esc(s.tip || "")}"></circle>`;
      offset += frac * C;
      return el;
    }).join("");
    const textLen = String(centerValue || "").length;
    const valSize = textLen <= 5 ? 15 : textLen <= 7 ? 13 : textLen <= 9 ? 11 : 9.5;
    return `<svg viewBox="0 0 120 120" class="donut" role="img" aria-label="${esc(ariaLabel || "")}">
      <circle cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="var(--heat-empty)" stroke-width="15"></circle>
      ${arcs}
      <text x="60" y="57" text-anchor="middle" class="donut-total" style="font-size:${valSize}px">${esc(centerValue)}</text>
      <text x="60" y="72" text-anchor="middle" class="donut-label">${esc(centerLabel)}</text>
    </svg>`;
  }

  function renderDonutCard(boxId, opts) {
    const box = $(boxId);
    if (!box) return;
    const { items, total, allCount } = topSlices(opts.rows, opts.valueKey, 5, opts.nameOf);
    if (!items.length || !(total > 0)) {
      box.innerHTML = `<div class="empty">${esc(opts.empty || "当前筛选下暂无数据")}</div>`;
      return;
    }
    const colorOf = opts.colorOf || ((name, i) => (name === "其他" ? OTHER_COLOR : PALETTE[i % PALETTE.length]));
    const segs = items.map((it, i) => {
      const color = it.other ? OTHER_COLOR : colorOf(it.name, i);
      const text = opts.fmt ? opts.fmt(it.value) : compact(it.value);
      const exact = opts.tipFmt ? opts.tipFmt(it) : fmt(it.value);
      return {
        value: it.value,
        color: color,
        item: it,
        text: text,
        tip: `${it.name}：${exact} · ${(it.value / total * 100).toFixed(2)}%`,
      };
    });
    const centerVal = opts.center ? opts.center(total) : (opts.fmt ? opts.fmt(total) : compact(total));
    const svg = donutSvg(segs, total, centerVal, opts.centerLabel || "", opts.ariaLabel || "");
    const legend = segs.map((s) => {
      const share = s.value / total * 100;
      return `<div class="dl-row" data-tip="${esc(s.tip)}">
        <span class="dot" style="background:${s.color}"></span>
        <span class="dl-name">${esc(s.item.name)}</span>
        <span class="dl-val">${esc(s.text)}</span>
        <span class="dl-pct">${share.toFixed(1)}%</span>
      </div>`;
    }).join("");
    const other = items.find((it) => it.other);
    const foot = other
      ? `共 ${allCount} 个${esc(opts.unitName || "模型")}，其余 ${other.count} 个合并为「其他」`
      : `共 ${allCount} 个${esc(opts.unitName || "模型")}`;
    box.innerHTML = `<div class="donut-layout">
      <div class="donut-box">${svg}</div>
      <div class="donut-legend">${legend}</div>
    </div>
    <div class="donut-foot muted">${foot}</div>`;
  }

  function renderDistributions() {
    const byModel = state.data.by_model || [];
    const nameOf = (r) => r.k || "未知模型";
    const colorOf = (name) => modelColor(name);
    const note = $("model-dist-note");
    if (state.distMetric === "cost") {
      if (note) note.textContent = "本地价目估算 · Top 5 模型 + 其他";
      const costRows = byModel.filter((r) => (Number(r.cost_est) || 0) > 0);
      renderDonutCard("model-dist", {
        rows: costRows,
        valueKey: "cost_est",
        colorOf: colorOf,
        nameOf: nameOf,
        fmt: moneyShort,
        center: moneyShort,
        centerLabel: "估算费用",
        tipFmt: (it) => `${moneyExact(it.value)} · ${fmt(it.row ? it.row.calls : 0)} 次调用`,
        unitName: "模型",
        ariaLabel: "模型费用分布",
        empty: state.data.totals.priced_calls ? "已定价部分估算费用为 $0.00" : "尚未匹配到本地价目表，暂无估算费用",
      });
    } else {
      if (note) note.textContent = "Top 5 模型 + 其他";
      renderDonutCard("model-dist", {
        rows: byModel,
        valueKey: "total",
        colorOf: colorOf,
        nameOf: nameOf,
        centerLabel: "Token",
        tipFmt: (it) => `${fmt(it.value)} tokens` + (it.row ? ` · ${fmt(it.row.calls)} 次调用` : ""),
        unitName: "模型",
        ariaLabel: "模型 Token 分布",
        empty: "当前筛选下暂无模型数据",
      });
    }
  }

  // ---- daily trend chart ------------------------------------------------

  function chartSeries() {
    if (state.metric === "cost") {
      return [{ key: "cost_est", label: "估算费用", color: cssVar("--accent") }];
    }
    if (state.metric === "io") {
      return [
        { key: "input_uncached", label: "未缓存输入", color: cssVar("--s-input") },
        { key: "output", label: "输出", color: cssVar("--s-output") },
      ];
    }
    return [
      { key: "input_uncached", label: "未缓存输入", color: cssVar("--s-input") },
      { key: "cache_read", label: "缓存读", color: cssVar("--s-cache-read") },
      { key: "cache_write", label: "缓存写", color: cssVar("--s-cache-write") },
      { key: "output", label: "输出", color: cssVar("--s-output") },
    ];
  }

  function niceMax(value) {
    if (!(value > 0)) return 1;
    const exp = Math.pow(10, Math.floor(Math.log10(value)));
    const frac = value / exp;
    const steps = [1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10];
    const nice = steps.find((s) => frac <= s) || 10;
    return nice * exp;
  }

  function fillCalendarDays(rows) {
    if (!rows || rows.length <= 1) return rows || [];
    const parseDay = (s) => {
      const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(s || ""));
      return m ? Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])) : NaN;
    };
    const first = parseDay(rows[0].day);
    const last = parseDay(rows[rows.length - 1].day);
    const span = Math.round((last - first) / 86400000);
    if (!Number.isFinite(span) || span <= 0 || span > 730) return rows;
    const byDay = new Map(rows.map((r) => [r.day, r]));
    const filled = [];
    for (let i = 0; i <= span; i++) {
      const d = new Date(first + i * 86400000);
      const key = `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`;
      filled.push(byDay.get(key) || {
        day: key, calls: 0, total: 0, input_uncached: 0,
        cache_read: 0, cache_write: 0, output: 0, cost_est: 0,
      });
    }
    return filled;
  }

  function renderChart() {
    const rawRows = (state.data && state.data.daily) || [];
    const rows = fillCalendarDays(rawRows);
    const series = chartSeries();
    const legend = $("chart-legend");
    const chart = $("chart");
    const tip = $("chart-tip");
    tip.classList.add("hidden");

    const sums = series.map((s) => rows.reduce((acc, r) => acc + (Number(r[s.key]) || 0), 0));
    legend.innerHTML = series.map((s, i) => {
      const isCost = state.metric === "cost";
      const val = isCost ? moneyShort(sums[i]) : compact(sums[i]);
      const exact = isCost ? moneyExact(sums[i]) : fmt(sums[i]) + " tokens";
      return `<span><i class="dot" style="background:${s.color}"></i>${esc(s.label)} <b class="tip-target" data-tip="${esc(exact)}">${esc(val)}</b></span>`;
    }).join("");

    if (!rows.length || rows.every((r) => series.every((s) => !(Number(r[s.key]) > 0)))) {
      chart.innerHTML = '<div class="chart-empty">当前筛选下暂无每日用量</div>';
      return;
    }

    const wrap = $("chart-wrap");
    const height = 224;
    const axisW = 54;
    const m = { left: 4, right: 18, top: 12, bottom: 24 };
    const availW = Math.max((Math.floor(wrap.clientWidth) || 720) - axisW, 320);
    const step = Math.max(12, Math.min(44, (availW - m.left - m.right) / rows.length));
    const width = Math.max(availW, Math.ceil(m.left + m.right + step * rows.length));
    const plotH = height - m.top - m.bottom;
    const totals = rows.map((r) => series.reduce((acc, s) => acc + (Number(r[s.key]) || 0), 0));
    const maxVal = niceMax(Math.max.apply(null, totals));
    const y = (v) => m.top + plotH - (v / maxVal) * plotH;
    const barW = Math.min(28, step * 0.66);

    let ySvg = `<svg width="${axisW}" height="${height}" viewBox="0 0 ${axisW} ${height}" aria-hidden="true">`;
    for (let i = 0; i <= 4; i++) {
      const val = (maxVal / 4) * i;
      const yy = y(val).toFixed(1);
      const label = state.metric === "cost" ? "$" + (val >= 1 ? compact(val) : val.toFixed(2)) : compact(val);
      ySvg += `<text x="${axisW - 8}" y="${(Number(yy) + 4).toFixed(1)}" text-anchor="end">${esc(label)}</text>`;
    }
    ySvg += "</svg>";

    let svg = `<svg width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" role="img" aria-label="每日用量趋势">`;
    svg += '<g class="grid">';
    for (let i = 0; i <= 4; i++) {
      const val = (maxVal / 4) * i;
      const yy = y(val).toFixed(1);
      svg += `<line x1="${m.left}" y1="${yy}" x2="${width - m.right}" y2="${yy}" class="${i === 0 ? "base" : ""}"></line>`;
    }
    svg += "</g>";

    const maxLabels = Math.max(4, Math.floor((width - m.left - m.right) / 72));
    const labelEvery = Math.max(1, Math.ceil(rows.length / maxLabels));
    let lastLabelX = -100;
    rows.forEach((row, i) => {
      const x = m.left + i * step + (step - barW) / 2;
      svg += `<g class="bar-col" data-idx="${i}">`;
      svg += `<rect class="bar-hit" x="${(m.left + i * step).toFixed(1)}" y="${m.top}" width="${step.toFixed(1)}" height="${plotH}" fill="transparent"></rect>`;
      let cum = 0;
      series.forEach((s) => {
        const v = Number(row[s.key]) || 0;
        if (v <= 0) return;
        const yTop = y(cum + v);
        const h = Math.max(0.8, y(cum) - yTop);
        svg += `<rect class="bar-seg" x="${x.toFixed(1)}" y="${yTop.toFixed(1)}" width="${barW.toFixed(1)}" height="${h.toFixed(1)}" rx="2" fill="${s.color}"></rect>`;
        cum += v;
      });
      const isLast = i === rows.length - 1;
      if (i % labelEvery === 0 || isLast) {
        const lx = m.left + i * step + step / 2;
        if (!isLast || lx - lastLabelX >= 44) {
          lastLabelX = lx;
          svg += `<text x="${lx.toFixed(1)}" y="${height - 6}" text-anchor="middle">${esc(String(row.day).slice(5))}</text>`;
        }
      }
      svg += "</g>";
    });
    svg += "</svg>";
    chart.innerHTML = `<div class="chart-stage"><div class="chart-yaxis">${ySvg}</div>${svg}</div>`;
    wrap.scrollLeft = wrap.scrollWidth;

    chart.querySelectorAll(".bar-col").forEach((g) => {
      const idx = Number(g.dataset.idx);
      g.addEventListener("mousemove", (ev) => {
        const row = rows[idx];
        const tipRows = series.map((s) =>
          `<div class="tip-row"><span><i class="dot" style="background:${s.color}"></i> ${esc(s.label)}</span><b>${state.metric === "cost" ? money(row[s.key]) : fmt(row[s.key])}</b></div>`
        ).join("");
        const ioSum = (Number(row.input_uncached) || 0) + (Number(row.output) || 0);
        const totalLine = state.metric === "cost" ? "" :
          `<div class="tip-row" style="border-top:1px solid var(--border);margin-top:3px;padding-top:3px"><span>${state.metric === "io" ? "输入+输出合计" : "合计"}</span><b>${fmt(state.metric === "io" ? ioSum : row.total)}</b></div>`;
        tip.innerHTML = `<div class="tip-title">${esc(row.day)} · ${fmt(row.calls)} 次调用</div>${tipRows}${totalLine}`;
        tip.classList.remove("hidden");
        const rect = wrap.getBoundingClientRect();
        let left = ev.clientX - rect.left + wrap.scrollLeft + 14;
        const top = ev.clientY - rect.top + wrap.scrollTop + 12;
        if (left + tip.offsetWidth > wrap.scrollLeft + wrap.clientWidth - 6) {
          left = ev.clientX - rect.left + wrap.scrollLeft - tip.offsetWidth - 14;
        }
        tip.style.left = Math.max(4, left) + "px";
        tip.style.top = Math.max(4, top) + "px";
      });
      g.addEventListener("mouseleave", () => tip.classList.add("hidden"));
    });
  }

  // ---- model usage table ------------------------------------------------

  function renderModelTable() {
    const rows = (state.data.by_model || []).slice();
    const tbody = $("model-body");
    const table = $("model-table");
    const note = $("model-note");
    const empty = $("model-empty");
    const toggleBtn = $("model-toggle");
    const sort = state.modelSort;
    const valueOf = (r) => {
      if (sort.key === "model") return r.k || "（未知模型）";
      if (sort.key === "share") return Number(r.total) || 0;
      return Number(r[sort.key]) || 0;
    };
    rows.sort((a, b) => {
      const va = valueOf(a), vb = valueOf(b);
      const cmp = typeof va === "string" ? va.localeCompare(vb) : (va - vb);
      return sort.dir === "asc" ? cmp : -cmp;
    });
    document.querySelectorAll("[data-msort]").forEach((th) => {
      const active = th.dataset.msort === sort.key;
      th.classList.toggle("sorted", active);
      th.classList.toggle("desc", active && sort.dir === "desc");
    });
    if (!rows.length) {
      tbody.innerHTML = "";
      table.classList.add("hidden");
      empty.classList.remove("hidden");
      note.textContent = "";
      if (toggleBtn) toggleBtn.classList.add("hidden");
      return;
    }
    table.classList.remove("hidden");
    empty.classList.add("hidden");
    const grand = rows.reduce((acc, r) => acc + (Number(r.total) || 0), 0) || 1;
    const top = state.modelExpanded ? rows : rows.slice(0, 15);
    tbody.innerHTML = top.map((r) => {
      const name = r.k || "未知模型";
      const color = modelColor(name);
      const share = (Number(r.total) || 0) / grand * 100;
      const provider = String(r.providers || "").split(",").filter(Boolean)[0] || "";
      const tipTotal = `${name} · ${fmt(r.total)} tokens（未缓存 ${fmt(r.input_uncached)} · 缓存读 ${fmt(r.cache_read)} · 缓存写 ${fmt(r.cache_write)} · 输出 ${fmt(r.output)}）`;
      const cost = r.cost_est;
      const key = r.k || MISSING;
      const isActive = state.model === key;
      const cls = "clickable" + (isActive ? " selected" : "");
      const attrs = cls ? ` class="${cls}" data-model="${esc(key)}"` : "";
      return `<tr${attrs}>
        <td><div class="model-cell"><span class="dot" style="background:${color}"></span><span class="model-name">${esc(name)}</span>${provider ? `<span class="chip">${esc(provider)}</span>` : ""}</div></td>
        <td class="num tip-target" data-tip="${esc(fmt(r.calls) + " 次调用 · " + fmt(r.conversations) + " 个会话")}">${esc(compact(r.calls))}</td>
        <td class="num"><b class="tip-target" data-tip="${esc(tipTotal)}">${esc(compact(r.total))}</b></td>
        <td class="num tip-target" data-tip="${esc("缓存读 " + fmt(r.cache_read) + " / 输入总量 " + fmt((r.input_uncached || 0) + (r.cache_read || 0) + (r.cache_write || 0)))}">${esc(pct(r.cache_hit_rate))}</td>
        <td class="num tip-target" data-tip="${esc(fmt(r.input_uncached) + " tokens")}">${esc(compact(r.input_uncached))}</td>
        <td class="num tip-target" data-tip="${esc(fmt(r.output) + " tokens")}">${esc(compact(r.output))}</td>
        <td class="num">${share.toFixed(1)}%</td>
        <td class="num">${cost != null ? `<span class="tip-target" data-tip="${esc(moneyExact(cost))}">${esc(moneyShort(cost))}</span>` : "—"}</td>
      </tr>`;
    }).join("");
    note.textContent = `共 ${rows.length} 个模型${!state.modelExpanded && rows.length > 15 ? `，显示前 15 个` : ""}`;
    if (toggleBtn) {
      toggleBtn.classList.toggle("hidden", rows.length <= 15);
      toggleBtn.textContent = state.modelExpanded ? "收起" : `展开全部 ${rows.length} 个`;
    }
    tbody.querySelectorAll("tr.clickable").forEach((tr) => {
      tr.addEventListener("click", () => {
        state.model = state.model === tr.dataset.model ? "" : tr.dataset.model;
        setSelectValue($("model-select"), state.model, modelLabel(state.model));
        state.convOffset = 0;
        loadReport();
      });
    });
  }

  // ---- client & project distribution ------------------------------------

  function renderClientRanking() {
    const rows = state.data.by_client || [];
    const grand = rows.reduce((acc, r) => acc + (Number(r.total) || 0), 0) || 1;
    const max = Math.max.apply(null, rows.map((r) => Number(r.total) || 0).concat([1]));
    const box = $("client-ranking");
    const note = $("client-note");
    if (!rows.length) {
      box.innerHTML = '<div class="empty">暂无客户端数据</div>';
      if (note) note.textContent = "";
      return;
    }
    box.innerHTML = rows.map((r) => {
      const total = Number(r.total) || 0;
      const width = Math.max(1.5, total / max * 100);
      const share = (total / grand * 100).toFixed(1);
      const selected = state.clients.has(r.k);
      const action = selected ? "点击取消该客户端筛选" : "点击筛选该客户端";
      const detail = `${r.k} · ${fmt(total)} tokens · ${fmt(r.calls)} 次调用 · 会话 ${fmt(r.conversations)} 个 · ${share}% · ${action}`;
      const color = clientColor(r.k);
      return `<div class="rank-row clickable${selected ? " selected" : ""}" data-client="${esc(r.k)}" data-tip="${esc(detail)}">
        <div class="rank-name"><span class="dot" style="background:${color}"></span><span>${esc(r.k)}</span></div>
        <div class="rank-bar"><i style="width:${width.toFixed(1)}%;background:${color}"></i></div>
        <div class="rank-val">${esc(compact(total))}<small>${esc(compact(r.calls))} 次 · ${share}%</small></div>
      </div>`;
    }).join("");
    box.querySelectorAll(".rank-row.clickable").forEach((row) => {
      row.addEventListener("click", () => {
        const name = row.dataset.client;
        if (state.clients.has(name)) state.clients.delete(name);
        else state.clients.add(name);
        renderClientMenu();
        state.convOffset = 0;
        loadReport();
      });
    });
    if (note) note.textContent = `共 ${rows.length} 个客户端`;
  }

  function renderProjectDist() {
    const box = $("project-dist");
    const note = $("project-note");
    if (!box) return;
    const rows = state.data.by_project || [];
    const { items, total, allCount } = topSlices(rows, "total", 6, (r) => r.k || "（未标注）");
    if (!items.length || !(total > 0)) {
      box.innerHTML = '<div class="empty">当前筛选下暂无项目数据</div>';
      if (note) note.textContent = "";
      return;
    }
    const maxVal = Math.max.apply(null, items.map((it) => it.value).concat([1]));
    const list = items.map((it, i) => {
      const color = it.other ? OTHER_COLOR : (i < PALETTE.length ? PALETTE[i] : OTHER_COLOR);
      const share = it.value / total * 100;
      const row = it.row || {};
      const calls = Number(row.calls) || 0;
      const cost = row.cost_est;
      const key = row.k || MISSING;
      const selected = !it.other && state.project === key;
      const tipBits = [it.name, `${fmt(it.value)} tokens（${share.toFixed(2)}%）`, `${fmt(calls)} 次调用`];
      if (cost != null) tipBits.push("估算 " + moneyExact(cost));
      if (!it.other) tipBits.push(selected ? "点击取消项目筛选" : "点击筛选该项目");
      return `<div class="proj-row${it.other ? "" : " clickable"}${selected ? " selected" : ""}" ${it.other ? "" : `data-proj="${esc(key)}"`} data-tip="${esc(tipBits.join(" · "))}">
        <div class="proj-head">
          <span class="dot" style="background:${color}"></span>
          <span class="proj-name">${esc(projectName(it.name))}</span>
          <span class="proj-pct">${share.toFixed(1)}%</span>
        </div>
        <div class="proj-bar"><i style="width:${(it.value / maxVal * 100).toFixed(1)}%;background:${color}"></i></div>
        <div class="proj-meta"><b>${esc(compact(it.value))}</b> Token${calls ? " · " + esc(compact(calls)) + " 次调用" : ""}${cost != null ? " · " + esc(moneyShort(cost)) : ""}</div>
      </div>`;
    }).join("");
    box.innerHTML = `<div class="project-list">${list}</div>`;
    box.querySelectorAll(".proj-row.clickable").forEach((row) => {
      row.addEventListener("click", () => {
        const path = row.dataset.proj;
        state.project = state.project === path ? "" : path;
        setSelectValue($("project-select"), state.project, projectName(state.project));
        state.convOffset = 0;
        loadReport();
      });
    });
    if (note) note.textContent = `共 ${allCount} 个项目 · Top 6 + 其他`;
  }

  // ---- toast / copy -----------------------------------------------------

  let toastTimer = null;

  function showToast(message) {
    const t = $("toast");
    t.textContent = message;
    t.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => t.classList.add("hidden"), 1600);
  }

  function copyText(text, message) {
    const done = () => showToast(message || "已复制");
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, () => fallbackCopy(text, done));
    } else {
      fallbackCopy(text, done);
    }
  }

  function fallbackCopy(text, done) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand("copy"); done(); } catch (err) { /* ignore */ }
    document.body.removeChild(ta);
  }

  // ---- conversations ----------------------------------------------------

  function renderConversations() {
    const rows = state.data.conversations || [];
    const tbody = $("conv-body");
    const totalCount = Number(state.data.conversations_total != null ? state.data.conversations_total : rows.length);
    const offset = Number(state.data.conversations_offset || 0);
    const limit = Number(state.data.conversations_limit || state.convLimit);
    $("conv-count").textContent = totalCount ? `共 ${fmt(totalCount)} 个会话 · 每页 ${limit} 个` : "";
    $("conv-empty").classList.toggle("hidden", rows.length > 0);
    document.querySelectorAll("[data-csort]").forEach((th) => {
      th.classList.toggle("sorted", th.dataset.csort === state.convSort);
    });
    tbody.innerHTML = rows.map((r) => {
      const models = r.models || [];
      const chips = models.slice(0, 2).map((m) => `<span class="chip model-chip" title="${esc(m || "未知")}">${esc(m || "未知")}</span>`).join("")
        + (models.length > 2 ? `<span class="chip" data-tip="${esc(models.slice(2).join("、"))}">+${models.length - 2}</span>` : "");
      const title = conversationTitle(r);
      const project = r.project_path || r.conversation_project || "";
      const id = String(r.conversation_id);
      const cost = r.cost_est;
      return `<tr class="clickable" data-client="${esc(r.client)}" data-id="${esc(id)}">
        <td class="num" style="text-align:left" data-tip="${esc(fmtFull(r.last_ts))}">${esc(fmtSmartTime(r.last_ts))}</td>
        <td><span class="badge client" style="--badge-color:${clientColor(r.client)}">${esc(r.client)}</span></td>
        <td><div class="conv-title" title="${esc(title)}">${esc(title)}</div><div class="conv-sub copy-id" data-id="${esc(id)}" title="来源 ${esc(r.client)} · 点击复制完整会话 ID：${esc(id)}">${esc(id.slice(0, 18))}${id.length > 18 ? "…" : ""}</div></td>
        <td><div class="path" title="${esc(project)}">${esc(project ? projectName(project) : "—")}</div></td>
        <td><div class="chips">${chips}</div></td>
        <td class="num"><span class="tip-target" data-tip="${esc(fmt(r.calls) + " 次调用")}">${esc(compact(r.calls))}</span></td>
        <td class="num"><b class="tip-target" data-tip="${esc(fmt(r.total) + " tokens")}">${esc(compact(r.total))}</b></td>
        <td class="num">${cost != null ? `<span class="tip-target" data-tip="${esc(moneyExact(cost))}">${esc(moneyShort(cost))}</span>` : "—"}</td>
      </tr>`;
    }).join("");
    const pager = $("conv-pager");
    if (pager) {
      pager.classList.toggle("hidden", totalCount <= limit);
      $("conv-page-info").textContent = totalCount
        ? `第 ${fmt(Math.floor(offset / limit) + 1)} / ${fmt(Math.ceil(totalCount / limit))} 页（${fmt(offset + 1)}–${fmt(Math.min(offset + rows.length, totalCount))} 条）` : "";
      $("conv-prev").disabled = offset <= 0;
      $("conv-next").disabled = offset + rows.length >= totalCount;
    }
    tbody.querySelectorAll("tr.clickable").forEach((tr) => {
      tr.addEventListener("click", () => openDetail(tr.dataset.client, tr.dataset.id));
    });
    tbody.querySelectorAll(".copy-id").forEach((el) => {
      el.addEventListener("click", (ev) => {
        ev.stopPropagation();
        copyText(el.dataset.id, "已复制会话 ID：" + (el.dataset.id.length > 18 ? el.dataset.id.slice(0, 18) + "…" : el.dataset.id));
      });
    });
  }

  async function openDetail(client, id) {
    state.detail = { client: client, id: id };
    await loadDetail(client, id, false);
  }

  async function loadDetail(client, id, silent) {
    const seq = ++state.detailSeq;
    const full = state.detail.full;
    $("detail-scope").textContent = full ? "返回筛选范围" : "查看完整会话";
    const modal = $("detail-modal");
    modal.classList.remove("hidden");
    if (!silent) {
      $("detail-title").textContent = "加载中…";
      $("detail-meta").innerHTML = "";
      $("detail-summary").innerHTML = "";
      $("detail-body").innerHTML = "";
    }
    try {
      const params = full ? new URLSearchParams({ bridge_policy: state.bridge }) : buildParams(false);
      params.set("client", client);
      params.set("id", id);
      const detail = await api("/api/conversation?" + params.toString());
      if (seq !== state.detailSeq) return;
      const conv = detail.conversation || {};
      const calls = detail.calls || [];
      const title = conv.title || ("（未命名）" + String(id).slice(0, 8));
      const project = conv.project_path || (calls[0] && calls[0].project_path) || "";
      $("detail-title").textContent = title;
      $("detail-meta").innerHTML = [
        `<span class="badge client" style="--badge-color:${clientColor(client)}">${esc(client)}</span>`,
        `<span class="conv-sub copy-id" id="detail-copy-id" title="点击复制完整会话 ID">${esc(id)}</span>`,
        project ? `<span class="path" title="${esc(project)}">${esc(projectName(project))}</span>` : "",
      ].join("");
      $("detail-copy-id").addEventListener("click", () => copyText(id, "已复制会话 ID"));
      const totals = calls.reduce((acc, c) => {
        acc.input += c.input_uncached || 0; acc.read += c.cache_read || 0; acc.write += c.cache_write || 0;
        acc.output += c.output || 0; acc.total += c.total || 0; acc.est += c.cost_est || 0;
        if (c.cost_reported) acc.rep += c.cost_reported;
        return acc;
      }, { input: 0, read: 0, write: 0, output: 0, total: 0, est: 0, rep: 0 });
      $("detail-summary").innerHTML = [
        ["调用", fmt(calls.length)], ["合计 Token", fmt(totals.total)], ["未缓存输入", fmt(totals.input)],
        ["缓存读", fmt(totals.read)], ["缓存写", fmt(totals.write)], ["输出", fmt(totals.output)],
        ["估算费用", calls.some((c) => c.cost_est != null) ? money(totals.est) : "—"],
      ].map(([k, v]) => `<div class="detail-pill">${esc(k)}<b>${esc(v)}</b></div>`).join("");
      $("detail-body").innerHTML = calls.map((c) => `<tr>
        <td class="num" style="text-align:left">${esc(fmtFull(c.ts))}</td>
        <td>${esc(c.model || "（未知模型）")}</td>
        <td><span class="badge">${esc(c.agent_role || "main")}</span></td>
        <td class="num">${fmt(c.input_uncached)}</td>
        <td class="num">${fmt(c.cache_read)}</td>
        <td class="num">${fmt(c.cache_write)}</td>
        <td class="num">${fmt(c.output)}</td>
        <td class="num"><b>${fmt(c.total)}</b></td>
        <td class="num">${c.cost_est != null ? money(c.cost_est) : "—"}</td>
      </tr>`).join("") || '<tr><td colspan="9" class="empty">没有调用记录</td></tr>';
    } catch (err) {
      if (silent || seq !== state.detailSeq) return;
      $("detail-title").textContent = "加载失败";
      $("detail-body").innerHTML = `<tr><td colspan="9" class="empty">${esc(err.message)}</td></tr>`;
    }
  }

  function closeDetail() { ++state.detailSeq; state.detail = null; $("detail-modal").classList.add("hidden"); }

  let liveTimer = null;

  async function refreshLive() {
    try {
      await Promise.all([loadMeta(), loadReport()]);
      if (state.detail) await loadDetail(state.detail.client, state.detail.id, true);
      const payload = state.lastLiveInfo || {};
      const files = Number(payload.files_updated) || 0;
      const calls = Number(payload.calls_written) || 0;
      renderSyncState(files || calls ? `刚自动更新 ${files} 个文件 / 重算 ${calls} 条调用` : "已自动更新", true);
    } catch (err) {
      renderSyncState("自动刷新失败：" + err.message);
    }
  }

  function onLiveUpdate(info) {
    if (document.hidden) { state.liveDirty = true; state.lastLiveInfo = info || {}; return; }
    state.lastLiveInfo = info || {};
    clearTimeout(liveTimer);
    liveTimer = setTimeout(refreshLive, 350);
  }

  function connectEvents() {
    if (!window.EventSource) return;
    if (new URLSearchParams(location.search).has("noss")) return; // static snapshot / screenshot mode
    try {
      const es = new EventSource("/api/events");
      es.onopen = () => { state.live = "on"; renderSyncState(); };
      es.onerror = () => { state.live = "off"; renderSyncState(); };
      es.addEventListener("update", (ev) => {
        let info = {};
        try { info = JSON.parse(ev.data || "{}"); } catch (err) { info = {}; }
        onLiveUpdate((info && info.stats) || {});
      });
    } catch (err) {
      state.live = "off";
      renderSyncState();
    }
  }

  async function runSync() {
    const btn = $("btn-sync");
    const label = btn.querySelector(".btn-label");
    btn.disabled = true;
    btn.classList.add("syncing");
    if (label) label.textContent = "同步中…";
    try {
      const result = await api("/api/sync", {
        method: "POST",
        headers: { "X-Techne-Token": TOKEN },
      });
      state.meta = result.meta || state.meta;
      const s = result.stats || {};
      await loadMeta();
      await loadReport();
      const errs = (s.errors || []).length ? ` · ${s.errors.length} 个文件读取失败` : "";
      renderSyncState(`本次更新 ${s.files_updated || 0} 个文件 / ${s.calls_written || 0} 条调用${errs}`, true);
    } catch (err) {
      renderSyncState("同步失败：" + err.message);
    } finally {
      btn.disabled = false;
      btn.classList.remove("syncing");
      if (label) label.textContent = "同步数据";
    }
  }

  function resetFilters() {
    state.range = "all";
    state.from = ""; state.to = "";
    state.clients.clear();
    state.model = ""; state.project = ""; state.bridge = "dedupe"; state.q = "";
    state.convSort = "total"; state.convOffset = 0;
    state.modelSort = { key: "total", dir: "desc" };
    state.modelExpanded = false;
    document.querySelectorAll("#range-seg button").forEach((b) => b.classList.toggle("active", b.dataset.range === "all"));
    $("custom-range").classList.add("hidden");
    document.querySelector(".filters-row").classList.remove("custom-open");
    $("bridge-select").value = "dedupe";
    syncSelectTitle($("bridge-select"));
    setSelectValue($("model-select"), "");
    setSelectValue($("project-select"), "");
    $("conv-search").value = "";
    renderClientMenu();
    loadReport();
  }

  function initDateInputs() {
    const now = new Date();
    const to = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
    const fromDate = new Date(now.getTime() - 6 * 86400000);
    const from = `${fromDate.getFullYear()}-${pad(fromDate.getMonth() + 1)}-${pad(fromDate.getDate())}`;
    $("from-date").value = from;
    $("to-date").value = to;
    state.from = from;
    state.to = to;
  }

  function bindEvents() {
    document.querySelectorAll("#range-seg button").forEach((btn) => {
      btn.addEventListener("click", () => {
        const range = btn.dataset.range;
        const row = btn.closest(".filters-row");
        if (range === "custom") {
          $("custom-range").classList.remove("hidden");
          row.classList.add("custom-open");
        } else {
          $("custom-range").classList.add("hidden");
          row.classList.remove("custom-open");
        }
        state.range = range;
        state.convOffset = 0;
        document.querySelectorAll("#range-seg button").forEach((b) => b.classList.toggle("active", b === btn));
        if (range !== "custom") loadReport();
      });
    });
    $("apply-range").addEventListener("click", () => {
      const from = $("from-date").value;
      const to = $("to-date").value;
      if (!from || !to) return;
      state.from = from; state.to = to;
      state.range = "custom";
      state.convOffset = 0;
      document.querySelectorAll("#range-seg button").forEach((b) => b.classList.toggle("active", b.dataset.range === "custom"));
      $("custom-range").classList.remove("hidden");
      document.querySelector(".filters-row").classList.add("custom-open");
      loadReport();
    });
    $("model-select").addEventListener("change", (e) => { state.model = e.target.value; state.convOffset = 0; syncSelectTitle(e.target); loadReport(); });
    $("project-select").addEventListener("change", (e) => { state.project = e.target.value; state.convOffset = 0; syncSelectTitle(e.target); loadReport(); });
    $("bridge-select").addEventListener("change", (e) => { state.bridge = e.target.value; state.convOffset = 0; syncSelectTitle(e.target); loadReport(); });
    $("btn-reset").addEventListener("click", resetFilters);
    $("btn-sync").addEventListener("click", runSync);
    $("btn-csv").addEventListener("click", () => {
      window.location.href = "/api/export.csv?" + buildParams(true).toString();
    });
    document.querySelectorAll("[data-msort]").forEach((th) => {
      th.addEventListener("click", () => {
        const key = th.dataset.msort;
        const sort = state.modelSort;
        if (sort.key === key) {
          sort.dir = sort.dir === "desc" ? "asc" : "desc";
        } else {
          sort.key = key;
          sort.dir = key === "model" ? "asc" : "desc";
        }
        renderModelTable();
      });
    });
    document.querySelectorAll("[data-csort]").forEach((th) => {
      th.addEventListener("click", () => {
        const key = th.dataset.csort;
        if (state.convSort !== key) {
          state.convSort = key;
          state.convOffset = 0;
          loadReport();
        }
      });
    });
    $("model-toggle").addEventListener("click", () => {
      state.modelExpanded = !state.modelExpanded;
      renderModelTable();
    });
    $("conv-prev").addEventListener("click", () => {
      state.convOffset = Math.max(0, state.convOffset - state.convLimit);
      loadReport();
    });
    $("conv-next").addEventListener("click", () => {
      state.convOffset += state.convLimit;
      loadReport();
    });
    document.querySelectorAll("#metric-seg button").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.metric = btn.dataset.metric;
        document.querySelectorAll("#metric-seg button").forEach((b) => b.classList.toggle("active", b === btn));
        renderChart();
      });
    });
    document.querySelectorAll("#heat-seg button").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.heatMetric = btn.dataset.heat;
        document.querySelectorAll("#heat-seg button").forEach((b) => b.classList.toggle("active", b === btn));
        renderHeatmap();
      });
    });
    document.querySelectorAll("#dist-seg button").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.distMetric = btn.dataset.dist;
        document.querySelectorAll("#dist-seg button").forEach((b) => b.classList.toggle("active", b === btn));
        renderDistributions();
      });
    });
    const search = $("conv-search");
    const onSearch = debounce(() => { state.q = search.value.trim(); state.convOffset = 0; loadReport(); }, 260);
    search.addEventListener("input", onSearch);
    $("view-skills").addEventListener("click", () => switchView(true));
    $("view-overview").addEventListener("click", () => switchView(false));
    $("detail-scope").addEventListener("click", () => {
      const d = state.detail;
      d.full = !d.full;
      loadDetail(d.client, d.id, false);
    });
    $("detail-close").addEventListener("click", closeDetail);
    $("detail-backdrop").addEventListener("click", closeDetail);
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      if (!$("detail-modal").classList.contains("hidden")) closeDetail();
      else if ($("client-select").open) $("client-select").open = false;
    });
    document.querySelector("#client-select").addEventListener("click", (e) => e.stopPropagation());
    document.querySelector("#client-select").addEventListener("toggle", () => {
      if (!$("client-select").open && state.clientMenuDirty) renderClientMenu();
    });
    document.addEventListener("click", () => {
      const details = $("client-select");
      if (details.open) details.open = false;
    });
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden && state.liveDirty) {
        state.liveDirty = false;
        refreshLive();
      }
    });
    const onResize = debounce(() => {
      if (!state.data || state.skillView) return;
      renderChart();
      renderHeatmap();
      renderModelTimeline();
    }, 140);
    window.addEventListener("resize", onResize);
    if (window.ResizeObserver) {
      const ro = new ResizeObserver(onResize);
      ["chart-wrap", "heat-wrap", "model-timeline"].forEach((id) => {
        const el = $(id);
        if (el) ro.observe(el);
      });
    }
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    if (mq && mq.addEventListener) {
      mq.addEventListener("change", () => {
        if (!state.data) return;
        renderChart();
        renderHeatmap();
        renderModelTimeline();
      });
    }
  }

  async function boot() {
    initDateInputs();
    bindFloatTip();
    bindEvents();
    connectEvents();
    try {
      await loadMeta();
      await loadReport();
    } catch (err) {
      $("sync-state").textContent = "初始化失败：" + err.message;
    }
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
