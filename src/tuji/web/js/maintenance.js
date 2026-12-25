import { api } from "./api.js";
import { openModal, showToast } from "./components.js";
import { openViewer } from "./viewer.js";

const MAX_SELECT_TIP = 100;

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function fmtBytes(n) {
  n = Number(n || 0);
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  if (n < 1024 * 1024 * 1024) return (n / (1024 * 1024)).toFixed(2) + " MB";
  return (n / (1024 * 1024 * 1024)).toFixed(2) + " GB";
}

function fmtDay(ts) {
  if (!ts) return "-";
  const d = new Date(Number(ts) * 1000);
  const p = (x) => String(x).padStart(2, "0");
  return `${d.getFullYear()}/${p(d.getMonth() + 1)}/${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

// 会话内视图状态（不写设置表）
const ms = {
  tab: "dup",
  report: null,
  groupKeep: {},      // group_key -> keep_location_id
  checked: {},        // group_key -> Set(location_id)
  thumbMin: 200,      // 同步缩放卡片最小宽度 px
  scanningTid: null,
  scanTimer: null,
  missing: null,
  stats: null,
  hooks: {},
};

export function renderMaintenanceView(opts = {}) {
  ms.hooks = opts || {};
  renderShell();
  if (ms.tab === "dup") loadDupTab();
  else if (ms.tab === "space") loadSpaceTab();
  else loadMissingTab();
}

function renderShell() {
  const vr = document.getElementById("view-root");
  vr.innerHTML = `
    <div class="maint-wrap" style="--dup-card-min:${ms.thumbMin}px">
      <div class="chip-row maint-tab-row">
        <button type="button" class="chip ${ms.tab === "dup" ? "active" : ""}" data-mtab="dup">重复副本对比</button>
        <button type="button" class="chip ${ms.tab === "space" ? "active" : ""}" data-mtab="space">空间与容量</button>
        <button type="button" class="chip ${ms.tab === "missing" ? "active" : ""}" data-mtab="missing">失效位置与重关联</button>
      </div>
      <div id="maint-body"></div>
    </div>`;
  vr.querySelectorAll("[data-mtab]").forEach((b) => {
    b.onclick = () => {
      if (ms.tab === b.getAttribute("data-mtab")) return;
      stopScanPolling(false);
      ms.tab = b.getAttribute("data-mtab");
      renderShell();
      if (ms.tab === "dup") loadDupTab();
      else if (ms.tab === "space") loadSpaceTab();
      else loadMissingTab();
    };
  });
}

function bodyEl() {
  return document.getElementById("maint-body");
}

// ================= Tab 1：重复副本对比 =================

async function loadDupTab() {
  renderDupChrome();
  try {
    const rep = await api.dedupReport();
    if (ms.tab !== "dup") return;
    ms.report = rep;
    applyDefaultSelections(rep, true);
    renderDupResults();
    if (rep.is_scanning) resumeActiveDedupTask();
  } catch (e) {
    showToast("读取重复检测报告失败：" + e.message);
  }
}

function renderDupChrome() {
  const body = bodyEl();
  if (!body) return;
  body.innerHTML = `
    <section class="settings-section maint-intro-card">
      <div style="display:flex;justify-content:space-between;gap:16px;flex-wrap:wrap;align-items:flex-start">
        <div style="max-width:760px">
          <h2 style="margin:0 0 6px;font-size:16px">完全重复副本检测</h2>
          <p style="margin:0;color:var(--text-secondary);font-size:13px;line-height:1.65">
            只读分析：先按文件大小预筛，再计算 SHA-256 并逐字节核对；自动区分<strong>独立副本</strong>与<strong>同一物理文件（硬链接/路径别名）</strong>，后者删除单一别名不释放磁盘空间，不计入可释放收益。<br>
            原图绝不移动、改名或永久删除；感知相似候选当前未纳入本阶段范围（避免把相似截图误判为可删）。
          </p>
        </div>
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
          <button class="btn btn-primary" id="dup-start-btn" type="button">开始检测重复</button>
          <button class="btn btn-secondary" id="dup-cancel-btn" type="button" style="display:none">取消检测</button>
        </div>
      </div>
      <div id="dup-progress-box" style="display:none;margin-top:14px">
        <div class="maint-progress-track"><div id="dup-progress-bar" class="maint-progress-bar" style="width:0%"></div></div>
        <div id="dup-progress-text" style="font-size:12px;color:var(--text-secondary);margin-top:6px">正在准备…</div>
      </div>
      <div style="display:flex;align-items:center;gap:10px;margin-top:14px;flex-wrap:wrap">
        <label for="dup-zoom-range" style="font-size:12.5px;color:var(--text-secondary)">对比图同步缩放</label>
        <input type="range" id="dup-zoom-range" min="140" max="320" step="10" value="${ms.thumbMin}">
        <span id="dup-zoom-label" style="font-size:12.5px;color:var(--text-secondary);min-width:44px">${ms.thumbMin}px</span>
        <span style="font-size:12px;color:var(--text-tertiary)">（拖动滑块整页对比缩略图同步缩放，不重新读盘）</span>
      </div>
    </section>
    <div id="dup-summary-slot"></div>
    <div id="dup-groups-slot"><div class="loading-block" style="padding:24px 4px">正在读取已有检测结果…</div></div>`;

  document.getElementById("dup-start-btn").onclick = () => startDupScanFlow();
  document.getElementById("dup-cancel-btn").onclick = () => cancelDupScanFlow();
  const zr = document.getElementById("dup-zoom-range");
  zr.oninput = () => {
    ms.thumbMin = Number(zr.value);
    document.getElementById("dup-zoom-label").textContent = ms.thumbMin + "px";
    const wrap = vrQueryMaintWrap();
    if (wrap) wrap.style.setProperty("--dup-card-min", ms.thumbMin + "px");
  };
}

function vrQueryMaintWrap() {
  return document.querySelector("#view-root .maint-wrap");
}

function applyDefaultSelections(rep, resetAll) {
  if (!rep || !rep.has_result) return;
  for (const g of rep.groups) {
    if (resetAll || !ms.groupKeep[g.group_key] || !g.members.some((m) => m.location_id === ms.groupKeep[g.group_key])) {
      ms.groupKeep[g.group_key] = g.suggested_keep_location_id;
    }
    const keepId = ms.groupKeep[g.group_key];
    if (resetAll || !ms.checked[g.group_key]) {
      // 默认只勾选干净独立副本（无硬链接、非同一物理文件别名），硬链接多路径需用户手动勾选
      ms.checked[g.group_key] = new Set(
        g.members.filter((m) => m.location_id !== keepId && m.clean_independent).map((m) => m.location_id)
      );
    } else {
      // 保留项或已不存在的项从勾选集合剔除
      const validIds = new Set(g.members.filter((m) => m.location_id !== keepId).map((m) => m.location_id));
      ms.checked[g.group_key] = new Set([...ms.checked[g.group_key]].filter((id) => validIds.has(id)));
    }
  }
}

function renderDupResults() {
  const sumSlot = document.getElementById("dup-summary-slot");
  const gSlot = document.getElementById("dup-groups-slot");
  const rep = ms.report;
  if (!sumSlot || !gSlot || ms.tab !== "dup") return;

  if (!rep || !rep.has_result) {
    sumSlot.innerHTML = "";
    gSlot.innerHTML = `
      <section class="info-card" style="margin-top:14px">
        <h2>还没有重复检测报告</h2>
        <p>点击上方「开始检测重复」，对已接入且当前在线的来源目录做只读完全重复分析。正式图库为空时结果也会为空，不会显示模拟数据。</p>
      </section>`;
    return;
  }

  const staleCount = (rep.stale_group_keys || []).length;
  sumSlot.innerHTML = `
    ${staleCount > 0 ? `<div class="maint-warn-banner">有 ${staleCount} 个重复组的文件自上次检测后已被修改或移走（结果过期），已暂时禁用这些组的勾选；点击「开始检测重复」重新检测即可刷新。 </div>` : ""}
    <div class="maint-stat-grid">
      <div class="maint-stat-card"><div class="ms-label">完全重复组</div><div class="ms-value" id="dup-stat-groups">${rep.group_count}</div><div class="ms-sub">涉及 ${rep.duplicate_member_count} 个索引位置</div></div>
      <div class="maint-stat-card"><div class="ms-label">估算可释放空间上限</div><div class="ms-value">${fmtBytes(rep.est_reclaimable_bytes)}</div><div class="ms-sub">按每组保留 1 个物理副本估算，非实际已释放值</div></div>
      <div class="maint-stat-card"><div class="ms-label">当前勾选待移入回收站</div><div class="ms-value" id="dup-sel-bytes-top">—</div><div class="ms-sub">需你在确认清单后执行；清空回收站后才释放空间</div></div>
      <div class="maint-stat-card"><div class="ms-label">逻辑容量 vs 物理占用</div><div class="ms-value" style="font-size:16px">${fmtBytes(rep.logical_total_bytes)} / ${fmtBytes(rep.physical_total_bytes)}</div><div class="ms-sub">逻辑按索引位置累加，物理按独立物理文件去重</div></div>
    </div>
    ${rep.alias_group_count ? `<div style="font-size:12.5px;color:var(--text-secondary);margin:8px 2px 0">另有 ${rep.alias_group_count} 组属于「同一物理文件的多个路径/硬链接」（见页面底部单独列表），不计入可释放空间。</div>` : ""}
    <div style="font-size:11.5px;color:var(--text-tertiary);margin-top:6px">本次检测耗时 ${rep.elapsed_ms} ms · 大小预筛候选 ${rep.size_candidate_files} 张（实算哈希 ${rep.hashed_files}，命中缓存 ${rep.hash_cache_hits}）· 时间：${fmtDay(rep.generated_at)}</div>`;

  const groupsHtml = rep.groups.length
    ? renderDupGroupsHtml(rep)
    : `<section class="info-card" style="margin-top:14px"><h2>没有发现完全重复的截图</h2><p>当前在线来源中没有字节内容完全相同的独立副本组。相似构图或同场景连拍不属于本阶段的完全哈希去重范围。</p></section>`;

  const aliasHtml = rep.alias_groups.length
    ? `<section class="settings-section" style="margin-top:18px"><div class="settings-section-title">同一物理文件的多个路径 / 硬链接（仅提示，默认不清理）</div>
        <p style="font-size:12.5px;color:var(--text-secondary);margin:4px 0 10px;line-height:1.6">下面各组里的多个路径指向同一份物理文件（同一个磁盘文件编号），删除其中一个路径不会释放这份文件的空间。若只是想清理多余的图库索引路径，请从「来源管理」调整来源重叠，或在资源管理器手动处理链接关系。</p>
        ${rep.alias_groups.map((g) => `<div class="dedup-alias-row"><strong>${esc(g.members[0]?.title || "")}</strong><span style="color:var(--text-secondary);font-size:12px">${g.member_count} 个路径指向同一物理文件 · 单份 ${fmtBytes(g.file_size)}</span><div class="dup-path-list">${g.members.map((m) => `<div>${esc(m.abs_path)}</div>`).join("")}</div></div>`).join("")}
      </section>`
    : "";

  gSlot.innerHTML = groupsHtml + aliasHtml;
  bindDupGroupEvents(rep);
  updateSelectionSummary();
}

function renderDupGroupsHtml(rep) {
  return `<div class="dedup-action-bar">
      <div style="font-size:13px;font-weight:600" id="dup-selected-summary">已选 0 张</div>
      <div style="display:flex;gap:8px;align-items:center">
        <button class="btn btn-secondary btn-sm" id="dup-clear-sel-btn" type="button">清空全部勾选</button>
        <button class="btn btn-danger btn-sm" id="dup-delete-selected-btn" type="button">移入回收站…</button>
      </div>
    </div>` + rep.groups.map((g, idx) => {
      const isStale = !!g.stale;
      const cards = g.members.map((m) => {
        const isKeep = m.location_id === ms.groupKeep[g.group_key];
        const checked = (ms.checked[g.group_key] || new Set()).has(m.location_id);
        const extraTag = m.cluster_member_count > 1 ? "同物理多路径" : m.nlink > 1 ? `硬链接数 ${m.nlink}` : "";
        return `<article class="dedup-member ${isKeep ? "is-keep" : ""}" data-dup-member="${m.location_id}" data-group-key="${esc(g.group_key)}">
          <div class="dm-media">
            <img src="${esc(m.thumb_url)}" alt="${esc(m.title)}" loading="lazy">
            <label class="dm-check-wrap" title="${isKeep ? "当前保留项不可勾选删除；可先改设其它项为保留" : "勾选后移入回收站候选"}">
              <input type="checkbox" class="dm-check" data-loc="${m.location_id}" data-gk="${esc(g.group_key)}" ${checked && !isKeep && !isStale ? "checked" : ""} ${isKeep || isStale ? "disabled" : ""}>
            </label>
            ${isKeep ? `<span class="dm-keep-badge">保留项</span>` : ""}
            ${extraTag ? `<span class="dm-tag-badge">${esc(extraTag)}</span>` : ""}
          </div>
          <div class="dm-body">
            <div class="dm-title" title="${esc(m.title)}">${esc(m.title)}</div>
            <div class="dm-meta">${m.width} × ${m.height} · ${fmtBytes(m.file_size)}</div>
            <div class="dm-meta">${esc(m.source_label)} · ${fmtDay(m.sort_time)}</div>
            <div class="dm-path" title="${esc(m.abs_path)}">${esc(m.abs_path)}</div>
          </div>
          <div class="dm-actions">
            <button type="button" class="btn btn-secondary btn-sm dm-keep-btn" data-keep-loc="${m.location_id}" data-keep-gk="${esc(g.group_key)}" ${isKeep ? "disabled" : ""}>${isKeep ? "当前保留" : "设为保留"}</button>
            <button type="button" class="btn btn-secondary btn-sm dm-view-btn" data-view-loc="${m.location_id}" data-gk="${esc(g.group_key)}">看大图</button>
          </div>
        </article>`;
      }).join("");
      return `<section class="dedup-group ${isStale ? "is-stale" : ""}" data-dup-group="${esc(g.group_key)}">
        <div class="dg-head">
          <div>
            <strong>重复组 #${idx + 1}</strong>
            <span style="color:var(--text-secondary);font-size:12.5px;margin-left:8px">${g.member_count} 个位置 · ${g.cluster_count} 个独立物理副本 · 单份 ${fmtBytes(g.file_size)}</span>
            ${isStale ? `<span class="dm-inline-warn">文件已变动，需重新检测</span>` : ""}
          </div>
          <div style="display:flex;gap:6px">
            <button class="btn btn-secondary btn-sm" data-group-sel-all="${esc(g.group_key)}" type="button" ${isStale ? "disabled" : ""}>勾选可删副本</button>
            <button class="btn btn-secondary btn-sm" data-group-sel-none="${esc(g.group_key)}" type="button">本组不勾</button>
          </div>
        </div>
        ${g.note ? `<div class="dg-note">${esc(g.note)}</div>` : ""}
        <div class="dg-members">${cards}</div>
      </section>`;
    }).join("");
}

function bindDupGroupEvents(rep) {
  const slot = document.getElementById("dup-groups-slot");
  if (!slot) return;
  const clearBtn = document.getElementById("dup-clear-sel-btn");
  if (clearBtn) clearBtn.onclick = () => {
    Object.keys(ms.checked).forEach((k) => { ms.checked[k] = new Set(); });
    syncCheckboxDom(slot);
    updateSelectionSummary();
  };
  const delBtn = document.getElementById("dup-delete-selected-btn");
  if (delBtn) delBtn.onclick = () => runBatchDeleteFlow();

  slot.querySelectorAll("[data-group-sel-all]").forEach((b) => {
    b.onclick = () => {
      const gk = b.getAttribute("data-group-sel-all");
      const g = rep.groups.find((x) => x.group_key === gk);
      const keep = ms.groupKeep[gk];
      ms.checked[gk] = new Set(g.members.filter((m) => m.location_id !== keep && m.clean_independent).map((m) => m.location_id));
      syncCheckboxDom(slot);
      updateSelectionSummary();
    };
  });
  slot.querySelectorAll("[data-group-sel-none]").forEach((b) => {
    b.onclick = () => {
      const gk = b.getAttribute("data-group-sel-none");
      ms.checked[gk] = new Set();
      syncCheckboxDom(slot);
      updateSelectionSummary();
    };
  });
  slot.querySelectorAll(".dm-check").forEach((inp) => {
    inp.onchange = () => {
      const gk = inp.getAttribute("data-gk");
      const lid = Number(inp.getAttribute("data-loc"));
      if (!ms.checked[gk]) ms.checked[gk] = new Set();
      if (inp.checked) {
        // 同一组绝不可同时选中保留项
        if (lid === ms.groupKeep[gk]) { inp.checked = false; return; }
        ms.checked[gk].add(lid);
      } else {
        ms.checked[gk].delete(lid);
      }
      syncCardVisual(inp.closest(".dedup-member"), inp.checked);
      updateSelectionSummary();
    };
  });
  slot.querySelectorAll(".dm-keep-btn").forEach((btn) => {
    btn.onclick = () => {
      const gk = btn.getAttribute("data-keep-gk");
      const lid = Number(btn.getAttribute("data-keep-loc"));
      ms.groupKeep[gk] = lid;
      // 新保留项绝不能留在勾选集合里；默认把其它干净独立副本纳入勾选保持操作连贯
      const g = rep.groups.find((x) => x.group_key === gk);
      ms.checked[gk] = new Set(g.members.filter((m) => m.location_id !== lid && m.clean_independent).map((m) => m.location_id));
      renderDupResults();
    };
  });
  slot.querySelectorAll(".dm-view-btn").forEach((btn) => {
    btn.onclick = () => {
      const gk = btn.getAttribute("data-gk");
      const lid = Number(btn.getAttribute("data-view-loc"));
      const g = rep.groups.find((x) => x.group_key === gk);
      const items = g.members.map((m) => ({ location_id: m.location_id, title: m.title, thumb_url: m.thumb_url }));
      const index = Math.max(0, items.findIndex((x) => x.location_id === lid));
      openViewer({ items, index, withInspector: true });
    };
  });
  syncCheckboxDom(slot);
}

function syncCardVisual(card, checked) {
  if (card) card.classList.toggle("is-checked", !!checked);
}

function syncCheckboxDom(slot) {
  slot.querySelectorAll(".dedup-member").forEach((card) => {
    const cb = card.querySelector(".dm-check");
    const on = cb && cb.checked && !cb.disabled;
    card.classList.toggle("is-checked", !!on);
    card.classList.toggle("is-keep", !!(cb && cb.disabled && card.querySelector(".dm-keep-badge")));
  });
}

function computeSelection() {
  const groupsPayload = [];
  let totalCount = 0;
  let totalBytes = 0;
  if (!ms.report || !ms.report.groups) return { groupsPayload, totalCount, totalBytes };
  for (const g of ms.report.groups) {
    if (g.stale) continue;
    const keep = ms.groupKeep[g.group_key];
    const set = ms.checked[g.group_key] || new Set();
    const delIds = [...set].filter((id) => id !== keep && g.members.some((m) => m.location_id === id));
    if (delIds.length) {
      groupsPayload.push({ group_key: g.group_key, keep_location_id: keep, delete_location_ids: delIds });
      totalCount += delIds.length;
      totalBytes += delIds.length * g.file_size;
    }
  }
  return { groupsPayload, totalCount, totalBytes };
}

function updateSelectionSummary() {
  const { totalCount, totalBytes } = computeSelection();
  const el = document.getElementById("dup-selected-summary");
  if (el) el.textContent = `已选 ${totalCount} 张 · 约 ${fmtBytes(totalBytes)}`;
  const topEl = document.getElementById("dup-sel-bytes-top");
  if (topEl) topEl.textContent = fmtBytes(totalBytes);
  const btn = document.getElementById("dup-delete-selected-btn");
  if (btn) {
    btn.disabled = totalCount === 0;
    btn.textContent = totalCount > 0 ? `移入回收站（已选 ${totalCount} 张）…` : "移入回收站…";
  }
}

// ---------------- 检测任务进度与取消 ----------------

function stopScanPolling(clearBar = false) {
  if (ms.scanTimer) { clearInterval(ms.scanTimer); ms.scanTimer = null; }
  if (clearBar) {
    const box = document.getElementById("dup-progress-box");
    if (box) box.style.display = "none";
    const sBtn = document.getElementById("dup-start-btn");
    if (sBtn) { sBtn.disabled = false; sBtn.textContent = "开始检测重复"; }
    const cBtn = document.getElementById("dup-cancel-btn");
    if (cBtn) cBtn.style.display = "none";
  }
}

function resumeActiveDedupTask() {
  api.activeTasks().then((d) => {
    const t = (d.tasks || []).find((x) => x.kind === "dedup");
    if (t) trackDedupTask(t.task_id);
  }).catch(() => {});
}

async function startDupScanFlow() {
  if (ms.tab !== "dup") return;
  try {
    const r = await api.startDedupScan();
    trackDedupTask(r.task_id);
  } catch (e) {
    showToast("启动重复检测失败：" + e.message);
  }
}

function trackDedupTask(tid) {
  stopScanPolling(false);
  ms.scanningTid = tid;
  const box = document.getElementById("dup-progress-box");
  const sBtn = document.getElementById("dup-start-btn");
  const cBtn = document.getElementById("dup-cancel-btn");
  if (box) box.style.display = "block";
  if (sBtn) { sBtn.disabled = true; sBtn.textContent = "正在检测…"; }
  if (cBtn) cBtn.style.display = "inline-block";

  const tick = async () => {
    if (ms.tab !== "dup") { stopScanPolling(false); return; }
    try {
      const t = await api.taskDetail(tid);
      const pct = t.total_hint ? Math.min(100, Math.round((t.processed / t.total_hint) * 100)) : 8;
      const bar = document.getElementById("dup-progress-bar");
      const txt = document.getElementById("dup-progress-text");
      if (bar) bar.style.width = pct + "%";
      if (txt) txt.textContent = `${t.message || "处理中"}（${t.processed}${t.total_hint != null ? "/" + t.total_hint : ""}）`;
      if (["done", "cancelled", "failed"].includes(t.state)) {
        stopScanPolling(true);
        ms.scanningTid = null;
        if (t.state === "done") showToast(t.message || "重复检测完成");
        else showToast(t.message || "重复检测已结束");
        const rep = await api.dedupReport();
        ms.report = rep;
        applyDefaultSelections(rep, true);
        renderDupResults();
      }
    } catch (e) {
      stopScanPolling(true);
      showToast("查询检测进度失败：" + e.message);
    }
  };
  tick();
  ms.scanTimer = setInterval(tick, 350);
}

async function cancelDupScanFlow() {
  if (!ms.scanningTid) return;
  try {
    await api.cancelTask(ms.scanningTid);
    const txt = document.getElementById("dup-progress-text");
    if (txt) txt.textContent = "正在安全停止检测（已算哈希将缓存供下次加速）…";
  } catch (e) {
    showToast("取消失败：" + e.message);
  }
}

// ---------------- 批量入回收站两步流程 ----------------

async function runBatchDeleteFlow() {
  const { groupsPayload, totalCount } = computeSelection();
  if (!totalCount || !groupsPayload.length) return;
  if (totalCount > MAX_SELECT_TIP) {
    showToast(`单次最多确认 ${MAX_SELECT_TIP} 张，请先处理一部分（当前已选 ${totalCount} 张）`);
    return;
  }
  showToast("正在预检回收站可用性、保留项与文件内容一致性…");
  let pf;
  try {
    pf = await api.dedupPreflight(groupsPayload);
  } catch (e) {
    openModal({ title: "批量删除预检未通过", contentEl: buildTextBlock(e.message || String(e)), wide: true, buttons: [{ label: "知道了", style: "primary" }] });
    return;
  }
  openDupConfirmModal(pf);
}

function buildTextBlock(text) {
  const d = document.createElement("div");
  d.innerHTML = `<p style="font-size:13.5px;line-height:1.7;margin:0;color:var(--text-primary)">${esc(text)}</p>`;
  return d;
}

function openDupConfirmModal(pf) {
  const wrap = document.createElement("div");
  const findTitle = (locId) => {
    for (const g of (ms.report?.groups || [])) {
      const m = g.members.find((x) => x.location_id === locId);
      if (m) return m.title;
    }
    return "#" + locId;
  };
  const readyRows = pf.ready.map((it) => `<div class="dup-cf-row">
      <img src="${esc(it.thumb_url)}" alt="">
      <div style="min-width:0;flex:1">
        <div style="font-weight:600;font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(it.title)}</div>
        <div style="font-size:11.5px;color:var(--text-secondary);word-break:break-all">${esc(it.abs_path)}</div>
        <div style="font-size:11px;color:var(--text-tertiary)">大小 ${fmtBytes(it.file_size)} · 对应保留项：${esc(findTitle(it.keep_location_id))}</div>
      </div>
    </div>`).join("");
  const skipHtml = pf.skipped_count > 0
    ? `<div class="maint-warn-banner" style="margin-top:12px;margin-bottom:0"><strong>以下 ${pf.skipped_count} 项预检未通过，将自动跳过不会删除：</strong><ul style="margin:6px 0 0;padding-left:18px;font-size:12px;line-height:1.6">${pf.skipped.slice(0, 30).map((s) => `<li>${esc(findTitle(s.location_id))} — ${esc(s.reason)}</li>`).join("")}${pf.skipped.length > 30 ? `<li>另有 ${pf.skipped.length - 30} 项未逐一展开…</li>` : ""}</ul></div>`
    : "";

  wrap.innerHTML = `
    <div style="font-size:13.5px;margin-bottom:10px">本次将从图库磁盘原位置移入系统回收站 <strong>${pf.ready_count} 张</strong>（合计 ${fmtBytes(pf.ready_bytes)}）；其中无硬链接的干净独立副本估算约 <strong>${fmtBytes(pf.est_release_bytes)}</strong>。</div>
    <div class="delete-safety-note"><strong>恢复边界与磁盘空间说明：</strong>文件会进入 Windows 系统回收站，可在回收站中右键「还原」回到原位置；但在清空回收站之前，文件依然占用磁盘空间，<strong>只有清空回收站后才真正释放空间</strong>。一旦清空回收站，图迹无法帮你找回。全程仅调用系统回收站接口，绝不永久直删；每组强制保留的「保留项」不在待删清单中。</div>
    ${skipHtml}
    ${pf.ready_count > 0 ? `<div class="dup-cf-list" style="margin-top:12px;max-height:260px;overflow:auto;border:1px solid var(--separator);border-radius:10px;padding:8px;display:flex;flex-direction:column;gap:8px">${readyRows}</div>` : `<p style="color:var(--text-secondary);font-size:13px;margin-top:12px">没有通过预检的可执行项，本次不会执行任何删除。</p>`}
    <div id="dup-cf-err" style="color:var(--danger);font-size:12.5px;margin-top:8px"></div>`;

  const buttons = [{ label: pf.ready_count > 0 ? "取消" : "知道了" }];
  if (pf.ready_count > 0) {
    buttons.push({
      label: `确认移入回收站（${pf.ready_count} 张）`,
      style: "danger",
      id: "dup-confirm-run",
      closeOnClick: false,
      onClick: async (cardEl, h) => {
        const errBox = cardEl.querySelector("#dup-cf-err");
        errBox.textContent = "";
        const btn = cardEl.querySelector("#dup-confirm-run");
        if (btn) { btn.disabled = true; btn.textContent = "正在逐项移入回收站…"; }
        try {
          const items = pf.ready.map((x) => ({
            location_id: x.location_id,
            keep_location_id: x.keep_location_id,
            delete_token: x.delete_token,
          }));
          const res = await api.dedupConfirm(items);
          h.close();
          openModal({
            title: `回收站移入结果：成功 ${res.success_count} 项 / 未执行 ${res.fail_count} 项`,
            contentEl: buildResultBlock(res),
            wide: true,
            buttons: [{ label: "知道了", style: "primary" }],
          });
          if (typeof ms.hooks.onLibraryChanged === "function") ms.hooks.onLibraryChanged();
          // 自动后台重扫一次刷新分组（未变动文件命中哈希缓存，很快）
          setTimeout(() => { if (ms.tab === "dup") startDupScanFlow(); }, 350);
        } catch (e) {
          h.close();
          openModal({
            title: "本次回收站操作未完成（已安全停止）",
            contentEl: buildTextBlock((e.message || String(e)) + "。删除凭证为一次性凭证，不会继续沿用旧凭证；请重新预检生成新凭证后再确认。"),
            wide: true,
            buttons: [
              { label: "暂不处理" },
              { label: "重新预检并确认", style: "primary", onClick: () => { setTimeout(() => runBatchDeleteFlow(), 60); } },
            ],
          });
          return false;
        }
      },
    });
  }
  openModal({ title: "确认将所选重复副本移入系统回收站？", contentEl: wrap, wide: true, buttons });
}

function buildResultBlock(res) {
  const d = document.createElement("div");
  d.innerHTML = `
    <p style="font-size:12.5px;color:var(--text-secondary);margin:0 0 10px;line-height:1.6">${esc(res.note)}</p>
    <div style="max-height:300px;overflow:auto;display:flex;flex-direction:column;gap:6px">
      ${res.results.map((r) => `<div style="display:flex;gap:8px;align-items:flex-start;font-size:12.5px;padding:7px 9px;border-radius:8px;background:${r.ok ? "var(--bg-subtle)" : "var(--danger-bg)"}">
        <strong style="color:${r.ok ? "var(--success)" : "var(--danger)"};flex-shrink:0">${r.ok ? "已入回收站" : "未删除"}</strong>
        <span style="min-width:0;word-break:break-all"><strong>${esc(r.title)}</strong>${r.ok ? "" : " — " + esc(r.message)}</span>
      </div>`).join("")}
    </div>`;
  return d;
}

// ================= Tab 2：空间与容量 =================

async function loadSpaceTab() {
  const body = bodyEl();
  if (!body) return;
  body.innerHTML = `<div class="loading-block" style="padding:24px 4px">正在统计来源、游戏、格式与缓存容量…</div>`;
  try {
    const s = await api.maintenanceStats();
    if (ms.tab !== "space") return;
    ms.stats = s;
    renderSpaceTab(s);
  } catch (e) {
    body.innerHTML = `<section class="info-card"><h2>空间统计读取失败</h2><p>${esc(e.message)}</p></section>`;
  }
}

function barRowsHtml(items, labelFn, subFn, bytesFn) {
  const maxB = Math.max(1, ...items.map((x) => Number(bytesFn(x) || 0)));
  return items.map((it) => {
    const w = Math.max(2, Math.round((Number(bytesFn(it) || 0) / maxB) * 100));
    return `<div class="space-row">
      <div style="min-width:0;flex:1">
        <div style="display:flex;justify-content:space-between;gap:12px;font-size:13px"><span style="font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(labelFn(it))}</span><strong style="flex-shrink:0;font-variant-numeric:tabular-nums">${fmtBytes(bytesFn(it))}</strong></div>
        <div class="space-bar-track"><div class="space-bar-fill" style="width:${w}%"></div></div>
        <div style="font-size:11.5px;color:var(--text-tertiary)">${esc(subFn(it))}</div>
      </div>
    </div>`;
  }).join("") || `<div style="font-size:12.5px;color:var(--text-tertiary);padding:8px 0">暂无统计数据</div>`;
}

function renderSpaceTab(s) {
  const body = bodyEl();
  const maxCols = `来源容量合计按在线位置统计；逻辑总容量 ${fmtBytes(s.logical_total_bytes)}，按物理文件去重后约 ${fmtBytes(s.physical_total_bytes)}（${s.physical_file_count} 个物理文件，对应 ${s.logical_location_count} 个索引位置）。`;
  body.innerHTML = `
    <div class="maint-stat-grid">
      <div class="maint-stat-card"><div class="ms-label">索引逻辑容量</div><div class="ms-value">${fmtBytes(s.logical_total_bytes)}</div><div class="ms-sub">${s.logical_location_count} 个在线文件位置累加（含硬链接别名重复计数）</div></div>
      <div class="maint-stat-card"><div class="ms-label">物理文件占用估算</div><div class="ms-value">${fmtBytes(s.physical_total_bytes)}</div><div class="ms-sub">${s.physical_file_count} 个独立物理文件（按磁盘文件编号去重）</div></div>
      <div class="maint-stat-card"><div class="ms-label">缩略图缓存占用</div><div class="ms-value">${fmtBytes(s.cache_bytes)}</div><div class="ms-sub">预算上限 ${s.cache_limit_mb} MB · <a href="#settings" id="space-go-settings" style="color:var(--accent);text-decoration:none">前往设置清理</a></div></div>
      <div class="maint-stat-card"><div class="ms-label">数据库文件与磁盘余量</div><div class="ms-value">${fmtBytes(s.db_file_bytes)}</div><div class="ms-sub">含 SQLite WAL；数据盘可用 ${fmtBytes(s.disk_free_bytes)}</div></div>
    </div>
    <p style="font-size:12px;color:var(--text-tertiary);margin:8px 2px 0">${esc(maxCols)}</p>
    <div class="space-grid-2col">
      <section class="settings-section"><div class="settings-section-title">按来源容量分布</div>${barRowsHtml(s.sources, (x) => x.label + (x.status !== "ok" ? "（离线）" : ""), (x) => `${x.kind === "steam" ? "Steam" : "Snipaste"} · ${x.file_count} 个索引位置（online 标记）`, (x) => x.bytes)}</section>
      <section class="settings-section"><div class="settings-section-title">按游戏 / 归属容量（前 30）</div>${barRowsHtml(s.games, (x) => x.game_name, (x) => `${x.file_count} 个索引位置`, (x) => x.bytes)}</section>
      <section class="settings-section"><div class="settings-section-title">按图片格式统计</div>${barRowsHtml(s.formats, (x) => x.format, (x) => `${x.file_count} 个索引位置`, (x) => x.bytes)}</section>
      <section class="settings-section">
        <div class="settings-section-title">单文件体积最大的 20 张</div>
        <div class="largest-list">${s.largest_files.map((f, i) => `<div class="largest-row">
          <img src="${esc(f.thumb_url)}" alt="" loading="lazy">
          <div style="min-width:0;flex:1">
            <div style="font-weight:600;font-size:12.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(f.title)}</div>
            <div style="font-size:11.5px;color:var(--text-secondary)">${f.width}×${f.height} · ${esc(f.source_label)} · <strong>${fmtBytes(f.file_size)}</strong></div>
          </div>
          <button class="btn btn-secondary btn-sm" data-large-view="${f.location_id}" data-idx="${i}" type="button">看大图</button>
        </div>`).join("") || `<div style="font-size:12.5px;color:var(--text-tertiary)">暂无文件</div>`}</div>
      </section>
    </div>`;
  const goSet = document.getElementById("space-go-settings");
  if (goSet) goSet.onclick = (e) => {
    e.preventDefault();
    if (typeof ms.hooks.onNavigate === "function") ms.hooks.onNavigate("settings");
  };
  body.querySelectorAll("[data-large-view]").forEach((b) => {
    b.onclick = () => {
      const idx = Number(b.getAttribute("data-idx"));
      const items = s.largest_files.map((x) => ({ location_id: x.location_id, title: x.title, thumb_url: x.thumb_url }));
      openViewer({ items, index: idx, withInspector: true });
    };
  });
}

// ================= Tab 3：失效位置与重关联 =================

async function loadMissingTab() {
  const body = bodyEl();
  if (!body) return;
  body.innerHTML = `<div class="loading-block" style="padding:24px 4px">正在检查来源在线状态与文件缺失位置…</div>`;
  try {
    const m = await api.maintenanceMissing();
    if (ms.tab !== "missing") return;
    ms.missing = m;
    renderMissingTab(m);
  } catch (e) {
    body.innerHTML = `<section class="info-card"><h2>读取失败</h2><p>${esc(e.message)}</p></section>`;
  }
}

function renderMissingTab(m) {
  const body = bodyEl();
  const offCards = m.offline_sources.map((s) => `<div class="missing-src-card">
      <div style="flex:1;min-width:0">
        <div style="font-weight:600;font-size:13.5px">${esc(s.label)} <span class="chip" style="pointer-events:none;font-size:11px;padding:2px 8px">来源离线</span></div>
        <div style="font-size:12px;color:var(--text-secondary);word-break:break-all;margin-top:3px">${esc(s.root_path)}</div>
        <div style="font-size:11.5px;color:var(--text-tertiary);margin-top:3px">库内共保留 ${s.total_locations} 个位置索引（原在线 ${s.online_locations}）· 状态 ${esc(s.status)}${s.last_error ? " · " + esc(s.last_error) : ""}</div>
      </div>
      <button class="btn btn-secondary btn-sm" data-rescan-src="${s.source_id}" type="button">重新扫描来源</button>
    </div>`).join("");

  const missRows = m.missing_locations.map((x) => `<div class="missing-file-row">
      <div style="flex:1;min-width:0">
        <div style="font-weight:600;font-size:13px">${esc(x.title)} <span style="font-weight:400;color:var(--text-secondary);font-size:12px">· ${fmtBytes(x.file_size)} · ${x.width}×${x.height} · ${esc(x.source_label)}</span></div>
        <div style="font-size:11.5px;color:var(--text-secondary);word-break:break-all;margin-top:2px">${esc(x.abs_path)}</div>
        <div style="font-size:11.5px;color:${x.db_online === 1 ? "var(--warning)" : "var(--text-tertiary)"};margin-top:2px">${esc(x.reason)}</div>
      </div>
      <button class="btn btn-primary btn-sm" data-relink-loc="${x.location_id}" type="button">预览重新关联</button>
    </div>`).join("");

  body.innerHTML = `
    <section class="settings-section">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:6px">
        <div class="settings-section-title" style="margin:0">1. 来源离线（整个目录/磁盘不可用，原索引完整保留）</div>
        <button class="btn btn-secondary btn-sm" id="missing-refresh-btn" type="button">刷新状态</button>
      </div>
      <p style="font-size:12.5px;color:var(--text-secondary);line-height:1.6;margin:4px 0 10px">来源离线时图迹<strong>不会</strong>把里面的图片当作已删除或缺失；插回硬盘或恢复目录后点「重新扫描来源」即可恢复在线显示。</p>
      ${offCards || `<div style="font-size:13px;color:var(--success);padding:6px 0">当前没有离线的来源目录。</div>`}
    </section>
    <section class="settings-section">
      <div class="settings-section-title">2. 文件缺失（来源目录本身在线，但单个文件不在原路径）</div>
      <p style="font-size:12.5px;color:var(--text-secondary);line-height:1.6;margin:4px 0 10px">
        若你在资源管理器里把截图<strong>移动或改名到了同一来源目录内的其它位置</strong>，可点「预览重新关联」在已授权来源根内查找候选文件；确认后只更新图库索引路径，<strong>软件绝不替你移动原图</strong>，原收藏、游戏归属与元数据全部保留。共检测到 ${m.missing_total_count} 个${m.missing_total_count > 300 ? "（下方仅展示前 300 个）" : ""}。
      </p>
      ${missRows || `<div style="font-size:13px;color:var(--success);padding:6px 0">当前在线来源中没有文件缺失位置。</div>`}
    </section>`;

  document.getElementById("missing-refresh-btn").onclick = () => loadMissingTab();
  body.querySelectorAll("[data-rescan-src]").forEach((b) => {
    b.onclick = async () => {
      const sid = Number(b.getAttribute("data-rescan-src"));
      try {
        await api.scanSource(sid);
        showToast("已发起该来源扫描，若磁盘/目录已恢复将自动更新索引状态");
        b.disabled = true;
        b.textContent = "已发起扫描…";
        setTimeout(() => { if (ms.tab === "missing") loadMissingTab(); }, 3500);
      } catch (e) {
        showToast("发起扫描失败：" + e.message);
      }
    };
  });
  body.querySelectorAll("[data-relink-loc]").forEach((b) => {
    b.onclick = () => openRelinkPreviewFlow(Number(b.getAttribute("data-relink-loc")));
  });
}

async function openRelinkPreviewFlow(locId) {
  showToast("正在该来源目录内查找匹配候选（只读扫描）…");
  let pd;
  try {
    pd = await api.relinkPreview(locId);
  } catch (e) {
    openModal({ title: "暂时无法预览重关联", contentEl: buildTextBlock(e.message || String(e)), wide: true, buttons: [{ label: "知道了", style: "primary" }] });
    return;
  }
  if (!pd.can_relink) {
    openModal({ title: "无需重新关联", contentEl: buildTextBlock(pd.reason || "原文件当前可用"), wide: true, buttons: [{ label: "知道了", style: "primary" }] });
    return;
  }

  let selectedToken = null;
  const wrap = document.createElement("div");
  const nonConflictCount = pd.candidates.filter((c) => !c.conflict).length;
  wrap.innerHTML = `
    <div style="font-size:12.5px;line-height:1.65;margin-bottom:10px">
      <div><strong>缺失的原路径：</strong><span style="word-break:break-all">${esc(pd.old_path)}</span>（${fmtBytes(pd.old_file_size)}）</div>
      <div style="color:var(--text-secondary);margin-top:4px"><strong>匹配依据：</strong>${esc(pd.match_explanation)}</div>
      <div style="color:var(--text-tertiary);font-size:11.5px;margin-top:4px">本次在授权来源根内只读检查了 ${pd.scanned_files} 个图片文件${pd.walk_truncated ? "（达到单次安全上限，目录较大可缩小来源范围后再试）" : ""}，找到 ${pd.candidates.length} 个候选（其中 ${nonConflictCount} 个无索引冲突可选）。</div>
    </div>
    ${nonConflictCount ? `<p style="font-size:12.5px;color:var(--text-secondary);margin:0 0 8px">请点选一个候选卡片后点击底部「确认更新索引路径」：</p>` : `<div class="maint-warn-banner">未找到可直接选用的无冲突候选。${pd.candidates.some((c) => c.conflict) ? "下方标红候选的路径已被其它索引位置占用；也可确认文件是否被移出了本来源目录。" : "该文件可能已被移出当前来源目录或被彻底删除；如果属于已离线的外置盘，请先在「来源离线」区恢复目录后重扫。"}</div>`}
    <div class="relink-cand-grid">
      ${pd.candidates.map((c) => `<div class="relink-cand-card ${c.conflict ? "is-conflict" : ""}" data-cand-card="${esc(c.candidate_token)}">
        <img src="${esc(c.thumb_url)}" alt="候选缩略图" loading="lazy">
        <div style="padding:8px 10px">
          <div style="font-size:12px;font-weight:600;word-break:break-all">${esc(c.abs_path.split(/[\\/]/).pop())}</div>
          <div style="font-size:11px;color:var(--text-secondary);word-break:break-all;margin-top:3px">${esc(c.abs_path)}</div>
          <div style="font-size:11px;color:var(--text-tertiary);margin-top:3px">${c.width}×${c.height} · ${fmtBytes(c.file_size)} · ${c.match_basis === "sha256" ? "SHA-256 完全一致" : (c.match_basis === "name+size+dims" ? "文件名+大小+尺寸" : "大小+尺寸匹配")}${c.other_physical_paths > 0 ? ` · 另有 ${c.other_physical_paths} 个别名路径` : ""}</div>
          ${c.conflict ? `<div style="font-size:11.5px;color:var(--danger);font-weight:600;margin-top:6px">冲突：路径已被索引位置 #${c.conflict_location_id} 占用，不可选</div>` : `<button type="button" class="btn btn-secondary btn-sm relink-pick-btn" data-pick-token="${esc(c.candidate_token)}" style="margin-top:8px;width:100%">选择此候选</button>`}
        </div>
      </div>`).join("")}
    </div>
    <div id="relink-err" style="color:var(--danger);font-size:12.5px;margin-top:8px"></div>`;

  openModal({
    title: "预览重新关联候选（确认前不会修改任何数据）",
    contentEl: wrap,
    wide: true,
    buttons: [
      { label: "取消" },
      {
        label: "确认更新索引路径",
        style: "primary",
        id: "relink-confirm-btn",
        closeOnClick: false,
        onClick: async (cardEl, h) => {
          const errBox = cardEl.querySelector("#relink-err");
          if (!selectedToken) {
            errBox.textContent = "请先点选一个无冲突的候选卡片。";
            return false;
          }
          errBox.textContent = "";
          const btn = cardEl.querySelector("#relink-confirm-btn");
          if (btn) { btn.disabled = true; btn.textContent = "正在核对并更新索引…"; }
          try {
            const r = await api.relinkConfirm(locId, selectedToken);
            h.close();
            showToast(r.message || "已更新索引路径");
            if (typeof ms.hooks.onLibraryChanged === "function") ms.hooks.onLibraryChanged();
            if (ms.tab === "missing") loadMissingTab();
          } catch (e) {
            errBox.textContent = e.message || String(e);
            if (btn) { btn.disabled = false; btn.textContent = "重新确认更新索引路径"; }
            return false;
          }
        },
      },
    ],
  });

  const modalRoot = document.getElementById("modal-root");
  const okBtn = modalRoot.querySelector("#relink-confirm-btn");
  const syncBtnState = () => { if (okBtn) okBtn.disabled = !selectedToken; };
  syncBtnState();
  modalRoot.querySelectorAll("[data-pick-token]").forEach((pb) => {
    pb.onclick = () => {
      selectedToken = pb.getAttribute("data-pick-token");
      modalRoot.querySelectorAll(".relink-cand-card").forEach((c) => c.classList.toggle("is-selected", c.getAttribute("data-cand-card") === selectedToken));
      modalRoot.querySelectorAll(".relink-pick-btn").forEach((b2) => { b2.textContent = b2 === pb ? "已选中此候选" : "选择此候选"; });
      syncBtnState();
    };
  });
  // 点击卡片非按钮区域也可选择无冲突候选
  modalRoot.querySelectorAll(".relink-cand-card:not(.is-conflict)").forEach((card) => {
    card.style.cursor = "pointer";
    card.addEventListener("click", (ev) => {
      if (ev.target.closest("button")) return;
      const btnIn = card.querySelector(".relink-pick-btn");
      if (btnIn) btnIn.click();
    });
  });
}
