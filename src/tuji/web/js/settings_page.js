import { api } from "./api.js";
import { confirmDialog, openModal, showToast } from "./components.js";

const ss = { backups: null, rebuildTid: null, rebuildTimer: null };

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

function segHtml(key, options, currentVal, extraAttrs = "") {
  const btns = options
    .map(
      (o) =>
        `<button type="button" data-set-key="${esc(key)}" data-set-type="${typeof o.val === "number" ? "int" : "str"}" data-set-val="${esc(o.val)}" class="${String(currentVal) === String(o.val) ? "active" : ""}">${esc(o.label)}</button>`
    )
    .join("");
  return `<div class="segmented" ${extraAttrs}>${btns}</div>`;
}

function switchHtml(key, label) {
  return `<button type="button" class="switch" role="switch" aria-label="${esc(label)}" data-set-bool="${esc(key)}"></button>`;
}

function rowHtml(label, desc, controlHtml) {
  return `<div class="setting-row">
    <div class="setting-info"><div class="setting-label">${label}</div><div class="setting-desc">${desc}</div></div>
    <div class="setting-control">${controlHtml}</div>
  </div>`;
}

export function syncSettingsControls(settings, saving, root) {
  if (!root || !settings) return;
  root.querySelectorAll("[data-set-key][data-set-val]").forEach((el) => {
    const k = el.getAttribute("data-set-key");
    el.classList.toggle("active", String(settings[k]) === String(el.getAttribute("data-set-val")));
    el.disabled = Boolean(saving);
  });
  root.querySelectorAll("[data-set-bool]").forEach((el) => {
    const on = Boolean(settings[el.getAttribute("data-set-bool")]);
    el.classList.toggle("on", on);
    el.setAttribute("aria-checked", String(on));
    el.disabled = Boolean(saving);
  });
  root.querySelectorAll("[data-set-range]").forEach((el) => {
    const k = el.getAttribute("data-set-range");
    if (document.activeElement !== el) el.value = String(settings[k]);
    if (k === "thumb_size_px") {
      const lbl = document.getElementById("thumb-size-setting-val");
      if (lbl) lbl.textContent = String(settings[k]) + "px";
    }
  });
}

export function renderSettingsView(ctx) {
  const { state, viewRoot, settings } = { ...ctx, settings: ctx.state.settings };
  if (ss.rebuildTimer && !document.getElementById("rebuild-progress-wrap")) {
    clearInterval(ss.rebuildTimer);
    ss.rebuildTimer = null;
  }
  viewRoot.innerHTML = `
    <div class="settings-wrap">
      <div id="settings-error-slot"></div>

      <section class="settings-section">
        <div style="display:flex;justify-content:space-between;align-items:center;margin:0 4px 8px">
          <h3 class="settings-section-title" style="margin:0">日常 · 外观与浏览</h3>
          <span class="save-status" id="save-status-text">${state.lastSavedAt ? "上次保存于 " + state.lastSavedAt.toLocaleTimeString("zh-CN") : "更改自动保存到本地数据库"}</span>
        </div>
        <div class="settings-group">
          ${rowHtml("主题", "默认浅色优先；选择“跟随系统”将随 Windows 明暗设置自动变化（立即生效，无需重启）。",
            `<div class="segmented" id="theme-seg">${segThemeButtons(settings.theme_choice)}</div>`)}
          ${rowHtml("默认网格密度", "作用于游戏详情、Snipaste 时间线与收藏网格（立即生效）。",
            segHtml("view_mode", [{ val: "immersive", label: "大图" }, { val: "compact", label: "紧凑" }], settings.view_mode))}
          ${rowHtml("缩略图宽度", "与网格顶栏的缩略图滑块双向同步（140–360px，立即生效）。",
            `<div style="display:flex;align-items:center;gap:10px"><input type="range" id="settings-thumb-range" data-set-range="thumb_size_px" min="140" max="360" step="10" value="${settings.thumb_size_px}"><span id="thumb-size-setting-val" style="font-size:12px;color:var(--text-secondary);min-width:40px">${settings.thumb_size_px}px</span></div>`)}
          ${rowHtml("减少动态效果", "开启后关闭界面过渡与加载动画（立即生效）。", switchHtml("reduce_motion", "减少动态效果"))}
          ${rowHtml("默认启动页", "下次启动且地址栏没有指定页面时打开的页面（无需重启当前进程，下次启动生效）。",
            segHtml("default_view", [{ val: "games", label: "游戏库" }, { val: "timeline", label: "Snipaste 时间线" }, { val: "favorites", label: "收藏" }], settings.default_view))}
          ${rowHtml("恢复默认外观", "把主题、密度、缩略图宽度、减少动态与默认启动页恢复默认；保留你的缓存上限、工具栏隐藏秒数和备份目录设置。",
            `<button class="btn btn-secondary" id="reset-appearance-btn" type="button">恢复默认外观…</button>`)}
        </div>
      </section>

      <section class="settings-section">
        <h3 class="settings-section-title">日常 · 启动与退出策略</h3>
        <div class="settings-group">
          ${rowHtml("窗口关闭与常驻策略", "<strong>固定安全策略：</strong>关闭桌面窗口即完全退出程序并停止本地服务；不开机自启、不最小化到托盘后台常驻。此策略不可开启为常驻，保护你的隐私与可控退出。",
            `<span class="chip active" style="pointer-events:none">关窗即退出 · 不自启</span>`)}
          ${rowHtml("启动时自动增量同步", "默认开启：有来源时启动后自动做增量同步。关闭后下次启动不自动全库扫描，仍保留手动扫描与新图实时监听（下次启动生效）。",
            switchHtml("startup_sync_enabled", "启动时自动增量同步"))}
          ${rowHtml("来源与目录设置", "添加/启停来源、开关各来源的实时监听与调整归属绑定在「来源管理」页进行。",
            `<button class="btn btn-secondary" id="settings-go-sources-btn" type="button">前往来源管理</button>`)}
        </div>
      </section>

      <section class="settings-section">
        <h3 class="settings-section-title">高级 · 查看器与性能缓存</h3>
        <div class="settings-group">
          ${rowHtml("查看器工具栏自动隐藏", "沉浸查看器顶/底工具栏闲置多久自动淡出（0 秒为不自动隐藏；信息侧栏打开时常驻）。对下次打开的查看器立即生效。",
            segHtml("viewer_autohide_sec", [{ val: 0, label: "不自动隐藏" }, { val: 3, label: "3 秒" }, { val: 5, label: "5 秒" }], settings.viewer_autohide_sec))}
          ${rowHtml("缩略图缓存预算上限", "默认 1 GB；调低后保存时<strong>立即执行 LRU 淘汰</strong>旧缩略图（只删缓存副本，绝不触碰原图）。",
            segHtml("cache_limit_mb", [{ val: 512, label: "512 MB" }, { val: 1024, label: "1 GB" }, { val: 2048, label: "2 GB" }, { val: 4096, label: "4 GB" }], settings.cache_limit_mb, 'id="cache-limit-seg"'))}
          ${rowHtml("当前缓存占用", "下面三个维护动作边界完全不同、绝不混用。",
            `<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap"><span id="settings-cache-usage" style="font-size:12.5px;color:var(--text-secondary)">${state.storage ? fmtBytes(state.storage.cache_bytes) : "-"}</span><button class="btn btn-secondary btn-sm" id="clear-cache-btn" type="button">1. 清缓存</button></div>`)}
          <div class="setting-row" style="border-top:none;padding-top:0">
            <div class="setting-info"><div class="setting-label">缓存维护动作说明（三选一，互不等价）</div>
              <div class="setting-desc">
                ① <strong>清缓存</strong>：立即删除缩略图缓存文件，之后浏览时按需重新生成，收藏/索引/原图不动。<br>
                ② <strong>后台重建缩略图</strong>：先清空旧缩略图缓存，再在后台逐张预生成 256px 缩略图（有进度条、可随时取消，过程稍占 CPU，绝不碰原图）。<br>
                ③ <strong>重新扫描全部来源</strong>：重新检查来源文件夹更新索引列表（新增/离线文件更新；保留收藏与游戏别名，不删缩略图缓存，原图只读）。<br>
                <span style="color:var(--text-tertiary)">图迹不提供「一键清空数据库/个人数据」按钮，以防误删收藏与别名记录。</span>
              </div>
            </div>
            <div class="setting-control" style="display:flex;gap:8px;flex-wrap:wrap">
              <button class="btn btn-secondary" id="rebuild-thumbs-btn" type="button">2. 后台重建缩略图</button>
              <button class="btn btn-secondary" id="settings-rescan-all-btn" type="button">3. 重新扫描全部来源</button>
            </div>
          </div>
          <div id="rebuild-progress-wrap" class="maint-progress-box" style="display:none;padding:10px 16px;border-top:1px solid var(--separator)">
            <div class="maint-progress-track"><div id="rebuild-progress-bar" class="maint-progress-bar" style="width:0%"></div></div>
            <div style="display:flex;justify-content:space-between;align-items:center;margin-top:6px;gap:10px">
              <span id="rebuild-progress-text" style="font-size:12px;color:var(--text-secondary)">准备中…</span>
              <button class="btn btn-secondary btn-sm" id="rebuild-cancel-btn" type="button">取消重建</button>
            </div>
          </div>
        </div>
      </section>

      <section class="settings-section">
        <h3 class="settings-section-title">高级 · 数据保护（备份、导出与恢复）</h3>
        <div style="font-size:12.5px;color:var(--text-secondary);line-height:1.65;margin:0 4px 10px">
          图迹把三类数据概念严格分开：<strong>① 元数据 JSON 导出</strong>（来源、别名、收藏、索引元数据与设置，不含原图，用于迁移参考）；<strong>② 数据库在线备份</strong>（完整图库 SQLite 数据库一致性快照，含来源配置/索引/收藏/别名/设置）；<strong>③ 原始截图文件</strong>始终留在你的原目录由你自行保管，图迹<strong>不做</strong>原始截图打包 zip 备份，恢复数据库也绝不复制、覆盖或删除任何原始截图。
        </div>
        <div class="settings-group">
          ${rowHtml("常规备份存放目录", `留空使用默认目录 <code>${esc(state.storage ? state.storage.data_dir + "\\backups" : "data/backups")}</code>。可指定其它本机绝对路径（非网络共享路径），保存时会测试可写性。`,
            `<div style="display:flex;gap:6px;flex-wrap:wrap;max-width:360px"><input class="text-input" id="backup-dir-input" style="flex:1;min-width:180px" value="${esc(settings.backup_dir || "")}" placeholder="留空 = 默认 data/backups"><button class="btn btn-secondary btn-sm" id="backup-dir-save-btn" type="button">保存目录</button></div>`)}
          ${rowHtml("常规备份保留份数", "只轮换删除超出份数的本服务常规备份（tuji_backup_*.db）；你在目录里自己放的其它文件绝不动。恢复前的安全备份放在 safety 子目录，永不参与自动轮换。",
            segHtml("backup_keep_count", [{ val: 3, label: "3 份" }, { val: 5, label: "5 份" }, { val: 10, label: "10 份" }], settings.backup_keep_count))}
          <div class="setting-row">
            <div class="setting-info"><div class="setting-label">执行备份与导出</div><div class="setting-desc" id="backup-dir-summary">正在读取备份目录信息…</div></div>
            <div class="setting-control" style="display:flex;gap:8px;flex-wrap:wrap">
              <button class="btn btn-primary" id="create-backup-btn" type="button">立即备份数据库</button>
              <button class="btn btn-secondary" id="export-metadata-btn" type="button">导出元数据 JSON</button>
            </div>
          </div>
          <div id="export-result-slot" style="padding:0 16px 10px"></div>
          <div id="backup-list-slot" style="padding:4px 16px 14px">正在读取备份列表…</div>
        </div>
      </section>

      <section class="settings-section">
        <h3 class="settings-section-title">隐私 · 本地存储、关于与诊断</h3>
        <div class="settings-group"><table class="meta-table"><tbody>
          <tr><td>本地数据目录</td><td id="storage-data-dir">读取中…</td></tr>
          <tr><td>数据存放模式</td><td id="storage-mode">读取中…</td></tr>
          <tr><td>数据库文件大小</td><td id="storage-db-size">读取中…</td></tr>
          <tr><td>缩略图缓存占用</td><td id="storage-cache-size">读取中…</td></tr>
          <tr><td>磁盘可用空间</td><td id="storage-disk-free">读取中…</td></tr>
          <tr><td>后端进程</td><td>PID ${state.pid || "-"} · 版本 ${esc(state.version)}</td></tr>
        </tbody></table></div>
        <div style="margin-top:12px;display:flex;gap:8px;flex-wrap:wrap">
          <button class="btn btn-secondary btn-sm" id="refresh-storage-btn" type="button">刷新存储信息</button>
          <button class="btn btn-secondary btn-sm" id="open-shortcuts-btn" type="button">快捷键速查</button>
          <button class="btn btn-secondary btn-sm" id="open-about-btn" type="button">关于、许可与发布说明</button>
          <button class="btn btn-secondary btn-sm" id="open-diag-btn" type="button">预览并导出脱敏诊断</button>
        </div>
      </section>
    </div>`;

  bindEvents(ctx);
  syncSettingsControls(settings, state.saving, viewRoot);
  ctx.updateStorageDOM();
  ctx.updateErrorBox();
  loadBackups(ctx);
}

function segThemeButtons(cur) {
  return [
    { val: "light", label: "浅色" },
    { val: "dark", label: "深色" },
    { val: "system", label: "跟随系统" },
  ].map((o) => `<button type="button" data-theme-choice="${o.val}" data-set-key="theme_choice" data-set-type="str" data-set-val="${o.val}" class="${cur === o.val ? "active" : ""}">${o.label}</button>`).join("");
}

function bindEvents(ctx) {
  const root = document.getElementById("view-root");
  root.querySelectorAll("[data-set-key][data-set-val]").forEach((el) => {
    el.onclick = async () => {
      const k = el.getAttribute("data-set-key");
      const v = el.getAttribute("data-set-type") === "int" ? Number(el.getAttribute("data-set-val")) : el.getAttribute("data-set-val");
      await ctx.commitPatch({ [k]: v });
      if (k === "cache_limit_mb" && ctx.state.settings.cache_limit_mb === v) {
        await ctx.refreshStorage();
        updateCacheUsageLabel(ctx);
        showToast(`缓存预算已保存为 ${v} MB，已立即按预算清理超限的旧缩略图`);
      }
      if (k === "view_mode" || k === "thumb_size_px") applyGridPrefs(ctx.state);
    };
  });
  root.querySelectorAll("[data-set-bool]").forEach((el) => {
    el.onclick = async () => {
      const k = el.getAttribute("data-set-bool");
      await ctx.commitPatch({ [k]: !ctx.state.settings[k] });
    };
  });
  root.querySelectorAll("[data-set-range]").forEach((el) => {
    el.addEventListener("input", () => {
      const lbl = document.getElementById("thumb-size-setting-val");
      if (lbl) lbl.textContent = el.value + "px";
    });
    el.addEventListener("change", async () => {
      const k = el.getAttribute("data-set-range");
      await ctx.commitPatch({ [k]: Number(el.value) });
      applyGridPrefs(ctx.state);
    });
  });

  document.getElementById("reset-appearance-btn").onclick = async () => {
    const ok = await confirmDialog({
      title: "恢复默认外观设置？",
      message: "主题、网格密度、缩略图宽度、减少动态效果与默认启动页将恢复默认值（缓存上限与备份目录设置保留），并立即保存到本地数据库。",
      confirmLabel: "恢复默认外观",
    });
    if (!ok) return;
    try {
      const keepCache = ctx.state.settings.cache_limit_mb;
      const keepDir = ctx.state.settings.backup_dir;
      await api.resetSettings();
      await api.patchSettings({ cache_limit_mb: keepCache, backup_dir: keepDir });
      ctx.state.settings = await api.settings();
      ctx.state.saveError = "";
      ctx.state.lastSavedAt = new Date();
      ctx.applyTheme();
      applyGridPrefs(ctx.state);
      renderSettingsView(ctx);
      showToast("已恢复默认外观设置（缓存与备份设置已保留）");
    } catch (e) {
      showToast("恢复默认失败：" + e.message);
    }
  };
  document.getElementById("settings-go-sources-btn").onclick = () => ctx.switchView("sources");
  document.getElementById("refresh-storage-btn").onclick = async () => {
    await ctx.refreshStorage();
    updateCacheUsageLabel(ctx);
  };

  document.getElementById("clear-cache-btn").onclick = async () => {
    const ok = await confirmDialog({
      title: "清理缩略图缓存？",
      message: "仅删除图迹缓存目录里的缩略图副本，原图、索引、收藏和设置全部保留；清理后浏览时会按需重新生成缩略图。",
      confirmLabel: "清理缓存",
    });
    if (!ok) return;
    try {
      const d = await api.clearCache();
      await ctx.refreshStorage();
      updateCacheUsageLabel(ctx);
      showToast(`已清理缩略图缓存，释放 ${fmtBytes(d.freed_bytes)}`);
    } catch (e) {
      showToast("清理失败：" + e.message);
    }
  };

  document.getElementById("settings-rescan-all-btn").onclick = async () => {
    try {
      await api.scanAll();
      showToast("已发起全部来源重新扫描（保留收藏与别名，原图只读），右下角可查看进度或取消");
    } catch (e) {
      showToast("发起扫描失败：" + e.message);
    }
  };

  document.getElementById("rebuild-thumbs-btn").onclick = async () => {
    const ok = await confirmDialog({
      title: "后台重建全部缩略图？",
      message: "这会先清空当前所有缩略图缓存副本，再对全部在线索引图片逐张预生成 256px 缩略图。过程会在后台运行并显示进度，可随时取消；绝不移动、修改或删除你的原始截图。",
      confirmLabel: "开始后台重建",
    });
    if (!ok) return;
    try {
      const r = await api.rebuildThumbs();
      trackRebuildTask(r.task_id, ctx);
    } catch (e) {
      showToast("启动重建失败：" + e.message);
    }
  };
  document.getElementById("rebuild-cancel-btn").onclick = async () => {
    if (!ss.rebuildTid) return;
    try {
      await api.cancelTask(ss.rebuildTid);
      const t = document.getElementById("rebuild-progress-text");
      if (t) t.textContent = "正在取消重建…";
    } catch (e) {
      showToast("取消失败：" + e.message);
    }
  };

  document.getElementById("backup-dir-save-btn").onclick = async () => {
    const val = String(document.getElementById("backup-dir-input").value || "").trim();
    await ctx.commitPatch({ backup_dir: val });
    if (ctx.state.settings.backup_dir === val) {
      showToast(val ? "备份目录已保存并通过可写性检查" : "已恢复使用默认备份目录");
      loadBackups(ctx);
    } else {
      const inp = document.getElementById("backup-dir-input");
      if (inp) inp.value = ctx.state.settings.backup_dir || "";
    }
  };
  document.getElementById("create-backup-btn").onclick = async () => {
    const btn = document.getElementById("create-backup-btn");
    if (btn) { btn.disabled = true; btn.textContent = "正在备份…"; }
    try {
      const b = await api.createBackup();
      showToast(b.message || "数据库备份已创建");
      await loadBackups(ctx);
    } catch (e) {
      showToast("备份失败：" + e.message);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "立即备份数据库"; }
    }
  };
  document.getElementById("export-metadata-btn").onclick = async () => {
    try {
      const ex = await api.exportMetadata();
      showToast("元数据 JSON 已导出（不含原图）");
      const slot = document.getElementById("export-result-slot");
      if (slot) {
        slot.innerHTML = `<div class="maint-warn-banner" style="margin:0;background:var(--bg-subtle);border-color:var(--separator)">已导出到：<code style="word-break:break-all">${esc(ex.path)}</code>（${ex.location_count} 个索引位置，${fmtBytes(ex.size_bytes)}）<div style="margin-top:8px"><button class="btn btn-secondary btn-sm" id="reveal-export-btn" type="button">在资源管理器中显示</button></div></div>`;
        const rb = document.getElementById("reveal-export-btn");
        if (rb) rb.onclick = () => api.revealBackupArtifact(ex.filename, "export").catch((e) => showToast(e.message));
      }
    } catch (e) {
      showToast("导出失败：" + e.message);
    }
  };

  document.getElementById("open-shortcuts-btn").onclick = openShortcutsModal;
  document.getElementById("open-about-btn").onclick = openAboutModal;
  document.getElementById("open-diag-btn").onclick = openDiagnosticsModal;
}

function applyGridPrefs(settings) {
  const body = document.getElementById("gallery-body");
  if (!body) return;
  body.classList.toggle("density-compact", settings.view_mode === "compact");
  body.classList.toggle("density-immersive", settings.view_mode !== "compact");
  body.style.setProperty("--thumb-min", String(settings.thumb_size_px || 220) + "px");
}

function updateCacheUsageLabel(ctx) {
  const el = document.getElementById("settings-cache-usage");
  if (el && ctx.state.storage) el.textContent = fmtBytes(ctx.state.storage.cache_bytes);
}

function trackRebuildTask(tid, ctx) {
  ss.rebuildTid = tid;
  if (ss.rebuildTimer) clearInterval(ss.rebuildTimer);
  const wrap = document.getElementById("rebuild-progress-wrap");
  const btn = document.getElementById("rebuild-thumbs-btn");
  if (wrap) wrap.style.display = "block";
  if (btn) { btn.disabled = true; btn.textContent = "正在后台重建…"; }
  const poll = async () => {
    try {
      const t = await api.taskDetail(tid);
      const pct = t.total_hint ? Math.min(100, Math.round((t.processed / t.total_hint) * 100)) : 5;
      const bar = document.getElementById("rebuild-progress-bar");
      const txt = document.getElementById("rebuild-progress-text");
      if (bar) bar.style.width = pct + "%";
      if (txt) txt.textContent = t.message || "正在重建…";
      if (["done", "cancelled", "failed"].includes(t.state)) {
        clearInterval(ss.rebuildTimer);
        ss.rebuildTimer = null;
        ss.rebuildTid = null;
        showToast(t.message || "缩略图任务结束");
        await ctx.refreshStorage();
        updateCacheUsageLabel(ctx);
        if (btn) { btn.disabled = false; btn.textContent = "2. 后台重建缩略图"; }
        const cBtn = document.getElementById("rebuild-cancel-btn");
        if (cBtn) cBtn.style.display = "none";
      }
    } catch (e) {
      clearInterval(ss.rebuildTimer);
      ss.rebuildTimer = null;
      if (btn) { btn.disabled = false; btn.textContent = "2. 后台重建缩略图"; }
      showToast("查询重建进度失败：" + e.message);
    }
  };
  poll();
  ss.rebuildTimer = setInterval(poll, 350);
}

async function loadBackups(ctx) {
  try {
    const d = await api.backups();
    if (document.getElementById("backup-dir-summary")) {
      ss.backups = d.backups;
      document.getElementById("backup-dir-summary").textContent = `当前生效目录：${d.effective_backup_dir}（常规保留 ${d.keep_count} 份，safety 安全备份 ${d.safety_backup_count} 份）`;
      const listSlot = document.getElementById("backup-list-slot");
      if (!listSlot) return;
      if (!d.backups.length) {
        listSlot.innerHTML = `<div style="font-size:12.5px;color:var(--text-tertiary);padding:8px 0">该目录下还没有常规数据库备份，点击上方「立即备份数据库」创建第一份。</div>`;
        return;
      }
      listSlot.innerHTML = d.backups.map((b) => `<div class="missing-file-row" style="padding:8px 0">
        <div style="min-width:0;flex:1">
          <div style="font-size:12.5px;font-weight:600">${esc(b.name)}</div>
          <div style="font-size:11px;color:var(--text-tertiary)">${fmtBytes(b.size_bytes)} · schema v${b.user_version ?? "?"} · ${new Date(b.mtime * 1000).toLocaleString("zh-CN")}</div>
        </div>
        <div style="display:flex;gap:6px">
          <button class="btn btn-secondary btn-sm" data-reveal-backup="${esc(b.name)}" type="button">定位</button>
          <button class="btn btn-secondary btn-sm" data-preview-restore="${esc(b.name)}" type="button">预览恢复…</button>
        </div>
      </div>`).join("");
      listSlot.querySelectorAll("[data-reveal-backup]").forEach((b) => {
        b.onclick = () => api.revealBackupArtifact(b.getAttribute("data-reveal-backup"), "backup").catch((e) => showToast(e.message));
      });
      listSlot.querySelectorAll("[data-preview-restore]").forEach((b) => {
        b.onclick = () => openRestorePreviewModal(b.getAttribute("data-preview-restore"), ctx);
      });
    }
  } catch (e) {
    const slot = document.getElementById("backup-list-slot");
    if (slot) slot.innerHTML = `<div style="color:var(--danger);font-size:12.5px">读取备份列表失败：${esc(e.message)}</div>`;
  }
}

async function openRestorePreviewModal(name, ctx) {
  let pv;
  try {
    pv = await api.previewRestore(name);
  } catch (e) {
    openModal({ title: "无法预检该备份", contentEl: textBlock(e.message || String(e)), wide: true, buttons: [{ label: "知道了", style: "primary" }] });
    return;
  }
  const wrap = document.createElement("div");
  const verNote = pv.user_version < pv.current_schema_version
    ? `备份版本为 v${pv.user_version}，恢复前会先在工作副本自动升级到当前 v${pv.current_schema_version} 并校验完整性，再写回当前库。`
    : `版本 v${pv.user_version} 与当前一致。`;
  wrap.innerHTML = `
    <div style="font-size:13px;line-height:1.7;margin-bottom:10px">
      <div><strong>备份文件：</strong><code style="word-break:break-all">${esc(pv.name)}</code>（${fmtBytes(pv.size_bytes)}）</div>
      <div><strong>版本检查：</strong>${esc(verNote)}</div>
      <div><strong>备份内容规模：</strong>${pv.source_count} 个来源配置、${pv.location_count} 个文件索引位置、${pv.image_count} 条图记录</div>
    </div>
    ${!pv.compatible ? `<div class="maint-warn-banner" style="margin-bottom:10px"><strong>此备份不能恢复，已禁用恢复操作：</strong><ul style="margin:6px 0 0;padding-left:18px">${pv.issues.map((x) => `<li>${esc(x)}</li>`).join("")}</ul></div>` : ""}
    <div class="delete-safety-note">${esc(pv.note)}<br>恢复前会自动把<strong>当前数据库</strong>完整备份到 <code>safety/</code> 子目录；写入过程中若校验失败会自动回滚到恢复前状态。</div>
    <div id="restore-modal-err" style="color:var(--danger);font-size:12.5px;margin-top:8px"></div>`;

  const buttons = [{ label: pv.compatible ? "取消" : "关闭" }];
  if (pv.compatible) {
    buttons.push({
      label: "确认恢复数据库",
      style: "danger",
      id: "restore-confirm-btn",
      closeOnClick: false,
      onClick: async (card, h) => {
        const errBox = card.querySelector("#restore-modal-err");
        const btn = card.querySelector("#restore-confirm-btn");
        errBox.textContent = "";
        if (btn) { btn.disabled = true; btn.textContent = "正在备份当前库并恢复…"; }
        try {
          const r = await api.restoreBackup(name);
          h.close();
          openModal({
            title: "数据库恢复成功",
            contentEl: textBlock(r.message + " 恢复前的当前库安全备份文件名：" + r.safety_backup_name + "。点击「重新加载界面」刷新所有页面数据。"),
            wide: true,
            buttons: [{ label: "重新加载界面", style: "primary", onClick: () => { location.reload(); } }],
          });
        } catch (e) {
          errBox.textContent = (e.message || String(e));
          if (btn) { btn.disabled = false; btn.textContent = "重试恢复此备份"; }
          return false;
        }
      },
    });
  }
  openModal({ title: "预览恢复数据库备份", contentEl: wrap, wide: true, buttons });
}

function textBlock(msg) {
  const d = document.createElement("div");
  d.innerHTML = `<p style="font-size:13px;line-height:1.7;color:var(--text-primary);margin:0;word-break:break-word">${esc(msg)}</p>`;
  return d;
}

function openShortcutsModal() {
  const d = document.createElement("div");
  const rows = [
    ["← / →", "查看器中上一张 / 下一张（首尾不循环，末尾跨页加载）"],
    ["Space / Shift+Space", "下一张 / 上一张"],
    ["Esc", "关闭查看器返回网格并恢复选中位置（有弹窗时只关弹窗）"],
    ["双击图片 / 0", "Fit 适应窗口 与 100% 像素切换 / 复位 Fit"],
    ["滚轮 / + / -", "以鼠标指针为中心缩放 / 放大、缩小（0.2x–6x）"],
    ["F / I", "切换全屏 / 开关信息侧栏"],
    ["Delete", "打开安全删除确认弹窗（须再确认才进回收站）"],
    ["Enter / Space（卡片聚焦时）", "从网格打开沉浸式查看器"],
    ["搜索框内所有按键", "文本编辑优先，绝不触发查看器翻图"],
  ];
  d.innerHTML = `<p style="font-size:12.5px;color:var(--text-secondary);margin:0 0 10px">当前为只读速查，暂不支持自定义改键（避免快捷键冲突）。输入框与弹窗打开时查看器快捷键自动让位。</p>
    <table class="meta-table"><tbody>${rows.map(([k, v]) => `<tr><td style="white-space:nowrap;font-weight:600">${esc(k)}</td><td>${esc(v)}</td></tr>`).join("")}</tbody></table>`;
  openModal({ title: "快捷键速查（真实生效键位）", contentEl: d, wide: true, buttons: [{ label: "关闭", style: "primary" }] });
}

async function openAboutModal() {
  let a;
  try {
    a = await api.aboutInfo();
  } catch (e) {
    showToast("读取关于信息失败：" + e.message);
    return;
  }
  const d = document.createElement("div");
  d.innerHTML = `
    <div style="font-size:12.5px;line-height:1.7;margin-bottom:12px">
      <div><strong>${esc(a.app_name)}</strong> · 版本 ${esc(a.app_version)}（数据库 schema v${a.schema_version}）· Python ${esc(a.python_version)}</div>
      <div style="color:var(--text-secondary);margin-top:6px"><strong>网络与隐私：</strong>${esc(a.network_policy)}</div>
      <div style="color:var(--text-secondary);margin-top:4px"><strong>文件保护：</strong>${esc(a.privacy_policy)}</div>
    </div>
    <h4 style="margin:0 0 6px;font-size:13px">核心运行依赖与许可（读取自真实安装包元数据）</h4>
    <table class="meta-table" style="margin-bottom:12px"><tbody>
      ${a.prod_packages.map((p) => `<tr><td>${esc(p.name)}</td><td>${esc(p.version)}</td><td>${esc(p.license)}</td></tr>`).join("")}
    </tbody></table>
    <h4 style="margin:0 0 6px;font-size:13px">已落地发布说明摘要（本地交付版 0.2.0）</h4>
    <div style="white-space:pre-wrap;font-size:12px;line-height:1.65;color:var(--text-secondary);max-height:220px;overflow:auto;background:var(--bg-subtle);padding:10px;border-radius:8px">${esc(a.release_notes)}</div>`;
  openModal({ title: "关于图迹 · 许可与发布说明", contentEl: d, wide: true, buttons: [{ label: "关闭", style: "primary" }] });
}

async function openDiagnosticsModal() {
  let dg;
  try {
    dg = await api.diagnostics();
  } catch (e) {
    showToast("读取诊断摘要失败：" + e.message);
    return;
  }
  const wrap = document.createElement("div");
  const pretty = JSON.stringify(dg, null, 2);
  wrap.innerHTML = `
    <p style="font-size:12.5px;color:var(--text-secondary);margin:0 0 8px">以下诊断摘要不含任何截图内容或来源完整路径（目录一律用符号占位 &lt;DATA_DIR&gt;，不含系统用户名），可放心预览后导出用于排障。</p>
    <pre style="max-height:300px;overflow:auto;background:var(--bg-subtle);border-radius:8px;padding:10px;font-size:11.5px;line-height:1.5;user-select:text">${esc(pretty)}</pre>
    <div id="diag-export-status" style="font-size:12px;color:var(--text-secondary);margin-top:8px"></div>`;
  openModal({
    title: "脱敏诊断信息预览",
    contentEl: wrap,
    wide: true,
    buttons: [
      { label: "关闭" },
      {
        label: "导出脱敏诊断 JSON",
        style: "primary",
        closeOnClick: false,
        onClick: async (card) => {
          try {
            const ex = await api.exportDiagnostics();
            const slot = card.querySelector("#diag-export-status");
            if (slot) slot.innerHTML = `已导出到：<code style="word-break:break-all">${esc(ex.path)}</code> <button type="button" class="btn btn-secondary btn-sm" id="diag-reveal-btn" style="margin-left:8px">在资源管理器中显示</button>`;
            const rb = card.querySelector("#diag-reveal-btn");
            if (rb) rb.onclick = () => api.revealBackupArtifact(ex.filename, "export").catch((e) => showToast(e.message));
            showToast("诊断摘要已导出（已脱敏）");
          } catch (e) {
            showToast("导出失败：" + e.message);
          }
          return false;
        },
      },
    ],
  });
}
