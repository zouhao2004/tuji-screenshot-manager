import { api } from "./api.js";
import { icon } from "./icons.js";
import { confirmDialog, openModal, showToast } from "./components.js";
import { openViewer } from "./viewer.js";
import { renderMaintenanceView } from "./maintenance.js";
import { renderSettingsView, syncSettingsControls } from "./settings_page.js";

const sidebarEl = document.getElementById("sidebar");
const topTitleEl = document.getElementById("page-title");
const topSubEl = document.getElementById("page-subtitle");
const connBadgeEl = document.getElementById("conn-badge");
const themeBtn = document.getElementById("theme-toggle-btn");
const bannerSlot = document.getElementById("banner-slot");
const viewRoot = document.getElementById("view-root");

const darkQuery = window.matchMedia("(prefers-color-scheme: dark)");
const VALID_VIEWS = new Set(["games", "game_detail", "timeline", "favorites", "maintenance", "sources", "overview", "settings"]);
const rawHashView = location.hash.replace("#", "");
const initialHashView = rawHashView === "game_detail" ? "games" : rawHashView;

const state = {
  version: "",
  pid: null,
  settings: { theme_choice: "light", view_mode: "immersive", reduce_motion: false, cache_limit_mb: 1024, thumb_size_px: 220, default_view: "games", startup_sync_enabled: true, viewer_autohide_sec: 3, backup_dir: "", backup_keep_count: 5 },
  storage: null,
  serverOk: false,
  view: VALID_VIEWS.has(initialHashView) ? initialHashView : "games",
  saving: false,
  saveError: "",
  failedPatch: null,
  lastSavedAt: null,
  dataNotice: null,
  sourceCount: 0,
  libraryCount: 0,

  sources: [],
  sourcesLoading: false,
  timelineFilterSource: null,
  favKindFilter: "all",
  detailGame: null,

  // 当前网格实例状态与按上下文缓存的位置/锚点（用于返回视图时恢复）
  grid: {
    key: "", items: [], nextCursor: null, total: 0, totalBytes: 0,
    loaded: false, loading: false, error: "", reqSeq: 0, controller: null,
  },
  gridViewCache: {},
  gridSearches: {},
  sentinelObserver: null,
  thumbSaveTimer: null,

  games: [],
  gamesLoading: false,
  discoveryResult: null,
  discoveryLoading: false,

  seenFinishedSeq: null,
  libraryRev: null,
  taskPollStarted: false,
  refreshTimer: null,
};

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[c]));
}

function fmtBytes(n) {
  if (n == null) return "-";
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  if (n < 1024 * 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + " MB";
  return (n / (1024 * 1024 * 1024)).toFixed(2) + " GB";
}

function resolvedTheme() {
  const choice = state.settings.theme_choice;
  if (choice === "system") return darkQuery.matches ? "dark" : "light";
  return choice;
}

function applyTheme() {
  document.documentElement.setAttribute("data-theme", resolvedTheme());
  document.documentElement.classList.toggle("reduce-motion", Boolean(state.settings.reduce_motion));
  themeBtn.innerHTML = icon(resolvedTheme() === "dark" ? "sun" : "moon");
}

darkQuery.addEventListener("change", () => {
  if (state.settings.theme_choice === "system") applyTheme();
});

function setServerOk(ok) {
  state.serverOk = ok;
  connBadgeEl.classList.toggle("bad", !ok);
  connBadgeEl.textContent = ok ? "本地服务已连接" : "后端未连接";
  renderBanners();
}

function renderBanners() {
  bannerSlot.innerHTML = "";
  if (!state.serverOk) {
    const b = document.createElement("div");
    b.className = "banner error";
    b.setAttribute("role", "alert");
    b.innerHTML = `<span>无法连接本地后端服务，当前界面无法读取或保存设置。请检查程序窗口是否被关闭。</span>`;
    const btn = document.createElement("button");
    btn.className = "btn btn-secondary banner-action";
    btn.id = "banner-reconnect-btn";
    btn.textContent = "重新连接";
    btn.onclick = () => bootstrap();
    b.appendChild(btn);
    bannerSlot.appendChild(b);
  }
  const offlineSources = state.sources.filter((s) => s.status === "offline" || s.status === "missing");
  if (offlineSources.length && (state.view === "gallery" || state.view === "sources")) {
    const b = document.createElement("div");
    b.className = "banner warn";
    b.innerHTML = `<span>有 ${offlineSources.length} 个来源当前离线或不可用：${offlineSources.map((s) => esc(s.label)).join("、")}。已索引的元数据与记录已保留，不会误删。</span>`;
    bannerSlot.appendChild(b);
  }
  if (state.dataNotice) {
    const b = document.createElement("div");
    b.className = "banner warn";
    b.textContent = state.dataNotice;
    bannerSlot.appendChild(b);
  }
}

function renderSidebar() {
  const navActive = (v) => (state.view === v || (v === "games" && state.view === "game_detail") ? "active" : "");
  const srcItems = state.sources.map((s) => {
    const isSel = s.kind === "snipaste" && state.view === "timeline" && state.timelineFilterSource === s.id;
    const dot = s.status !== "ok" ? `<span class="src-dot warn" title="来源离线或异常"></span>` : "";
    return `<button class="sidebar-src-item ${isSel ? "active" : ""}" data-source-nav="${s.id}" type="button" title="${esc(s.root_path)}">
      <span class="src-kind-mini">${s.kind === "steam" ? "S" : "Sn"}</span><span class="src-item-label">${esc(s.label)}</span>${dot}
    </button>`;
  }).join("");
  sidebarEl.innerHTML = `
    <div class="brand-row">${icon("logo")}<span class="brand-name">图迹</span></div>
    <nav class="nav-list">
      <button class="nav-item ${navActive("games")}" data-view="games" type="button">${icon("overview")}<span>游戏库</span></button>
      <button class="nav-item ${navActive("timeline")}" data-view="timeline" type="button">${icon("gallery")}<span>Snipaste 时间线</span></button>
      <button class="nav-item ${navActive("favorites")}" data-view="favorites" type="button">${icon("folder")}<span>收藏</span></button>
      <button class="nav-item ${navActive("maintenance")}" data-view="maintenance" type="button">${icon("scan")}<span>重复与空间</span></button>
      <div class="sidebar-group-head"><span>来源目录</span><button class="sidebar-mini-add" type="button" title="添加来源目录" aria-label="添加来源目录">+</button></div>
      <div class="sidebar-sources">${srcItems || `<div class="sidebar-empty-tip">尚未添加来源目录</div>`}</div>
    </nav>
    <div class="sidebar-bottom">
      <div class="nav-bottom-links">
        <button class="nav-item compact-nav ${navActive("sources")}" data-view="sources" type="button" title="来源管理">${icon("folder")}<span>来源管理</span></button>
        <button class="nav-item compact-nav ${navActive("overview")}" data-view="overview" type="button" title="概览">${icon("overview")}<span>概览</span></button>
        <button class="nav-item compact-nav ${navActive("settings")}" data-view="settings" type="button" title="设置">${icon("settings")}<span>设置</span></button>
      </div>
      <div class="privacy-line">${icon("shield")}<span>完全离线 · 原图只读</span></div>
    </div>`;
  sidebarEl.querySelectorAll("[data-view]").forEach((btn) => {
    btn.onclick = () => switchView(btn.getAttribute("data-view"));
  });
  sidebarEl.querySelector(".sidebar-mini-add").onclick = openAddSourceModal;
  sidebarEl.querySelectorAll("[data-source-nav]").forEach((btn) => {
    btn.onclick = () => {
      const sid = Number(btn.getAttribute("data-source-nav"));
      const src = state.sources.find((x) => x.id === sid);
      if (!src) return;
      if (src.kind === "steam") {
        switchView("games");
      } else {
        state.timelineFilterSource = state.view === "timeline" && state.timelineFilterSource === sid ? null : sid;
        switchView("timeline");
      }
    };
  });
}

function saveCurrentGridPosition() {
  const g = state.grid;
  if (g.key && viewRoot && g.loaded) {
    const anchor = firstVisibleCardInfo();
    const prev = state.gridViewCache[g.key] || {};
    state.gridViewCache[g.key] = {
      items: g.items, nextCursor: g.nextCursor, total: g.total, totalBytes: g.totalBytes,
      loaded: true, scrollTop: viewRoot.scrollTop, anchorId: anchor ? anchor.id : prev.anchorId || null,
    };
  }
}

function switchView(v) {
  if (!VALID_VIEWS.has(v)) return;
  if (v === "game_detail" && !state.detailGame) v = "games";
  saveCurrentGridPosition();
  closeContextMenu();
  state.view = v;
  if (location.hash !== "#" + v) history.replaceState(null, "", "#" + v);
  renderSidebar();
  renderView();
}

window.addEventListener("hashchange", () => {
  const h = location.hash.replace("#", "");
  if (VALID_VIEWS.has(h) && h !== state.view && h !== "game_detail") switchView(h);
});

themeBtn.onclick = () => {
  commitPatch({ theme_choice: resolvedTheme() === "dark" ? "light" : "dark" });
};

async function bootstrap() {
  try {
    const data = await api.bootstrap();
    state.version = data.version;
    state.pid = data.pid;
    state.settings = { ...state.settings, ...data.settings };
    if (!rawHashView || rawHashView === "game_detail" || !VALID_VIEWS.has(rawHashView)) {
      const dv = state.settings.default_view;
      state.view = VALID_VIEWS.has(dv) ? dv : "games";
    }
    state.dataNotice = data.data_dir_notice || null;
    state.sourceCount = data.source_count || 0;
    state.libraryCount = data.library_count || 0;
    applyTheme();
    setServerOk(true);
    renderSidebar();
    renderView();
    refreshStorage();
    loadSources();
    loadGames();
    startTaskPolling();
  } catch (err) {
    setServerOk(false);
    topTitleEl.textContent = "连接异常";
    topSubEl.textContent = "本地后端暂不可用";
    viewRoot.innerHTML = `<div class="settings-wrap"><div class="info-card"><h2>暂时无法连接本地服务</h2><p>${esc(err.message || err)}</p></div></div>`;
  }
}

function renderTopbar() {
  const g = state.grid;
  const gStat = g.loaded ? `${g.total} 张 · 容量 ${fmtBytes(g.totalBytes)} · 原图只读` : "正在读取索引…";
  if (state.view === "games") {
    topTitleEl.textContent = "游戏库";
    topSubEl.textContent = `${state.games.length} 款有截图的游戏 · 点击游戏卡片查看截图`;
  } else if (state.view === "game_detail") {
    topTitleEl.textContent = state.detailGame ? state.detailGame.name : "游戏详情";
    topSubEl.textContent = gStat;
  } else if (state.view === "timeline") {
    const fsrc = state.sources.find((s) => s.id === state.timelineFilterSource);
    topTitleEl.textContent = fsrc ? `Snipaste · ${fsrc.label}` : "Snipaste 时间线";
    topSubEl.textContent = gStat;
  } else if (state.view === "favorites") {
    topTitleEl.textContent = "收藏";
    topSubEl.textContent = gStat;
  } else if (state.view === "maintenance") {
    topTitleEl.textContent = "重复与空间";
    topSubEl.textContent = "只读检测完全重复与空间分布 · 原图不移动不改名 · 删除仅确认后入系统回收站";
  } else if (state.view === "sources") {
    topTitleEl.textContent = "来源目录";
    topSubEl.textContent = "只索引你明确添加的文件夹，移除来源不删除磁盘原图";
  } else if (state.view === "settings") {
    topTitleEl.textContent = "设置";
    topSubEl.textContent = "外观、缓存与本地存储偏好自动保存到本机数据库";
  } else {
    topTitleEl.textContent = "概览";
    topSubEl.textContent = `图迹 ${state.version} · 本地数据与运行状态`;
  }
}

function renderView() {
  renderTopbar();
  if (state.view === "games") renderGamesView();
  else if (state.view === "game_detail") renderGameDetailView();
  else if (state.view === "timeline") renderTimelineView();
  else if (state.view === "favorites") renderFavoritesView();
  else if (state.view === "maintenance") renderMaintenanceView({
    onNavigate: (v) => switchView(v),
    onLibraryChanged: () => scheduleRefreshAfterScan(),
  });
  else if (state.view === "sources") renderSourcesView();
  else if (state.view === "overview") renderOverview();
  else renderSettings();
}

async function refreshStorage() {
  try {
    state.storage = await api.storage();
    updateStorageDOM();
  } catch (_) {}
}

function updateStorageDOM() {
  if (!state.storage) return;
  const s = state.storage;
  const pairs = {
    "storage-data-dir": s.data_dir,
    "storage-mode": s.data_dir_mode === "portable" ? "便携模式（程序目录 data/）" : s.data_dir_mode === "custom" ? "指定数据目录" : "回退目录",
    "storage-db-size": fmtBytes(s.db_file_bytes),
    "storage-cache-size": `${fmtBytes(s.cache_bytes)} / ${s.cache_limit_mb} MB`,
    "storage-disk-free": fmtBytes(s.disk_free_bytes),
  };
  for (const [id, text] of Object.entries(pairs)) {
    const el = document.getElementById(id);
    if (el) el.textContent = text;
  }
}

// ================= 通用日期时间线网格（供 Snipaste 时间线 / 收藏 / 游戏详情复用） =================
const GRID_PAGE_SIZE = 80;

function groupKeyOf(ts) {
  const d = new Date(ts * 1000);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

function groupLabelOf(key) {
  const now = Date.now();
  if (key === groupKeyOf(Math.floor(now / 1000))) return "今天";
  if (key === groupKeyOf(Math.floor((now - 86400000) / 1000))) return "昨天";
  const parts = key.split("-");
  if (parts[0] !== groupKeyOf(Math.floor(now / 1000)).slice(0, 4)) {
    return `${parts[0]}年${Number(parts[1])}月${Number(parts[2])}日`;
  }
  return `${Number(parts[1])}月${Number(parts[2])}日`;
}

function searchParamsFor(key) {
  const s = state.gridSearches[key] || {};
  const out = {};
  if (s.q && s.q.trim()) out.q = s.q.trim();
  if (s.dateFrom) out.date_from = s.dateFrom;
  if (s.dateTo) out.date_to = s.dateTo;
  return out;
}

function currentGridSpec() {
  if (state.view === "timeline") {
    const key = "timeline:" + (state.timelineFilterSource ?? "all");
    const params = { kind: "snipaste", ...searchParamsFor(key) };
    if (state.timelineFilterSource !== null) params.source_id = state.timelineFilterSource;
    return {
      key,
      params,
      hasSearch: Object.keys(searchParamsFor(key)).length > 0,
      emptyTitle: state.timelineFilterSource !== null ? "该目录还没有已索引的截图" : "Snipaste 时间线还没有截图",
      emptyDesc: "添加 Snipaste 保存目录或点击扫描更新索引；按截图时间（EXIF 优先，否则文件修改时间）从新到旧分组。",
      emptyAction: state.sources.length ? "scan" : "add",
    };
  }
  if (state.view === "favorites") {
    const key = "fav:" + state.favKindFilter;
    const params = { favorite: 1, ...searchParamsFor(key) };
    if (state.favKindFilter !== "all") params.kind = state.favKindFilter;
    return {
      key,
      params,
      hasSearch: Object.keys(searchParamsFor(key)).length > 0,
      emptyTitle: state.favKindFilter === "all" ? "还没有收藏的截图" : "该来源分类下还没有收藏截图",
      emptyDesc: "在任意缩略图右上角点击心形即可加入收藏；逻辑收藏保存在本地数据库中，不修改原图。",
      emptyAction: "games",
    };
  }
  const gid = state.detailGame ? state.detailGame.id : 0;
  const key = "game:" + gid;
  return {
    key,
    params: { game_id: gid, ...searchParamsFor(key) },
    hasSearch: Object.keys(searchParamsFor(key)).length > 0,
    emptyTitle: "该游戏暂无已索引的截图",
    emptyDesc: "若刚新增截图，可点击右侧扫描按钮同步目录后再查看。",
    emptyAction: "scan",
  };
}

function resetGridSearchResults() {
  const spec = currentGridSpec();
  delete state.gridViewCache[spec.key];
  state.grid.items = [];
  state.grid.nextCursor = null;
  state.grid.total = 0;
  state.grid.totalBytes = 0;
  state.grid.loaded = false;
  state.grid.error = "";
  loadGrid(true);
}

function bindSearchBar(key) {
  const qInp = document.getElementById("grid-search-input");
  const dfInp = document.getElementById("grid-date-from");
  const dtInp = document.getElementById("grid-date-to");
  const clearBtn = document.getElementById("grid-search-clear");
  if (!qInp) return;
  let timer = null;
  let composing = false;
  const scheduleReload = () => {
    if (composing) return;
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => resetGridSearchResults(), 240);
  };
  qInp.addEventListener("compositionstart", () => { composing = true; });
  qInp.addEventListener("compositionend", () => { composing = false; scheduleReload(); });
  qInp.addEventListener("input", () => {
    if (!state.gridSearches[key]) state.gridSearches[key] = { q: "", dateFrom: "", dateTo: "" };
    state.gridSearches[key].q = qInp.value;
    scheduleReload();
  });
  dfInp.addEventListener("change", () => {
    if (!state.gridSearches[key]) state.gridSearches[key] = { q: "", dateFrom: "", dateTo: "" };
    state.gridSearches[key].dateFrom = dfInp.value;
    resetGridSearchResults();
  });
  dtInp.addEventListener("change", () => {
    if (!state.gridSearches[key]) state.gridSearches[key] = { q: "", dateFrom: "", dateTo: "" };
    state.gridSearches[key].dateTo = dtInp.value;
    resetGridSearchResults();
  });
  clearBtn.onclick = () => clearGridSearch();
}

function clearGridSearch() {
  const spec = currentGridSpec();
  state.gridSearches[spec.key] = { q: "", dateFrom: "", dateTo: "" };
  const qInp = document.getElementById("grid-search-input");
  const dfInp = document.getElementById("grid-date-from");
  const dtInp = document.getElementById("grid-date-to");
  if (qInp) qInp.value = "";
  if (dfInp) dfInp.value = "";
  if (dtInp) dtInp.value = "";
  resetGridSearchResults();
}

function firstVisibleCardInfo() {
  const cards = Array.from(viewRoot.querySelectorAll("#gallery-body .photo-card"));
  for (const c of cards) {
    const r = c.getBoundingClientRect();
    const vr = viewRoot.getBoundingClientRect();
    if (r.bottom > vr.top + 70) return { id: Number(c.getAttribute("data-loc-id")), offset: r.top - vr.top };
  }
  return null;
}

function applyGridVisualPrefs() {
  const body = document.getElementById("gallery-body");
  if (body) {
    const mode = state.settings.view_mode === "compact" ? "compact" : "immersive";
    body.classList.toggle("density-compact", mode === "compact");
    body.classList.toggle("density-immersive", mode !== "compact");
    body.style.setProperty("--thumb-min", String(state.settings.thumb_size_px || 220) + "px");
  }
  document.querySelectorAll("[data-density]").forEach((b) => {
    b.classList.toggle("active", b.getAttribute("data-density") === state.settings.view_mode);
  });
  const lbl = document.getElementById("thumb-size-label");
  if (lbl) lbl.textContent = String(state.settings.thumb_size_px || 220) + "px";
  const rng = document.getElementById("thumb-size-range");
  if (rng && document.activeElement !== rng) rng.value = String(state.settings.thumb_size_px || 220);
}

async function applyDensityMode(mode) {
  if (mode !== "immersive" && mode !== "compact") return;
  const prev = state.settings.view_mode;
  if (prev === mode) return;
  const anchor = firstVisibleCardInfo();
  state.settings.view_mode = mode;
  applyGridVisualPrefs(); // 仅改外层 class，不重建任何卡片 DOM
  if (anchor) {
    // 紧凑/大图标题行高度不同，补偿偏移让视线中的锚点卡片保持原位
    const el = viewRoot.querySelector(`#gallery-body .photo-card[data-loc-id="${anchor.id}"]`);
    if (el) {
      const vr = viewRoot.getBoundingClientRect();
      viewRoot.scrollTop += (el.getBoundingClientRect().top - vr.top) - anchor.offset;
    }
  }
  try {
    const confirmed = await api.patchSettings({ view_mode: mode });
    state.settings = { ...confirmed };
  } catch (e) {
    state.settings.view_mode = prev;
    applyGridVisualPrefs();
    showToast("视图偏好保存失败：" + e.message);
  }
}

function onThumbSliderInput(val) {
  const px = Number(val);
  if (!Number.isInteger(px)) return;
  state.settings.thumb_size_px = px;
  applyGridVisualPrefs();
  if (state.thumbSaveTimer) clearTimeout(state.thumbSaveTimer);
  state.thumbSaveTimer = setTimeout(async () => {
    try {
      await api.patchSettings({ thumb_size_px: px });
    } catch (e) {
      showToast("缩略图尺寸保存失败：" + e.message);
    }
  }, 260);
}

function mountGridPage({ topHtml = "" } = {}) {
  const g = state.grid;
  const spec = currentGridSpec();
  const cached = state.gridViewCache[spec.key];

  // 停掉上一个网格的游标请求与哨兵观察器
  if (g.controller) g.controller.abort();
  if (state.sentinelObserver) state.sentinelObserver.disconnect();

  if (cached && cached.loaded) {
    g.key = spec.key;
    g.items = cached.items;
    g.nextCursor = cached.nextCursor;
    g.total = cached.total;
    g.totalBytes = cached.totalBytes;
    g.loaded = true;
    g.error = "";
  } else if (g.key !== spec.key || !g.loaded) {
    g.key = spec.key;
    g.items = [];
    g.nextCursor = null;
    g.total = 0;
    g.totalBytes = 0;
    g.loaded = false;
    g.error = "";
  }

  const sSaved = state.gridSearches[spec.key] || { q: "", dateFrom: "", dateTo: "" };
  viewRoot.innerHTML = `<div class="gallery-wrap">
    ${topHtml}
    <div class="search-bar-row">
      <input type="search" id="grid-search-input" class="text-input search-kw" placeholder="搜索文件名 / 游戏名 / 别名…" value="${esc(sSaved.q || "")}" autocomplete="off" aria-label="搜索关键词">
      <input type="date" id="grid-date-from" class="text-input date-input" value="${esc(sSaved.dateFrom || "")}" title="起始日期（含当天）" aria-label="起始日期">
      <span class="search-sep">至</span>
      <input type="date" id="grid-date-to" class="text-input date-input" value="${esc(sSaved.dateTo || "")}" title="结束日期（含当天）" aria-label="结束日期">
      <button class="btn btn-secondary btn-sm" id="grid-search-clear" type="button">清除筛选</button>
    </div>
    <div class="grid-toolbar">
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
        <span class="grid-summary" id="grid-summary-text"></span>
        ${state.sources.some((s) => s.status !== "ok") ? `<button class="btn btn-secondary btn-sm" id="offline-retry-btn" type="button" title="重新尝试扫描离线来源">重试离线来源</button>` : ""}
      </div>
      <div class="grid-controls">
        <div class="density-seg" role="group" aria-label="网格视图密度">
          <button type="button" class="btn btn-secondary btn-sm ${state.settings.view_mode !== "compact" ? "active" : ""}" data-density="immersive" title="大图模式：完整显示原图比例">大图</button>
          <button type="button" class="btn btn-secondary btn-sm ${state.settings.view_mode === "compact" ? "active" : ""}" data-density="compact" title="紧凑模式：高密度裁切并显示文件名尺寸">紧凑</button>
        </div>
        <label class="thumb-size-label" for="thumb-size-range">缩略图
          <input type="range" id="thumb-size-range" min="140" max="360" step="10" value="${state.settings.thumb_size_px || 220}" aria-label="缩略图宽度">
          <span id="thumb-size-label">${state.settings.thumb_size_px || 220}px</span>
        </label>
      </div>
    </div>
    <div id="gallery-body" class="density-scope"></div>
    <div id="grid-footer" class="load-more-wrap"></div>
    <div id="grid-sentinel" style="height:1px"></div>
  </div>`;

  document.querySelectorAll("[data-density]").forEach((b) => {
    b.onclick = () => applyDensityMode(b.getAttribute("data-density"));
  });
  document.getElementById("thumb-size-range").addEventListener("input", (e) => onThumbSliderInput(e.target.value));
  const retryOff = document.getElementById("offline-retry-btn");
  if (retryOff) retryOff.onclick = () => api.scanAll().then(() => showToast("已发起离线来源重试扫描")).catch((e) => showToast(e.message));

  bindSearchBar(spec.key);
  applyGridVisualPrefs();
  renderGridCards();
  if (cached && cached.loaded) {
    requestAnimationFrame(() => {
      viewRoot.scrollTop = cached.scrollTop || 0;
    });
    loadGrid(true, { silent: true, preserveScroll: true });
  } else {
    loadGrid(true);
  }
}

function renderGameDetailView() {
  if (!state.detailGame) {
    switchView("games");
    return;
  }
  const gd = state.detailGame;
  const head = `<div class="game-detail-banner">
      <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
        <button class="btn btn-secondary btn-sm" id="back-to-games-btn" type="button">← 返回游戏库</button>
        <strong style="font-size:16px">${esc(gd.name)}</strong>
        <span style="font-size:12px;color:var(--text-tertiary)">${gd.appid != null ? "AppID " + gd.appid : "自定义分组"}</span>
        <button class="btn btn-secondary btn-sm" id="detail-rename-game" type="button">改别名</button>
      </div>
    </div>`;
  mountGridPage({ topHtml: head });
  document.getElementById("back-to-games-btn").onclick = () => switchView("games");
  document.getElementById("detail-rename-game").onclick = () => {
    const fakeG = state.games.find((x) => x.id === gd.id) || { id: gd.id, name: gd.name, resolved_name: gd.name, custom_alias: null };
    openGameAliasModal(fakeG);
  };
}

function renderTimelineChipsInto(box) {
  if (!box) return;
  box.innerHTML = "";
  const mk = (id, label) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "chip " + (state.timelineFilterSource === id ? "active" : "");
    b.textContent = label;
    b.onclick = () => {
      state.timelineFilterSource = id;
      switchView("timeline");
    };
    box.appendChild(b);
  };
  mk(null, "全部 Snipaste");
  for (const s of state.sources.filter((x) => x.kind === "snipaste")) mk(s.id, s.label);
}

function renderTimelineView() {
  const head = `<div class="chip-row" style="justify-content:space-between;margin-bottom:12px">
    <div id="timeline-source-chips" style="display:flex;gap:8px;flex-wrap:wrap"></div>
    <div style="display:flex;gap:8px;margin-left:auto">
      <button class="btn btn-secondary btn-sm" id="timeline-scan-btn" type="button">扫描来源</button>
      <button class="btn btn-primary btn-sm" id="timeline-add-btn" type="button" data-open-add-source>添加来源</button>
    </div>
  </div>`;
  mountGridPage({ topHtml: head });
  renderTimelineChipsInto(document.getElementById("timeline-source-chips"));
  document.getElementById("timeline-scan-btn").onclick = () => api.scanAll().then(() => showToast("已发起扫描")).catch((e) => showToast(e.message));
  document.getElementById("timeline-add-btn").onclick = openAddSourceModal;
}

function renderFavoritesView() {
  const head = `<div class="chip-row" style="margin-bottom:14px" id="fav-filter-chips">
    <button type="button" class="chip ${state.favKindFilter === "all" ? "active" : ""}" data-fav-filter="all">全部收藏</button>
    <button type="button" class="chip ${state.favKindFilter === "steam" ? "active" : ""}" data-fav-filter="steam">仅 Steam</button>
    <button type="button" class="chip ${state.favKindFilter === "snipaste" ? "active" : ""}" data-fav-filter="snipaste">仅 Snipaste</button>
  </div>`;
  mountGridPage({ topHtml: head });
  document.querySelectorAll("[data-fav-filter]").forEach((b) => {
    b.onclick = () => {
      state.favKindFilter = b.getAttribute("data-fav-filter");
      switchView("favorites");
    };
  });
}

function heartSvg(on) {
  return `<svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true" style="pointer-events:none"><path d="M12 20.7l-1.3-1.2C5.7 14.9 2 11.6 2 7.5 2 4.4 4.4 2 7.5 2c1.7 0 3.4.8 4.5 2.1C13.1 2.8 14.8 2 16.5 2 19.6 2 22 4.4 22 7.5c0 4.1-3.7 7.4-8.7 12z" fill="${on ? "#e03131" : "rgba(20,24,32,0.35)"}" stroke="${on ? "#e03131" : "#ffffff"}" stroke-width="1.6"/></svg>`;
}

function renderGridCards() {
  const body = document.getElementById("gallery-body");
  const g = state.grid;
  if (!body) return;
  const spec = currentGridSpec();

  if (!g.items.length && !g.loading && !g.error) {
    if (spec.hasSearch) {
      body.innerHTML = `<div class="empty-state" style="max-width:500px;margin:48px auto;text-align:center">
        <h2 style="font-size:19px;margin:0 0 10px">没有找到匹配的截图</h2>
        <p style="color:var(--text-secondary);line-height:1.7;margin:0 0 20px">当前关键词或日期范围下无匹配结果，可尝试游戏名、游戏别名、文件名片段，或放宽日期范围。</p>
        <button class="btn btn-primary" id="empty-clear-search-btn" type="button">清除搜索条件</button>
      </div>`;
      document.getElementById("empty-clear-search-btn").onclick = clearGridSearch;
      const sumE = document.getElementById("grid-summary-text");
      if (sumE) sumE.textContent = "0 张匹配 · 已按条件筛选";
      renderTopbar();
      const fEl = document.getElementById("grid-footer");
      if (fEl) fEl.innerHTML = "";
      return;
    }
    const btnHtml = spec.emptyAction === "add"
      ? `<button class="btn btn-primary" id="empty-add-src-btn" type="button">添加来源文件夹…</button>`
      : spec.emptyAction === "games"
        ? `<button class="btn btn-primary" id="empty-go-games-btn" type="button">去游戏库看看</button>`
        : `<button class="btn btn-secondary" id="empty-scan-btn" type="button">立即扫描</button>`;
    body.innerHTML = `<div class="empty-state" style="max-width:500px;margin:48px auto;text-align:center">
      <h2 style="font-size:19px;margin:0 0 10px">${esc(spec.emptyTitle)}</h2>
      <p style="color:var(--text-secondary);line-height:1.7;margin:0 0 20px">${esc(spec.emptyDesc)}</p>${btnHtml}
    </div>`;
    const addB = document.getElementById("empty-add-src-btn");
    if (addB) addB.onclick = openAddSourceModal;
    const goB = document.getElementById("empty-go-games-btn");
    if (goB) goB.onclick = () => switchView("games");
    const scanB = document.getElementById("empty-scan-btn");
    if (scanB) scanB.onclick = () => api.scanAll().catch((e) => showToast(e.message));
  } else {
    const groups = new Map();
    for (const it of g.items) {
      const k = groupKeyOf(it.sort_time);
      if (!groups.has(k)) groups.set(k, []);
      groups.get(k).push(it);
    }
    let html = g.error ? `<div class="error-box" style="margin-bottom:12px">${esc(g.error)}</div>` : "";
    if (g.loading && !g.items.length) html += `<div class="loading-block"><div class="skeleton-line w-40"></div><div class="skeleton-line w-70"></div></div>`;
    for (const [k, arr] of groups) {
      html += `<section class="date-group"><div class="date-group-header"><span class="date-group-title">${groupLabelOf(k)}</span><span class="date-group-meta">${arr.length} 张</span></div><div class="photo-grid">`;
      for (const it of arr) {
        const on = !!it.is_favorite;
        html += `<div class="photo-card" role="button" tabindex="0" data-loc-id="${it.location_id}" title="${esc(it.title)}">
          <div class="photo-media">
            <img src="${it.thumb_url}" alt="${esc(it.title)}" loading="lazy" decoding="async">
            <div class="thumb-error-bar" style="display:none"><button type="button" class="btn btn-secondary btn-sm" data-retry-thumb="${it.location_id}">重试</button><span>加载失败</span></div>
            <button type="button" class="fav-btn ${on ? "on" : ""}" data-fav-loc="${it.location_id}" title="${on ? "取消收藏" : "加入收藏"}" aria-label="${on ? "取消收藏" : "加入收藏"}" aria-pressed="${on}">${heartSvg(on)}</button>
          </div>
          <div class="photo-caption"><span class="photo-title">${esc(it.title)}</span><span class="photo-dim">${it.width}×${it.height}</span></div>
        </div>`;
      }
      html += `</div></section>`;
    }
    body.innerHTML = html;
    applyGridVisualPrefs();

    body.querySelectorAll(".photo-card[data-loc-id]").forEach((card) => {
      const locId = Number(card.getAttribute("data-loc-id"));
      const it = g.items.find((x) => x.location_id === locId);
      if (!it) return;
      card.addEventListener("click", (e) => {
        if (e.target.closest(".fav-btn") || e.target.closest("[data-retry-thumb]")) return;
        openGridViewerAt(it, false);
      });
      card.addEventListener("keydown", (e) => {
        if ((e.key === "Enter" || e.key === " ") && e.target === card) {
          e.preventDefault();
          openGridViewerAt(it, false);
        }
      });
      card.addEventListener("contextmenu", (e) => openCardContextMenu(e, it));
      const img = card.querySelector("img");
      const bar = card.querySelector(".thumb-error-bar");
      if (img && bar) {
        img.addEventListener("error", () => { if (img.naturalWidth === 0) bar.style.display = "flex"; });
        img.addEventListener("load", () => { bar.style.display = "none"; });
      }
    });
    body.querySelectorAll("[data-fav-loc]").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        const item = g.items.find((x) => x.location_id === Number(btn.getAttribute("data-fav-loc")));
        if (item) toggleFavorite(item);
      };
    });
    body.querySelectorAll("[data-retry-thumb]").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        const item = g.items.find((x) => x.location_id === Number(btn.getAttribute("data-retry-thumb")));
        if (!item) return;
        const card = btn.closest(".photo-card");
        const im = card && card.querySelector("img");
        btn.closest(".thumb-error-bar").style.display = "none";
        if (im) im.src = item.thumb_url + "&r=" + Date.now();
      };
    });
  }

  // 汇总统计与底部加载更多
  const sumEl = document.getElementById("grid-summary-text");
  if (sumEl) sumEl.textContent = `${g.total} 张 · 容量 ${fmtBytes(g.totalBytes)}${g.loading ? " · 正在加载…" : ""}`;
  renderTopbar();
  const foot = document.getElementById("grid-footer");
  if (foot) {
    if (g.nextCursor) {
      foot.innerHTML = `<button class="btn btn-secondary" id="gallery-more-btn" type="button" ${g.loading ? "disabled" : ""}>${g.loading ? "正在加载…" : `加载更多（已显示 ${g.items.length} / 共 ${g.total}）`}</button>`;
      const mb = document.getElementById("gallery-more-btn");
      if (mb) mb.onclick = () => loadGrid(false);
    } else if (g.loaded && g.items.length) {
      foot.innerHTML = `<span style="font-size:12px;color:var(--text-tertiary)">共 ${g.total} 张已全部加载显示</span>`;
    } else {
      foot.innerHTML = "";
    }
  }
  setupGridSentinel();
}

function setupGridSentinel() {
  if (state.sentinelObserver) state.sentinelObserver.disconnect();
  if (!("IntersectionObserver" in window)) return;
  const sentinel = document.getElementById("grid-sentinel");
  if (!sentinel) return;
  state.sentinelObserver = new IntersectionObserver((entries) => {
    if (entries.some((en) => en.isIntersecting) && state.grid.nextCursor && !state.grid.loading) {
      loadGrid(false);
    }
  }, { root: viewRoot, rootMargin: "320px" });
  state.sentinelObserver.observe(sentinel);
}

async function loadGrid(reset = false, opts = {}) {
  const g = state.grid;
  const spec = currentGridSpec();
  if (g.key !== spec.key) return;
  if (g.loading && !reset) return;

  const anchorBefore = opts.preserveScroll ? firstVisibleCardInfo() : null;
  if (reset) {
    if (g.controller) g.controller.abort();
  }
  const ctrl = new AbortController();
  g.controller = ctrl;
  const seq = ++g.reqSeq;
  g.loading = true;
  if (!g.items.length || opts.showLoading) renderGridCards();

  const params = { ...spec.params };
  if (reset) {
    params.limit = Math.min(200, Math.max(GRID_PAGE_SIZE, g.items.length || GRID_PAGE_SIZE));
  } else {
    if (!g.nextCursor) { g.loading = false; renderGridCards(); return; }
    params.limit = GRID_PAGE_SIZE;
    params.cursor = g.nextCursor;
  }

  try {
    const data = await api.images(params, ctrl.signal);
    if (seq !== g.reqSeq || g.key !== spec.key) return; // 过期响应绝不覆盖新视图
    if (reset) {
      const map = new Map();
      for (const it of data.items) map.set(it.location_id, it);
      g.items = Array.from(map.values());
    } else {
      const map = new Map(g.items.map((it) => [it.location_id, it]));
      for (const it of data.items) map.set(it.location_id, it);
      g.items = Array.from(map.values());
    }
    g.total = data.total;
    g.totalBytes = data.total_bytes || 0;
    g.nextCursor = data.next_cursor;
    g.loaded = true;
    g.error = "";
    g.loading = false;

    renderGridCards();
    if (anchorBefore && opts.preserveScroll) {
      const el = viewRoot.querySelector(`#gallery-body .photo-card[data-loc-id="${anchorBefore.id}"]`);
      if (el) {
        const vr = viewRoot.getBoundingClientRect();
        viewRoot.scrollTop += (el.getBoundingClientRect().top - vr.top) - anchorBefore.offset;
      } else {
        viewRoot.scrollTop = 0;
      }
    }
  } catch (e) {
    if (e && e.name === "AbortError") return;
    if (seq !== g.reqSeq) return;
    g.loading = false;
    g.error = "加载失败：" + (e && e.message ? e.message : String(e)) + "（可点击重试）";
    renderGridCards();
    if (foot_error_should_append()) appendInlineRetry();
  }
}

function foot_error_should_append() { return true; }
function appendInlineRetry() {
  const foot = document.getElementById("grid-footer");
  if (foot && state.grid.error) {
    foot.innerHTML = `<div style="display:flex;align-items:center;gap:10px"><span style="font-size:12.5px;color:var(--danger)">${esc(state.grid.error)}</span><button class="btn btn-secondary btn-sm" id="grid-retry-btn" type="button">重试</button></div>`;
    document.getElementById("grid-retry-btn").onclick = () => loadGrid(state.grid.items.length === 0, { preserveScroll: true });
  }
}

async function toggleFavorite(it) {
  const target = !it.is_favorite;
  try {
    await api.setFavorite(it.location_id, target);
    it.is_favorite = target;
    const g = state.grid;
    if (state.view === "favorites" && !target) {
      g.items = g.items.filter((x) => x.location_id !== it.location_id);
      g.total = Math.max(0, g.total - 1);
      g.totalBytes = Math.max(0, g.totalBytes - (it.file_size || 0));
      renderGridCards();
    } else {
      const btn = viewRoot.querySelector(`.fav-btn[data-fav-loc="${it.location_id}"]`);
      if (btn) {
        btn.classList.toggle("on", target);
        btn.innerHTML = heartSvg(target);
        btn.setAttribute("aria-pressed", String(target));
        btn.title = target ? "取消收藏" : "加入收藏";
      }
    }
  } catch (e) {
    showToast("收藏操作失败：" + e.message);
  }
}

function closeContextMenu() {
  const m = document.getElementById("tuji-ctx-menu");
  if (m) m.remove();
}

async function copyImageForItem(it) {
  try {
    const res = await api.systemAction("copy-image", it.location_id);
    showToast(res.message || "已复制图片到剪贴板");
  } catch (err) {
    showToast("复制图片失败：" + (err && err.message ? err.message : String(err)));
  }
}

function openCardContextMenu(e, it) {
  e.preventDefault();
  closeContextMenu();
  const menu = document.createElement("div");
  menu.id = "tuji-ctx-menu";
  menu.className = "ctx-menu";
  menu.setAttribute("role", "menu");
  const b1 = document.createElement("button");
  b1.type = "button";
  b1.className = "ctx-item";
  b1.textContent = "查看大图与文件信息";
  b1.onclick = () => { closeContextMenu(); openGridViewerAt(it, true); };
  const bCopyImg = document.createElement("button");
  bCopyImg.type = "button";
  bCopyImg.className = "ctx-item";
  bCopyImg.textContent = "复制图片";
  bCopyImg.onclick = () => { closeContextMenu(); copyImageForItem(it); };
  const b2 = document.createElement("button");
  b2.type = "button";
  b2.className = "ctx-item";
  b2.textContent = it.is_favorite ? "取消收藏" : "加入收藏";
  b2.onclick = () => { closeContextMenu(); toggleFavorite(it); };
  menu.appendChild(b1);
  menu.appendChild(bCopyImg);
  menu.appendChild(b2);
  document.body.appendChild(menu);
  menu.style.left = Math.min(e.clientX, window.innerWidth - menu.offsetWidth - 12) + "px";
  menu.style.top = Math.min(e.clientY, window.innerHeight - menu.offsetHeight - 12) + "px";
  b1.focus();
  setTimeout(() => {
    document.addEventListener("pointerdown", onDocPointerForCtx);
    document.addEventListener("keydown", onKeyForCtx, true);
  }, 0);
}

function onDocPointerForCtx(ev) {
  const m = document.getElementById("tuji-ctx-menu");
  if (!m || !m.contains(ev.target)) {
    closeContextMenu();
    document.removeEventListener("pointerdown", onDocPointerForCtx);
    document.removeEventListener("keydown", onKeyForCtx, true);
  }
}

function onKeyForCtx(ev) {
  if (ev.key === "Escape") {
    closeContextMenu();
    document.removeEventListener("pointerdown", onDocPointerForCtx);
    document.removeEventListener("keydown", onKeyForCtx, true);
  }
}

function openGameAliasModal(g) {
  const f = document.createElement("div");
  f.innerHTML = `<p style="margin:0 0 10px;color:var(--text-secondary);font-size:13px">为「${esc(g.resolved_name || g.name)}」设置显示别名（留空则恢复默认名称）。只保存在图迹数据库，不修改任何游戏文件。</p>
    <input class="text-input" id="game-alias-input" style="width:100%" value="${esc(g.custom_alias || "")}" placeholder="输入自定义游戏名">`;
  openModal({
    title: "编辑游戏显示别名",
    contentEl: f,
    buttons: [
      { label: "取消" },
      {
        label: "保存别名",
        style: "primary",
        id: "game-alias-save",
        onClick: async (cardEl) => {
          const val = cardEl.querySelector("#game-alias-input").value;
          try {
            await api.patchGame(g.id, { custom_alias: val });
            await loadGames();
            if (state.detailGame && state.detailGame.id === g.id) {
              const updated = state.games.find((x) => x.id === g.id);
              if (updated) state.detailGame.name = updated.name;
            }
            showToast("游戏别名已保存");
          } catch (err) {
            showToast("保存失败：" + err.message);
            return false;
          }
        },
      },
    ],
  });
}

function openGridViewerAt(it, withInspector = false) {
  const idx = Math.max(0, state.grid.items.findIndex((x) => x.location_id === it.location_id));
  const savedTop = viewRoot.scrollTop;
  openViewer({
    items: state.grid.items,
    index: idx,
    withInspector,
    autohideSec: state.settings.viewer_autohide_sec ?? 3,
    onLoadMore: async () => {
      await loadGrid(false);
      return state.grid.items.map((x) => x.location_id);
    },
    onFavoriteToggled: (locId, fav) => {
      const item = state.grid.items.find((x) => x.location_id === locId);
      if (item) item.is_favorite = fav;
      const btn = viewRoot.querySelector(`.fav-btn[data-fav-loc="${locId}"]`);
      if (btn) {
        btn.classList.toggle("on", fav);
        btn.innerHTML = heartSvg(fav);
      }
      if (state.view === "favorites" && !fav) loadGrid(true, { silent: true, preserveScroll: true });
    },
    onItemDeleted: (locId) => {
      const removed = state.grid.items.find((x) => x.location_id === locId);
      state.grid.items = state.grid.items.filter((x) => x.location_id !== locId);
      if (removed) {
        state.grid.total = Math.max(0, state.grid.total - 1);
        state.grid.totalBytes = Math.max(0, state.grid.totalBytes - (removed.file_size || 0));
      }
      state.gridViewCache = {};
      if (["timeline", "favorites", "game_detail"].includes(state.view)) renderGridCards();
      if (state.view === "games" || state.view === "game_detail") loadGames();
    },
    onClosed: (lastLocId) => {
      const el = lastLocId ? viewRoot.querySelector(`#gallery-body .photo-card[data-loc-id="${lastLocId}"]`) : null;
      if (el) {
        viewRoot.querySelectorAll(".photo-card.return-highlight").forEach((c) => c.classList.remove("return-highlight"));
        el.classList.add("return-highlight");
        el.scrollIntoView({ block: "nearest" });
        el.focus({ preventScroll: true });
      } else {
        viewRoot.scrollTop = savedTop;
      }
    },
  });
}

function openPreviewModal(it) {
  const wrap = document.createElement("div");
  const stage = document.createElement("div");
  stage.className = "preview-stage";
  const img = document.createElement("img");
  img.src = `/img/${it.location_id}/thumb?size=1024`;
  img.alt = it.title;
  stage.appendChild(img);
  img.onerror = () => {
    stage.innerHTML = `<div class="corrupt-box" style="padding:30px">原图暂时离线或无法生成预览</div>`;
  };
  wrap.appendChild(stage);
  const tbl = document.createElement("table");
  tbl.className = "meta-table";
  tbl.style.marginTop = "12px";
  const timeSourceText = it.time_source === "exif" ? "EXIF 拍摄时间" : "文件修改时间（mtime）";
  tbl.innerHTML = `<tbody>
    <tr><td>文件名</td><td>${esc(it.title)}</td></tr>
    <tr><td>分辨率 / 格式</td><td>${it.width} × ${it.height} · ${esc(it.format)}</td></tr>
    <tr><td>文件大小</td><td>${fmtBytes(it.file_size)}</td></tr>
    <tr><td>排序时间</td><td>${new Date(it.sort_time * 1000).toLocaleString("zh-CN")}（来源：${timeSourceText}）</td></tr>
    <tr><td>创建时间</td><td>${it.ctime ? new Date(it.ctime * 1000).toLocaleString("zh-CN") : "-"}</td></tr>
    <tr><td>所属来源</td><td>${esc(it.source_label)}（${it.source_kind === "steam" ? "Steam" : "Snipaste"}）</td></tr>
    ${it.game_name ? `<tr><td>所属游戏</td><td>${esc(it.game_name)}${it.steam_account_id ? `（账号目录 ${esc(it.steam_account_id)}）` : ""}</td></tr>` : ""}
  </tbody>`;
  wrap.appendChild(tbl);
  openModal({ title: "缩略预览与文件信息", contentEl: wrap, wide: true });
}

// ================= 游戏库（P06 基础聚合、封面与别名） =================
async function loadGames() {
  if (state.gamesLoading) return;
  state.gamesLoading = true;
  try {
    const d = await api.games();
    state.games = d.games;
  } catch (e) {
    showToast("加载游戏库失败：" + e.message);
  } finally {
    state.gamesLoading = false;
  }
  if (state.view === "games") renderGamesGridOnly();
  renderTopbar();
}

function renderGamesView() {
  viewRoot.innerHTML = `<div class="games-wrap">
    <div class="chip-row" style="justify-content:space-between;margin-bottom:18px">
      <div style="font-size:13px;color:var(--text-secondary)">按 AppID 合并多账号截图；名称优先级：手动别名 &gt; 本地 manifest &gt; 未知游戏 (AppID)。</div>
      <button class="btn btn-secondary" id="games-refresh-btn" type="button">刷新列表</button>
    </div>
    <div id="games-grid-slot"></div>
  </div>`;
  document.getElementById("games-refresh-btn").onclick = () => loadGames();
  if (!state.games.length && !state.gamesLoading) loadGames();
  else renderGamesGridOnly();
}

function renderGamesGridOnly() {
  const slot = document.getElementById("games-grid-slot");
  if (!slot) return;
  if (!state.games.length) {
    const hasAnySource = state.sources.length > 0;
    slot.innerHTML = `<div class="info-card" style="text-align:center;padding:38px 24px">
      <h2 style="margin:0 0 10px;font-size:18px">${hasAnySource ? "还没有 Steam 游戏卡片" : "添加第一个截图文件夹"}</h2>
      <p style="color:var(--text-secondary);margin:0 0 18px">${hasAnySource ? "当前来源中没有已归属的 Steam 游戏截图；Snipaste 截图可在左侧「Snipaste 时间线」浏览。" : "图迹只索引你明确添加的目录（PNG/JPG 静态截图）。原图不会被移动或修改；Steam 截图按游戏封面聚合，Snipaste 按独立时间线浏览。"}</p>
      <button class="btn btn-primary" id="${hasAnySource ? "games-go-timeline" : "empty-add-src-btn"}" type="button">${hasAnySource ? "去 Snipaste 时间线看看" : "选择来源文件夹…"}</button>
    </div>`;
    slot.querySelector("button").onclick = hasAnySource ? (() => switchView("timeline")) : openAddSourceModal;
    return;
  }
  slot.innerHTML = `<div class="game-grid">${state.games.map((g) => `
    <div class="game-card" role="button" tabindex="0" data-game-id="${g.id}">
      <div class="game-cover-wrap">
        <div class="game-cover-placeholder">${esc((g.name || "游").slice(0, 1))}</div>
        ${g.has_cover ? `<img src="${g.cover_url}" alt="${esc(g.name)} 封面" loading="lazy">` : ""}
      </div>
      <div class="game-card-body">
        <div class="game-card-name" title="${esc(g.name)}">${esc(g.name)}</div>
        <div class="game-card-meta">${g.screenshot_count} 张${g.account_count > 1 ? ` · 合并 ${g.account_count} 个账号` : ""}${g.appid != null ? ` · AppID ${g.appid}` : " · 自定义分组"}</div>
        <div style="margin-top:8px;display:flex;gap:8px">
          <button class="btn btn-secondary btn-sm" data-act="enter-game" type="button">查看截图</button>
          <button class="btn btn-secondary btn-sm" data-act="rename-game" type="button">改别名</button>
        </div>
      </div>
    </div>`).join("")}</div>`;
  slot.querySelectorAll(".game-card").forEach((card) => {
    const gid = Number(card.getAttribute("data-game-id"));
    const g = state.games.find((x) => x.id === gid);
    if (!g) return;
    const enter = () => {
      state.detailGame = { id: g.id, name: g.name, appid: g.appid };
      switchView("game_detail");
    };
    card.querySelector('[data-act="enter-game"]').onclick = (e) => {
      e.stopPropagation();
      enter();
    };
    card.querySelector(".game-cover-wrap").onclick = enter;
    card.querySelector(".game-card-name").onclick = enter;
    card.querySelector('[data-act="rename-game"]').onclick = (e) => {
      e.stopPropagation();
      openGameAliasModal(g);
    };
    // P12 键盘与整卡可用性修正：卡片已标 role="button"，整卡非按钮区域点击与 Enter/Space 均应进入详情
    card.onclick = (e) => {
      if (e.target.closest("button")) return;
      enter();
    };
    card.onkeydown = (e) => {
      if ((e.key === "Enter" || e.key === " ") && e.target === card) {
        e.preventDefault();
        enter();
      }
    };
  });
}

// ================= 来源管理 =================
async function loadSources() {
  if (state.sourcesLoading) return;
  state.sourcesLoading = true;
  try {
    const d = await api.sources();
    state.sources = d.sources;
    state.sourceCount = state.sources.length;
    renderBanners();
    renderSidebar();
    if (state.view === "sources") renderSourcesView();
    else if (state.view === "timeline") renderTimelineChipsInto(document.getElementById("timeline-source-chips"));
  } catch (e) {
    showToast("读取来源列表失败：" + e.message);
  } finally {
    state.sourcesLoading = false;
  }
}

function renderSourcesView() {
  const wrap = document.createElement("div");
  wrap.className = "sources-wrap";
  wrap.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px;gap:12px;flex-wrap:wrap">
      <div style="font-size:13px;color:var(--text-secondary)">支持 PNG / JPG / JPEG；自动排除 Steam 自带 thumbnails 与隐藏目录；Steam 安装根只扫 userdata 不扫游戏素材</div>
      <button class="btn btn-primary" id="src-add-main-btn" type="button" data-open-add-source>${icon("plus")} 添加来源目录</button>
    </div>
    <div id="src-discovery-slot"></div>
    <div id="src-list-slot" class="source-list"></div>
    <div style="margin-top:22px"><button class="btn btn-secondary" id="btn-view-issues" type="button">查看最近损坏/隔离记录</button></div>`;
  viewRoot.innerHTML = "";
  viewRoot.appendChild(wrap);
  wrap.querySelector("#src-add-main-btn").onclick = openAddSourceModal;
  wrap.querySelector("#btn-view-issues").onclick = openIssuesModal;
  renderDiscoveryCard();
  renderSourceCards();
}

function renderDiscoveryCard() {
  const box = document.getElementById("src-discovery-slot");
  if (!box) return;
  const r = state.discoveryResult;
  let inner = `<div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap">
    <div><strong style="font-size:14px">候选目录发现（只读，不自动收录）</strong>
      <div style="font-size:12px;color:var(--text-secondary);margin-top:4px">仅在点击按钮后只读检查 Steam 安装路径与本机库列表（libraryfolders.vdf）；Snipaste 请手动添加目录。</div></div>
    <button class="btn btn-secondary" id="btn-discover-sources" type="button" ${state.discoveryLoading ? "disabled" : ""}>${state.discoveryLoading ? "正在查找…" : "查找候选目录"}</button>
  </div>`;
  if (r) {
    if (r.candidates && r.candidates.length) {
      inner += `<div class="candidate-list">${r.candidates.map((c, idx) => {
        const normP = (p) => String(p || "").replace(/\\/g, "/").toLowerCase().replace(/\/+$/, "");
        const isAddedNow = c.already_added || state.sources.some((s) => normP(s.root_path) === normP(c.path));
        const disabled = isAddedNow || c.overlap_label;
        const tag = isAddedNow ? "已在来源列表" : c.overlap_label ? `与“${esc(c.overlap_label)}”重叠` : `<button class="btn btn-primary btn-sm" data-cand-add="${idx}" type="button">确认添加</button>`;
        return `<div class="candidate-row">
          <div style="min-width:0;flex:1">
            <div class="candidate-path">${esc(c.path)}</div>
            <div class="candidate-basis">${esc(c.basis)}</div>
          </div>
          <div style="flex-shrink:0">${disabled ? `<span style="font-size:12px;color:var(--text-tertiary)">${tag}</span>` : tag}</div>
        </div>`;
      }).join("")}</div>`;
    } else {
      inner += `<div style="font-size:12.5px;color:var(--text-secondary);margin-top:10px">未自动找到含 userdata 的 Steam 目录候选；你可以在右上角手动选择或粘贴截图文件夹路径。</div>`;
    }
    if (r.extra_libraries && r.extra_libraries.length) {
      inner += `<div style="font-size:12px;color:var(--text-tertiary);margin-top:8px">另发现 ${r.extra_libraries.length} 个游戏库目录（其本地 appmanifest 将在确认添加候选后用于解析游戏名，不作为截图来源收录）。</div>`;
    }
    if (r.notes && r.notes.length) {
      inner += `<div style="font-size:11.5px;color:var(--text-tertiary);margin-top:6px">${esc(r.notes[0])}</div>`;
    }
  }
  box.innerHTML = `<div class="discovery-card" style="margin-bottom:18px">${inner}</div>`;
  box.querySelector("#btn-discover-sources").onclick = async () => {
    state.discoveryLoading = true;
    renderDiscoveryCard();
    try {
      state.discoveryResult = await api.discoverSources();
    } catch (e) {
      showToast("查找候选失败：" + e.message);
    } finally {
      state.discoveryLoading = false;
    }
    renderDiscoveryCard();
  };
  box.querySelectorAll("[data-cand-add]").forEach((btn) => {
    btn.onclick = async () => {
      const idx = Number(btn.getAttribute("data-cand-add"));
      const c = state.discoveryResult && state.discoveryResult.candidates[idx];
      if (!c) return;
      btn.disabled = true;
      try {
        const res = await api.addSource({
          kind: "steam",
          root_path: c.path,
          manifest_dirs: state.discoveryResult.manifest_dirs || [],
        });
        showToast(`已添加“${res.source.label}”（${res.source.detected_label || "截图目录"}），正在后台扫描`);
        state.gridViewCache = {};
        await loadSources();
        renderDiscoveryCard();
      } catch (e) {
        showToast("添加失败：" + e.message);
        btn.disabled = false;
      }
    };
  });
}

function openBindingModal(s) {
  const f = document.createElement("div");
  f.innerHTML = `
    <p style="margin:0 0 12px;color:var(--text-secondary);font-size:12.5px;line-height:1.65">当前来源识别为「${esc(s.detected_label)}」。标准路径（<code>760/remote/&lt;AppID&gt;/screenshots</code>）始终优先按路径 AppID 识别；下方设置用于给<strong>无法从路径识别的自定义目录文件</strong>指定归属，二选一填写，全部留空则清除自定义绑定。</p>
    <div class="form-field"><label for="bind-appid-input">绑定 Steam AppID（纯数字，如 12345）</label>
      <input id="bind-appid-input" class="text-input" style="width:100%" value="${s.steam_appid != null ? s.steam_appid : ""}" placeholder="留空则不绑定 AppID"></div>
    <div class="form-field"><label for="bind-custom-name-input">或：自定义游戏/分组备注名（无 AppID 时）</label>
      <input id="bind-custom-name-input" class="text-input" style="width:100%" value="${esc(s.custom_game_name || "")}" placeholder="例如：我的私藏截图集"></div>
    <div id="bind-modal-error" style="color:var(--danger);font-size:12.5px;margin-top:6px"></div>`;
  openModal({
    title: `归属设置 · ${s.label}`,
    contentEl: f,
    wide: true,
    buttons: [
      { label: "取消" },
      {
        label: "保存归属",
        style: "primary",
        id: "bind-save-btn",
        closeOnClick: false,
        onClick: async (cardEl, h) => {
          const rawApp = cardEl.querySelector("#bind-appid-input").value.trim();
          const custom = cardEl.querySelector("#bind-custom-name-input").value.trim();
          const errEl = cardEl.querySelector("#bind-modal-error");
          let appid = null;
          if (rawApp) {
            if (!/^\d+$/.test(rawApp) || Number(rawApp) <= 0) {
              errEl.textContent = "AppID 必须为正整数（纯数字）";
              return false;
            }
            appid = Number(rawApp);
          }
          if (appid !== null && custom) {
            errEl.textContent = "AppID 与自定义备注名请只填一项";
            return false;
          }
          try {
            await api.setSourceBinding(s.id, { steam_appid: appid, custom_game_name: custom || null });
            state.gridViewCache = {};
            await loadSources();
            showToast("来源归属已更新并重新计算索引归属");
            h.close();
          } catch (e) {
            errEl.textContent = e.message || String(e);
            return false;
          }
        },
      },
    ],
  });
}

function renderSourceCards() {
  const slot = document.getElementById("src-list-slot");
  if (!slot) return;
  if (!state.sources.length) {
    slot.innerHTML = `<div class="info-card"><h2>还没有来源目录</h2><p>点击右上角「添加来源目录」，粘贴或选择你的 Snipaste 保存目录或 Steam 目录即可开始建立本地只读索引。</p></div>`;
    return;
  }
  slot.innerHTML = "";
  const statusMap = { ok: ["正常", "ok"], offline: ["离线/不可用", "offline"], missing: ["目录缺失", "offline"], denied: ["无读取权限", "deny"], invalid: ["无效目录", "deny"] };
  for (const s of state.sources) {
    const card = document.createElement("div");
    card.className = "source-card";
    card.setAttribute("data-source-card", String(s.id));
    const [stText, stCls] = statusMap[s.status] || [s.status, "ok"];
    card.innerHTML = `
      <div class="source-card-top">
        <div class="source-card-icon">${icon("folder")}</div>
        <div style="min-width:0">
          <div class="source-card-title">${esc(s.label)} <span style="font-size:11px;color:var(--text-tertiary);font-weight:400;margin-left:4px">${s.kind === "steam" ? "Steam" : "Snipaste"}</span></div>
          <div class="source-card-path">${esc(s.root_path)}</div>
          <div style="font-size:11.5px;color:var(--accent);margin-top:4px">${esc(s.detected_label || (s.kind === "steam" ? "Steam 目录" : "Snipaste 目录"))}</div>
        </div>
        <div class="source-card-actions">
          <span class="source-status-pill ${stCls}">${stText}</span>
          <button class="btn btn-secondary btn-sm" data-act="scan" type="button">立即扫描</button>
          ${s.kind === "steam" ? `<button class="btn btn-secondary btn-sm" data-act="binding" type="button">归属设置</button>` : ""}
          <button class="btn btn-secondary btn-sm" data-act="rename" type="button">重命名</button>
          <button class="btn btn-secondary btn-sm" data-act="remove" type="button" style="color:var(--danger)">移除</button>
        </div>
      </div>
      <div class="source-card-foot">
        <span>已索引：${s.image_count} 张</span>
        <span>容量：${fmtBytes(s.image_bytes || 0)}</span>
        ${s.steam_account_count ? `<span>合并 ${s.steam_account_count} 个账号</span>` : ""}
        <span>上次扫描：${s.last_scan_at ? new Date(s.last_scan_at * 1000).toLocaleString("zh-CN") : "尚未扫描"}</span>
        <label><input type="checkbox" data-toggle="enabled" ${s.enabled ? "checked" : ""}>启用来源</label>
        <label><input type="checkbox" data-toggle="watch" ${s.watch_enabled ? "checked" : ""} ${!s.enabled ? "disabled" : ""}>实时监听${s.watching ? "（监听中）" : ""}</label>
      </div>`;
    card.querySelector('[data-act="scan"]').onclick = async () => {
      try {
        await api.scanSource(s.id);
        showToast(`已开始扫描“${s.label}”`);
      } catch (e) {
        showToast("启动扫描失败：" + e.message);
      }
    };
    const bindingBtn = card.querySelector('[data-act="binding"]');
    if (bindingBtn) bindingBtn.onclick = () => openBindingModal(s);
    card.querySelector('[data-act="rename"]').onclick = () => {
      const f = document.createElement("div");
      f.className = "form-field";
      const inp = document.createElement("input");
      inp.className = "text-input";
      inp.style.width = "100%";
      inp.value = s.label;
      f.appendChild(inp);
      openModal({
        title: "重命名来源",
        contentEl: f,
        buttons: [
          { label: "取消" },
          {
            label: "保存",
            style: "primary",
            onClick: async () => {
              try {
                await api.patchSource(s.id, { label: inp.value });
                await loadSources();
                showToast("来源名称已更新");
              } catch (e) {
                showToast("保存失败：" + e.message);
                return false;
              }
            },
          },
        ],
      });
    };
    card.querySelector('[data-act="remove"]').onclick = async () => {
      const ok = await confirmDialog({
        title: `移除来源“${s.label}”？`,
        message: "只会从图迹的数据库中移除该来源及其索引记录，绝不移动或删除磁盘上的原图文件。",
        confirmLabel: "确认移除",
        danger: true,
      });
      if (!ok) return;
      try {
        await api.deleteSource(s.id);
        state.gridViewCache = {};
        await loadSources();
        showToast("来源已移除，磁盘原图未做任何改动");
      } catch (e) {
        showToast("移除失败：" + e.message);
      }
    };
    card.querySelectorAll("[data-toggle]").forEach((cb) => {
      cb.onchange = async () => {
        const key = cb.getAttribute("data-toggle") === "enabled" ? "enabled" : "watch_enabled";
        try {
          await api.patchSource(s.id, { [key]: cb.checked });
          await loadSources();
        } catch (e) {
          cb.checked = !cb.checked;
          showToast("设置失败：" + e.message);
        }
      };
    });
    slot.appendChild(card);
  }
}

function openAddSourceModal() {
  const form = document.createElement("div");
  form.innerHTML = `
    <p style="margin:0;color:var(--text-secondary);font-size:12.5px;line-height:1.6">正式产品只索引你在这里明确添加的目录。可先尝试系统原生选择窗口，或直接粘贴完整目录路径。</p>
    <div class="form-field"><label for="src-kind-select">来源类型</label>
      <select id="src-kind-select" class="select-control" style="width:100%">
        <option value="snipaste">Snipaste 截图保存目录</option>
        <option value="steam">Steam 截图根目录（含 userdata）</option>
      </select>
    </div>
    <div class="form-field"><label for="src-label-input">来源显示名称（可选）</label><input id="src-label-input" class="text-input" style="width:100%" placeholder="留空则按文件夹名自动命名"></div>
    <div class="form-field"><label for="src-path-input">文件夹绝对路径</label>
      <div class="field-row">
        <input id="src-path-input" class="text-input" placeholder="例如 D:/Screenshots 或 D:/Steam/userdata">
        <button class="btn btn-secondary" id="src-browse-btn" type="button" style="flex-shrink:0">系统选择窗口…</button>
      </div>
    </div>
    <div id="src-modal-error-slot"></div>`;

  const handle = openModal({
    title: "添加截图来源目录",
    contentEl: form,
    wide: true,
    buttons: [
      { label: "取消" },
      {
        label: "添加并开始扫描",
        style: "primary",
        id: "src-submit-btn",
        closeOnClick: false,
        onClick: async (card, h) => {
          const errSlot = card.querySelector("#src-modal-error-slot");
          errSlot.innerHTML = "";
          const kind = card.querySelector("#src-kind-select").value;
          const label = card.querySelector("#src-label-input").value.trim();
          const rootPath = card.querySelector("#src-path-input").value.trim();
          try {
            const res = await api.addSource({ kind, root_path: rootPath, label: label || undefined });
            h.close();
            state.gridViewCache = {};
            await loadSources();
            showToast(`已添加“${res.source.label}”（${res.source.detected_label || "截图目录"}），正在后台扫描`);
            if (res.source.kind === "steam") {
              loadGames();
              switchView("games");
            } else {
              state.timelineFilterSource = null;
              switchView("timeline");
            }
          } catch (e) {
            errSlot.innerHTML = `<div class="modal-error" id="src-modal-error">${esc(e.message || e)}</div>`;
            return false; // 保留弹窗供修改后重试
          }
        },
      },
    ],
  });
  void handle;

  form.querySelector("#src-browse-btn").onclick = async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = "正在打开窗口…";
    try {
      const d = await api.chooseFolder();
      if (d.path) form.querySelector("#src-path-input").value = d.path;
      else showToast("未选择目录（可手动粘贴路径）");
    } catch (e2) {
      showToast("系统选择窗口不可用，请手动粘贴路径：" + e2.message);
    } finally {
      btn.disabled = false;
      btn.textContent = "系统选择窗口…";
    }
  };
}

async function openIssuesModal() {
  try {
    const d = await api.issues();
    const wrap = document.createElement("div");
    if (!d.issues.length) {
      wrap.innerHTML = `<p style="color:var(--text-secondary)">最近没有损坏或被隔离的文件记录。</p>`;
    } else {
      const codeText = {
        DECODE_FAILED: "损坏或写入未完成",
        EMPTY_FILE: "0 字节空文件",
        FILE_TOO_LARGE: "文件过大",
        DIMENSION_LIMIT: "尺寸超限",
        UNSUPPORTED_FORMAT: "编码格式不符",
        FILE_MISSING: "读取时已消失",
      };
      wrap.innerHTML = `<table class="meta-table"><tbody>${d.issues
        .map((x) => `<tr><td style="word-break:break-all;color:var(--text-primary)">${esc(x.file_name)}<div style="color:var(--text-tertiary);font-size:11px">${esc(codeText[x.reason_code] || x.reason_code)}</div></td><td style="font-size:12px;color:var(--text-secondary)">${esc(x.detail || "")}</td></tr>`)
        .join("")}</tbody></table>`;
    }
    openModal({ title: "最近损坏 / 隔离文件记录（仅跳过入库，不修改原文件）", contentEl: wrap, wide: true });
  } catch (e) {
    showToast("读取记录失败：" + e.message);
  }
}

// ================= 扫描进度轮询与浮动胶囊 =================
let scanPillEl = null;

function ensureScanPill() {
  if (scanPillEl) return scanPillEl;
  scanPillEl = document.createElement("div");
  scanPillEl.className = "scan-pill";
  scanPillEl.id = "scan-pill";
  scanPillEl.style.display = "none";
  scanPillEl.setAttribute("role", "status");
  scanPillEl.innerHTML = `
    <div class="scan-pill-head">
      <div class="scan-pill-title">${icon("scan")}<span>正在扫描（实时增量）</span></div>
      <button class="btn btn-secondary btn-sm" id="scan-cancel-btn" type="button">取消任务</button>
    </div>
    <div class="scan-pill-counters" id="scan-counters"></div>
    <div class="scan-pill-sub">总量未知，不显示估算百分比；已提交批次可随时安全中断</div>
    <div class="scan-pill-actions" id="scan-pill-extra"></div>`;
  document.body.appendChild(scanPillEl);
  return scanPillEl;
}

function scheduleRefreshAfterScan() {
  if (state.refreshTimer) clearTimeout(state.refreshTimer);
  state.refreshTimer = setTimeout(async () => {
    await loadSources();
    await refreshStorage();
    try {
      const b = await api.bootstrap();
      state.libraryCount = b.library_count;
      state.sourceCount = b.source_count;
      renderSidebar();
    } catch (_) {}
    if (["timeline", "favorites", "game_detail"].includes(state.view)) {
      await loadGrid(true, { silent: true, preserveScroll: true });
    }
    if (state.view === "games" || state.view === "game_detail") loadGames();
  }, 500);
}

function startTaskPolling() {
  if (state.taskPollStarted) return;
  state.taskPollStarted = true;
  ensureScanPill();
  let inFlight = false;
  const tick = async () => {
    if (inFlight) return;
    inFlight = true;
    try {
      const d = await api.activeTasks();
      const active = d.tasks.filter((t) => t.kind.startsWith("scan"));
      const fin = d.recent_finished || [];
      if (state.seenFinishedSeq === null) {
        // 首次轮询只建立序号基线，避免把页面打开前已完成的任务误报为新完成
        state.seenFinishedSeq = fin.reduce((m, t) => Math.max(m, t.finished_seq || 0), 0);
      } else {
        const fresh = fin.filter((t) => (t.finished_seq || 0) > state.seenFinishedSeq);
        if (fresh.length) {
          state.seenFinishedSeq = fin.reduce((m, t) => Math.max(m, t.finished_seq || 0), state.seenFinishedSeq);
          fresh.slice().reverse().forEach((t) => {
            if (t.kind && t.kind.startsWith("scan")) {
              if (t.state === "done") showToast(t.message || "扫描完成");
              else if (t.state === "cancelled") showToast("扫描已取消，已保留完成批次");
              else if (t.state === "failed") showToast("扫描提示：" + (t.message || "已停止"));
            }
          });
          scheduleRefreshAfterScan();
        }
      }

      const rev = typeof d.library_rev === "number" ? d.library_rev : null;
      if (rev !== null) {
        if (state.libraryRev === null || state.libraryRev === undefined) state.libraryRev = rev;
        else if (rev !== state.libraryRev) {
          state.libraryRev = rev;
          if (!active.length) scheduleRefreshAfterScan();
        }
      }

      if (active.length) {
        const pill = ensureScanPill();
        pill.style.display = "block";
        const t = active[0];
        const c = t.counters || {};
        pill.querySelector("#scan-counters").textContent =
          active.length > 1
            ? `队列 ${active.length} 项 · 当前已发现 ${c.discovered ?? 0} · 入库/更新 ${c.indexed ?? 0} · 跳过 ${c.skipped ?? 0} · 失败 ${c.failed ?? 0}`
            : `已发现 ${c.discovered ?? 0} · 新增/更新 ${c.indexed ?? 0} · 跳过 ${c.skipped ?? 0} · 失败隔离 ${c.failed ?? 0}`;
        const extra = pill.querySelector("#scan-pill-extra");
        extra.innerHTML = "";
        if ((c.failed ?? 0) > 0) {
          const bIssues = document.createElement("button");
          bIssues.className = "btn btn-secondary btn-sm";
          bIssues.type = "button";
          bIssues.textContent = "查看隔离明细";
          bIssues.onclick = openIssuesModal;
          extra.appendChild(bIssues);
        }
        pill.querySelector("#scan-cancel-btn").onclick = async () => {
          try {
            await api.cancelTask(t.task_id);
            showToast("已请求取消，正在安全完成当前批次");
          } catch (e) {
            showToast("取消失败：" + e.message);
          }
        };
      } else if (scanPillEl) {
        scanPillEl.style.display = "none";
      }
    } catch (_) {
      // 后端暂不可达时连接横幅已在设置或页面中展示，轮询静默重试
    } finally {
      inFlight = false;
    }
  };
  tick();
  setInterval(tick, 1000);
}

// ================= 概览与设置（保留 P04 真实链路） =================
function renderOverview() {
  const hasSrc = state.sourceCount > 0;
  viewRoot.innerHTML = `
    <div class="overview-wrap">
      <section class="settings-section">
        <div class="info-card">
          <h2>${hasSrc ? `已接入 ${state.sourceCount} 个来源、${state.libraryCount} 张截图` : "欢迎使用图迹"}</h2>
          <p>${hasSrc ? "图库只读取已添加来源中的静态截图建立本地索引，原图保持在原处。" : "当前尚未添加截图来源，因此图库为空。正式模式不会显示任何示例或模拟图片。请前往「来源」页添加你的 Snipaste 或 Steam 截图目录。"}<br>
          支持启动增量同步、手动扫描与运行期实时监听；关闭窗口即完全退出，不后台常驻。</p>
          <div style="margin-top:18px;display:flex;gap:10px">
            <button class="btn btn-primary" id="overview-go-gallery" type="button">${hasSrc ? "查看图库" : "添加来源并浏览图库"}</button>
            <button class="btn btn-secondary" id="overview-go-settings" type="button">前往设置</button>
          </div>
        </div>
      </section>
      <section class="settings-section">
        <h3 class="settings-section-title">本地运行与存储状态</h3>
        <div class="settings-group"><table class="meta-table"><tbody>
          <tr><td>本地数据目录</td><td id="storage-data-dir">读取中…</td></tr>
          <tr><td>数据存放模式</td><td id="storage-mode">读取中…</td></tr>
          <tr><td>数据库文件大小</td><td id="storage-db-size">读取中…</td></tr>
          <tr><td>缩略图缓存占用</td><td id="storage-cache-size">读取中…</td></tr>
          <tr><td>磁盘可用空间</td><td id="storage-disk-free">读取中…</td></tr>
        </tbody></table></div>
      </section>
    </div>`;
  document.getElementById("overview-go-gallery").onclick = () => switchView("sources");
  document.getElementById("overview-go-settings").onclick = () => switchView("settings");
  updateStorageDOM();
}

function renderSettings() {
  renderSettingsView({
    state,
    viewRoot,
    commitPatch,
    refreshStorage,
    switchView,
    applyTheme,
    updateStorageDOM,
    updateErrorBox,
  });
}

function setControlsDisabled(flag) {
  viewRoot.querySelectorAll("[data-set-key], [data-set-bool]").forEach((el) => {
    el.disabled = flag;
  });
}

function syncSettingControls() {
  syncSettingsControls(state.settings, state.saving, viewRoot);
}

function updateErrorBox() {
  const slot = document.getElementById("settings-error-slot");
  if (!slot) return;
  slot.innerHTML = "";
  if (!state.saveError) return;
  const box = document.createElement("div");
  box.className = "error-box";
  box.id = "settings-error-box";
  box.setAttribute("role", "alert");
  const span = document.createElement("span");
  span.textContent = "设置未能保存到本地数据库：" + state.saveError;
  const btn = document.createElement("button");
  btn.className = "btn btn-secondary";
  btn.type = "button";
  btn.textContent = "重试上次修改";
  btn.onclick = () => {
    if (state.failedPatch) commitPatch(state.failedPatch);
  };
  box.append(span, btn);
  slot.appendChild(box);
}

function applyLocalThemeAndControls() {
  applyTheme();
  syncSettingControls();
  applyGridVisualPrefs();
}

async function commitPatch(patch) {
  if (state.saving) return;
  const previous = { ...state.settings };
  state.saving = true;
  state.settings = { ...state.settings, ...patch };
  applyLocalThemeAndControls();

  try {
    const confirmed = await api.patchSettings(patch);
    state.settings = { ...confirmed };
    state.lastSavedAt = new Date();
    state.saveError = "";
    state.failedPatch = null;
    setServerOk(true);
    applyLocalThemeAndControls();
    const statusEl = document.getElementById("save-status-text");
    if (statusEl) statusEl.textContent = "已保存到本地 · " + state.lastSavedAt.toLocaleTimeString("zh-CN");
    updateErrorBox();
  } catch (err) {
    state.settings = previous;
    state.saveError = err.message || "未知错误";
    state.failedPatch = { ...patch };
    applyLocalThemeAndControls();
    setServerOk(err.status !== 0);
    updateErrorBox();
    if (err.status === 0) showToast("本地后端连接失败，设置未保存");
  } finally {
    state.saving = false;
    syncSettingControls();
  }
}

applyTheme();
renderSidebar();
bootstrap();
