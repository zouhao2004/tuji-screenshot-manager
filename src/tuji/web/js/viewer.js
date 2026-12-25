import { api } from "./api.js";
import { openModal, showToast } from "./components.js";

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function fmtBytes(n) {
  if (n == null) return "-";
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  if (n < 1024 * 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + " MB";
  return (n / (1024 * 1024 * 1024)).toFixed(2) + " GB";
}

function gcd(a, b) {
  a = Math.abs(a); b = Math.abs(b);
  while (b) { const t = b; b = a % b; a = t; }
  return a || 1;
}

function aspectLabel(w, h) {
  if (!w || !h) return "-";
  const g = gcd(w, h);
  const rw = w / g, rh = h / g;
  if (rw <= 32 && rh <= 32) return `${rw}:${rh}`;
  return `${(w / h).toFixed(2)}:1`;
}

const MIN_SCALE_ABS = 0.2;
const MAX_SCALE_ABS = 6.0;

const vs = {
  open: false,
  root: null,
  seq: [],
  idx: 0,
  details: new Map(),
  infoReqSeq: 0,
  mode: "fit",
  scale: 1,
  tx: 0,
  ty: 0,
  nw: 0,
  nh: 0,
  loadedOk: false,
  fileMissing: false,
  dragging: false,
  dragStart: null,
  moved: false,
  inspectorOpen: false,
  hideTimer: null,
  autohideSec: 3,
  lastActive: Date.now(),
  hoverChrome: false,
  loadingMore: false,
  isFav: false,
  hooks: {},
  lastAnchorLocId: null,
};

export function isViewerOpen() {
  return vs.open;
}

function currentLocId() {
  return vs.seq[vs.idx] ?? null;
}

function fullUrlFor(locId) {
  return `/img/${locId}/full`;
}

function isTypingTarget(el) {
  if (!el) return false;
  const tag = (el.tagName || "").toLowerCase();
  return tag === "input" || tag === "textarea" || tag === "select" || el.isContentEditable;
}

function stageSize() {
  const st = vs.root.querySelector("#viewer-stage");
  return { w: st.clientWidth, h: st.clientHeight };
}

function applyTransform() {
  const img = vs.root.querySelector("#viewer-main-img");
  if (img) {
    img.style.width = (vs.nw || 0) + "px";
    img.style.height = (vs.nh || 0) + "px";
    img.style.transform = `translate(${vs.tx.toFixed(2)}px, ${vs.ty.toFixed(2)}px) scale(${vs.scale.toFixed(5)})`;
  }
  const lbl = vs.root.querySelector("#viewer-zoom-label");
  if (lbl) lbl.textContent = Math.round(vs.scale * 100) + "%";
}

function fitScaleFor(nw, nh) {
  const { w, h } = stageSize();
  const availW = Math.max(80, w - 80);
  const availH = Math.max(80, h - 120);
  return Math.min(availW / nw, availH / nh);
}

function resetFit() {
  if (!vs.nw || !vs.nh) return;
  const s = fitScaleFor(vs.nw, vs.nh);
  vs.mode = "fit";
  vs.scale = s;
  vs.tx = -(vs.nw * s) / 2;
  vs.ty = -(vs.nh * s) / 2;
  applyTransform();
}

function setScaleAtPoint(newScale, clientX, clientY, keepCustom = true) {
  const st = vs.root.querySelector("#viewer-stage").getBoundingClientRect();
  const cx = st.left + st.width / 2;
  const cy = st.top + st.height / 2;
  const px = clientX - cx;
  const py = clientY - cy;
  const minS = Math.min(MIN_SCALE_ABS, fitScaleFor(vs.nw || 100, vs.nh || 100));
  const maxS = Math.max(MAX_SCALE_ABS, fitScaleFor(vs.nw || 100, vs.nh || 100));
  const s = Math.min(maxS, Math.max(minS, newScale));
  vs.tx = px - (px - vs.tx) * (s / vs.scale);
  vs.ty = py - (py - vs.ty) * (s / vs.scale);
  vs.scale = s;
  if (keepCustom) vs.mode = "custom";
  applyTransform();
}

function toggleFitOr100(clientX, clientY) {
  if (!vs.nw || !vs.nh) return;
  if (vs.mode === "fit" || Math.abs(vs.scale - 1) > 0.02) {
    const st = vs.root.querySelector("#viewer-stage").getBoundingClientRect();
    const x = clientX ?? st.left + st.width / 2;
    const y = clientY ?? st.top + st.height / 2;
    // 切到 100% 像素（1:1），以点击点为中心
    vs.mode = "custom";
    const s = 1;
    const prev = vs.scale;
    setScaleAtPoint(s, x, y);
    void prev;
  } else {
    resetFit();
  }
}

async function loadCurrent() {
  const locId = currentLocId();
  if (locId == null) return;
  vs.fileMissing = false;
  vs.loadedOk = false;
  vs.lastAnchorLocId = locId;
  updateChromeTexts();
  const img = vs.root.querySelector("#viewer-main-img");
  const missBox = vs.root.querySelector("#viewer-missing-box");
  missBox.style.display = "none";
  img.dataset.locId = String(locId);
  img.style.visibility = "hidden";

  const myLoadSeq = ++vs.infoReqSeq;
  // 大图原图流加载
  img.onload = () => {
    if (!vs.open || img.dataset.locId !== String(currentLocId())) return;
    vs.nw = img.naturalWidth || 1;
    vs.nh = img.naturalHeight || 1;
    vs.loadedOk = true;
    img.style.visibility = "visible";
    resetFit();
    updateChromeTexts();
  };
  img.onerror = () => {
    if (!vs.open || img.dataset.locId !== String(currentLocId())) return;
    vs.fileMissing = true;
    img.style.visibility = "hidden";
    missBox.style.display = "flex";
    updateChromeTexts();
  };
  img.src = fullUrlFor(locId);

  // 异步元数据详情（序号守卫，防止快速翻图旧响应覆盖新信息）
  const detailP = api.fetchImageDetail(locId)
    .then((d) => {
      vs.details.set(locId, d);
      if (vs.open && myLoadSeq === vs.infoReqSeq && currentLocId() === locId) {
        vs.isFav = !!d.is_favorite;
        updateInspector(d);
        updateChromeTexts();
      }
    })
    .catch(() => {});
  void detailP;
  preloadNeighbors();
}

function preloadNeighbors() {
  for (const off of [1, -1]) {
    const nid = vs.seq[vs.idx + off];
    if (nid != null) {
      const pre = new Image();
      pre.src = fullUrlFor(nid);
    }
  }
}

function updateChromeTexts() {
  if (!vs.root) return;
  const curId = currentLocId();
  const cached = vs.details.get(curId);
  const title = cached ? cached.title : "正在读取信息…";
  const titleEl = vs.root.querySelector("#viewer-title");
  titleEl.textContent = title; // P12：顶部只留文件名（序号计数统一由底部胶囊展示，消除重复）
  titleEl.title = title;
  const posEl = vs.root.querySelector("#viewer-pos-text");
  if (posEl) posEl.textContent = `${vs.idx + 1} / ${vs.seq.length}`;
  vs.root.querySelector("#viewer-prev-btn").disabled = vs.idx <= 0 && !vs.loadingMore;
  vs.root.querySelector("#viewer-next-btn").disabled = vs.idx >= vs.seq.length - 1;
  const favBtn = vs.root.querySelector("#viewer-fav-btn");
  const favNow = cached ? !!cached.is_favorite : vs.isFav;
  favBtn.classList.toggle("active", favNow);
  favBtn.textContent = favNow ? "已收藏" : "收藏";
}

function updateInspector(d) {
  const box = vs.root.querySelector("#viewer-inspector-body");
  if (!box) return;
  const dtStr = d.sort_time ? new Date(d.sort_time * 1000).toLocaleString("zh-CN") : "-";
  const ctimeStr = d.ctime ? new Date(d.ctime * 1000).toLocaleString("zh-CN") : "-";
  const timeBasis = d.time_source === "exif" ? "EXIF 拍摄时间" : "文件修改时间 (mtime)";
  box.innerHTML = `
    <div class="insp-group">
      <div class="insp-row"><span>文件名</span><b>${esc(d.title)}</b></div>
      <div class="insp-row"><span>分辨率</span><b>${d.width} × ${d.height}</b></div>
      <div class="insp-row"><span>宽高比</span><b>${aspectLabel(d.width, d.height)}</b></div>
      <div class="insp-row"><span>格式</span><b>${esc(d.format)}</b></div>
      <div class="insp-row"><span>大小</span><b>${fmtBytes(d.file_size)}</b></div>
    </div>
    <div class="insp-group">
      <div class="insp-row"><span>时间</span><b>${esc(dtStr)}</b></div>
      <div class="insp-row"><span>时间依据</span><b>${timeBasis}</b></div>
      <div class="insp-row"><span>创建时间</span><b>${esc(ctimeStr)}</b></div>
    </div>
    <div class="insp-group">
      <div class="insp-row"><span>来源</span><b>${esc(d.source_label)}（${d.source_kind === "steam" ? "Steam" : "Snipaste"}）</b></div>
      ${d.game_name ? `<div class="insp-row"><span>游戏</span><b>${esc(d.game_name)}</b></div>` : ""}
      ${d.steam_account_id ? `<div class="insp-row"><span>账号目录</span><b>${esc(d.steam_account_id)}</b></div>` : ""}
      <div class="insp-row"><span>收藏</span><b>${d.is_favorite ? "已收藏" : "未收藏"}</b></div>
    </div>
    <div class="insp-group">
      <div style="font-size:12px;color:var(--text-secondary);margin-bottom:6px">存储位置（只读）</div>
      <div class="insp-path">${esc(d.abs_path)}</div>
      <button class="btn btn-secondary btn-sm" id="inspector-copy-path" style="margin-top:10px" type="button">复制路径</button>
    </div>`;
  const cb = box.querySelector("#inspector-copy-path");
  if (cb) cb.onclick = () => copyPathToClipboard(d.abs_path);
}

function setInspector(open) {
  vs.inspectorOpen = open;
  vs.root.classList.toggle("inspector-open", open);
  vs.root.querySelector("#viewer-info-btn").classList.toggle("active", open);
  if (open) {
    const cur = currentLocId();
    const d = vs.details.get(cur);
    if (d) updateInspector(d);
  }
}

function bumpActivity() {
  vs.lastActive = Date.now();
  if (vs.root) vs.root.classList.remove("chrome-hidden");
}

function startAutoHide() {
  if (vs.hideTimer) clearInterval(vs.hideTimer);
  vs.lastActive = Date.now();
  const limitMs = Number(vs.autohideSec ?? 3) * 1000;
  if (limitMs <= 0) return; // 0 = 不自动隐藏
  vs.hideTimer = setInterval(() => {
    if (!vs.open) return;
    if (!vs.inspectorOpen && !vs.hoverChrome && Date.now() - vs.lastActive > limitMs) {
      vs.root.classList.add("chrome-hidden");
    }
  }, 250);
}

async function navigate(delta) {
  if (!vs.open || vs.loadingMore) return;
  bumpActivity();
  let nextIdx = vs.idx + delta;
  if (nextIdx < 0) {
    showToast("已经是第一张了");
    return;
  }
  if (nextIdx >= vs.seq.length) {
    if (typeof vs.hooks.onLoadMore === "function" && !vs.loadingMore) {
      vs.loadingMore = true;
      try {
        const freshIds = await vs.hooks.onLoadMore();
        if (Array.isArray(freshIds) && freshIds.length) {
          vs.seq = Array.from(new Set([...vs.seq, ...freshIds]));
        }
      } catch (_) {
      } finally {
        vs.loadingMore = false;
      }
    }
    if (nextIdx >= vs.seq.length) {
      showToast("已经是最后一张了");
      return;
    }
  }
  vs.idx = nextIdx;
  loadCurrent();
}

async function toggleFullscreen() {
  if (!vs.root) return;
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else await vs.root.requestFullscreen();
  } catch (e) {
    showToast("当前窗口环境未允许进入全屏（可用 Esc 退出或继续窗口内浏览）");
  }
}

async function copyPathToClipboard(pathStr) {
  if (!pathStr) return;
  try {
    await navigator.clipboard.writeText(pathStr);
    showToast("已复制文件完整路径");
  } catch (_) {
    const wrap = document.createElement("div");
    wrap.innerHTML = `<p style="font-size:12.5px;color:var(--text-secondary);margin:0 0 10px">当前环境限制了直接写入剪贴板，请选中下方路径后按 Ctrl+C 手动复制：</p>
      <input class="text-input" style="width:100%" readonly value="${esc(pathStr)}">`;
    openModal({ title: "手动复制文件路径", contentEl: wrap, wide: true, buttons: [{ label: "关闭" }] });
    const inp = wrap.querySelector("input");
    setTimeout(() => { inp.focus(); inp.select(); }, 30);
  }
}

async function runSystemAction(kind) {
  const locId = currentLocId();
  if (locId == null) return;
  try {
    const res = await api.systemAction(kind, locId);
    showToast(res.message || "已执行");
  } catch (e) {
    const box = document.createElement("div");
    box.innerHTML = `<p style="font-size:13px;line-height:1.7;color:var(--text-primary)">${esc(e.message || e)}</p>`;
    const actionTitle = kind === "reveal" ? "资源管理器定位未完成" : kind === "copy-image" ? "复制图片未完成" : "默认程序打开未完成";
    openModal({ title: actionTitle, contentEl: box, wide: true, buttons: [{ label: "知道了", style: "primary" }] });
  }
}

async function runDeleteFlow() {
  const locId = currentLocId();
  if (locId == null) return;
  let pf;
  try {
    pf = await api.preflightDelete(locId);
  } catch (e) {
    const box = document.createElement("div");
    box.innerHTML = `<p style="font-size:13.5px;line-height:1.75;color:var(--text-primary);margin:0 0 12px">${esc(e.message || e)}</p>
      <p style="font-size:12px;color:var(--text-secondary);margin:0">图迹坚持“绝不静默永久删除原图”：超长路径、超大文件、来源离线或回收站不可用时均直接拒绝删除，请改用系统资源管理器处理。</p>`;
    openModal({ title: "无法将文件移入回收站（已停止）", contentEl: box, wide: true, buttons: [{ label: "知道了", style: "primary" }] });
    return;
  }

  const wrap = document.createElement("div");
  wrap.innerHTML = `
    <div style="display:flex;gap:16px;align-items:center;margin-bottom:14px">
      <div style="width:108px;height:72px;flex-shrink:0;background:var(--bg-subtle);border-radius:8px;overflow:hidden;display:flex;align-items:center;justify-content:center">
        <img src="${esc(pf.thumb_url)}" alt="待删除缩略图" style="max-width:100%;max-height:100%;object-fit:contain">
      </div>
      <div style="min-width:0">
        <div style="font-weight:600;font-size:14px;word-break:break-all">${esc(pf.title)}</div>
        <div style="font-size:12px;color:var(--text-secondary);margin-top:4px">${pf.game_name ? esc(pf.game_name) + " · " : ""}${esc(pf.source_label)} · ${fmtBytes(pf.file_size)}</div>
      </div>
    </div>
    <div class="delete-safety-note">此操作会将这张<strong>磁盘原图</strong>移至 Windows 系统回收站（可在回收站中还原），并移出图库索引。<br>执行前会再次核对文件大小与修改时间快照并在删除后核验回收站条目；核验失败绝不报成功、绝不永久删除。</div>
    <div id="del-confirm-err" style="color:var(--danger);font-size:12.5px;margin-top:10px;line-height:1.6"></div>`;

  openModal({
    title: "确认将此截图移入系统回收站？",
    contentEl: wrap,
    wide: true,
    buttons: [
      { label: "取消" },
      {
        label: "确认移入回收站",
        style: "danger",
        id: "del-confirm-execute",
        closeOnClick: false,
        onClick: async (cardEl, h) => {
          const errBox = cardEl.querySelector("#del-confirm-err");
          errBox.textContent = "";
          try {
            const res = await api.confirmDelete(locId, pf.delete_token, true);
            h.close();
            vs.seq = vs.seq.filter((x) => x !== locId);
            vs.details.delete(locId);
            if (typeof vs.hooks.onItemDeleted === "function") vs.hooks.onItemDeleted(locId, res);
            if (vs.seq.length === 0) {
              closeViewer();
              showToast(res.message || "已移入系统回收站");
            } else {
              if (vs.idx >= vs.seq.length) vs.idx = vs.seq.length - 1;
              loadCurrent();
              showToast(res.message || "已移入系统回收站");
            }
          } catch (e) {
            errBox.textContent = (e.message || String(e)) + "（请关闭此窗口后重新点击删除以重新检查文件）";
            return false;
          }
        },
      },
    ],
  });
}

function onKeyDown(e) {
  if (!vs.open) return;
  // 模态确认/提示弹窗优先级更高，查看器让位所有快捷键
  if (document.querySelector("#modal-root .modal-backdrop")) return;
  if (isTypingTarget(e.target)) return;

  bumpActivity();
  const key = e.key;
  if ((e.ctrlKey || e.metaKey) && (key === "c" || key === "C")) {
    e.preventDefault();
    runSystemAction("copy-image");
    return;
  }
  if (key === "Escape") {
    e.preventDefault();
    e.stopPropagation();
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
    closeViewer();
    return;
  }
  if (key === "ArrowRight") { e.preventDefault(); navigate(1); return; }
  if (key === "ArrowLeft") { e.preventDefault(); navigate(-1); return; }
  if (key === " ") {
    e.preventDefault();
    navigate(e.shiftKey ? -1 : 1);
    return;
  }
  if (key === "f" || key === "F") { e.preventDefault(); toggleFullscreen(); return; }
  if (key === "i" || key === "I") { e.preventDefault(); setInspector(!vs.inspectorOpen); return; }
  if (key === "0") { e.preventDefault(); resetFit(); return; }
  if (key === "Delete") { e.preventDefault(); runDeleteFlow(); return; }
  if (key === "+" || key === "=") {
    e.preventDefault();
    const st = vs.root.querySelector("#viewer-stage").getBoundingClientRect();
    setScaleAtPoint(vs.scale * 1.25, st.left + st.width / 2, st.top + st.height / 2);
    return;
  }
  if (key === "-") {
    e.preventDefault();
    const st = vs.root.querySelector("#viewer-stage").getBoundingClientRect();
    setScaleAtPoint(vs.scale / 1.25, st.left + st.width / 2, st.top + st.height / 2);
  }
}

function onWheel(e) {
  e.preventDefault();
  bumpActivity();
  if (!vs.nw) return;
  const factor = Math.exp(-Math.max(-240, Math.min(240, e.deltaY)) * 0.0015);
  setScaleAtPoint(vs.scale * factor, e.clientX, e.clientY);
}

function bindStagePointer() {
  const stage = vs.root.querySelector("#viewer-stage");
  stage.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    if (e.target.closest("button")) return;
    vs.dragging = true;
    vs.moved = false;
    vs.dragStart = { x: e.clientX, y: e.clientY, tx: vs.tx, ty: vs.ty };
    stage.setPointerCapture(e.pointerId);
  });
  stage.addEventListener("pointermove", (e) => {
    bumpActivity();
    if (!vs.dragging || !vs.dragStart) return;
    const dx = e.clientX - vs.dragStart.x;
    const dy = e.clientY - vs.dragStart.y;
    if (Math.abs(dx) + Math.abs(dy) > 3) vs.moved = true;
    vs.mode = "custom";
    vs.tx = vs.dragStart.tx + dx;
    vs.ty = vs.dragStart.ty + dy;
    applyTransform();
  });
  const endDrag = () => { vs.dragging = false; vs.dragStart = null; };
  stage.addEventListener("pointerup", endDrag);
  stage.addEventListener("pointercancel", endDrag);
  stage.addEventListener("wheel", onWheel, { passive: false });
  stage.addEventListener("dblclick", (e) => {
    if (e.target.closest("button") || e.target.closest(".viewer-chrome")) return;
    e.preventDefault();
    bumpActivity();
    toggleFitOr100(e.clientX, e.clientY);
  });
}

export function openViewer({ items, index, withInspector = false, onLoadMore, onItemDeleted, onFavoriteToggled, onClosed, autohideSec = 3 }) {
  if (vs.open) closeViewer();
  const list = Array.isArray(items) ? items : [];
  if (!list.length) return;

  vs.autohideSec = Number.isFinite(Number(autohideSec)) ? Number(autohideSec) : 3;
  vs.hooks = { onLoadMore, onItemDeleted, onFavoriteToggled, onClosed };
  vs.seq = list.map((it) => (typeof it === "number" ? it : it.location_id));
  list.forEach((it) => {
    if (typeof it === "object" && it) vs.details.set(it.location_id, { ...it });
  });
  vs.idx = Math.max(0, Math.min(list.length - 1, index || 0));
  vs.inspectorOpen = false;
  vs.open = true;

  const root = document.createElement("div");
  root.id = "viewer-root";
  root.className = "viewer-root";
  root.setAttribute("role", "dialog");
  root.setAttribute("aria-modal", "true");
  root.setAttribute("aria-label", "沉浸式图片查看器");
  root.innerHTML = `
    <div class="viewer-stage checker-stage" id="viewer-stage">
      <div class="viewer-img-pan"><img id="viewer-main-img" alt="大图预览" draggable="false"></div>
      <div class="viewer-missing-box viewer-chrome" id="viewer-missing-box" style="display:none">
        <strong>原文件缺失、离线或无法解码</strong>
        <span>当前截图可能已被移动、删除或所在磁盘离线，你仍可继续浏览其它截图。</span>
        <div style="display:flex;gap:8px;margin-top:12px">
          <button class="btn btn-secondary btn-sm" id="viewer-retry-img" type="button">重试加载</button>
          <button class="btn btn-secondary btn-sm" id="viewer-rescan-btn" type="button">刷新来源索引</button>
        </div>
      </div>
    </div>
    <div class="viewer-topbar viewer-chrome" id="viewer-topbar">
      <div class="vt-left">
        <button class="v-btn" id="viewer-close-btn" type="button" title="关闭查看器（Esc）">✕</button>
        <span class="viewer-title-text" id="viewer-title">查看器</span>
      </div>
      <div class="vt-right">
        <button class="v-btn" id="viewer-fit-btn" type="button" title="适应窗口">适应</button>
        <button class="v-btn" id="viewer-100-btn" type="button" title="原始 100% 像素">100%</button>
        <button class="v-btn" id="viewer-zoom-out" type="button" title="缩小（-）">−</button>
        <span id="viewer-zoom-label" class="viewer-zoom-label">100%</span>
        <button class="v-btn" id="viewer-zoom-in" type="button" title="放大（+）">＋</button>
        <span class="vt-sep"></span>
        <button class="v-btn" id="viewer-fs-btn" type="button" title="切换全屏（F）">全屏</button>
        <button class="v-btn" id="viewer-info-btn" type="button" title="信息面板（I）">信息</button>
        <button class="v-btn" id="viewer-fav-btn" type="button" title="收藏 / 取消收藏">收藏</button>
        <button class="v-btn" id="viewer-reveal-btn" type="button" title="在资源管理器中显示该文件">定位</button>
        <button class="v-btn" id="viewer-open-btn" type="button" title="用默认看图程序打开">打开</button>
        <button class="v-btn" id="viewer-copy-img-btn" type="button" title="复制图片到剪贴板（可直接粘贴到微信等聊天框，快捷键 Ctrl+C）">复制图片</button>
        <button class="v-btn" id="viewer-copy-btn" type="button" title="复制原图文件路径">复制路径</button>
        <button class="v-btn danger" id="viewer-del-btn" type="button" title="确认后移入系统回收站">删除</button>
      </div>
    </div>
    <div class="viewer-bottom-pill viewer-chrome">
      <button class="v-btn" id="viewer-prev-btn" type="button" title="上一张（←）">← 上一张</button>
      <span id="viewer-pos-text" class="viewer-pos-text">1 / 1</span>
      <button class="v-btn" id="viewer-next-btn" type="button" title="下一张（→ / 空格）">下一张 →</button>
    </div>
    <aside class="viewer-inspector" id="viewer-inspector">
      <div class="insp-head">文件与来源信息</div>
      <div id="viewer-inspector-body"></div>
    </aside>`;
  document.body.appendChild(root);
  vs.root = root;

  root.querySelector("#viewer-close-btn").onclick = closeViewer;
  root.querySelector("#viewer-fit-btn").onclick = resetFit;
  root.querySelector("#viewer-100-btn").onclick = () => {
    const st = root.querySelector("#viewer-stage").getBoundingClientRect();
    setScaleAtPoint(1, st.left + st.width / 2, st.top + st.height / 2);
  };
  root.querySelector("#viewer-zoom-out").onclick = () => {
    const st = root.querySelector("#viewer-stage").getBoundingClientRect();
    setScaleAtPoint(vs.scale / 1.25, st.left + st.width / 2, st.top + st.height / 2);
  };
  root.querySelector("#viewer-zoom-in").onclick = () => {
    const st = root.querySelector("#viewer-stage").getBoundingClientRect();
    setScaleAtPoint(vs.scale * 1.25, st.left + st.width / 2, st.top + st.height / 2);
  };
  root.querySelector("#viewer-fs-btn").onclick = toggleFullscreen;
  root.querySelector("#viewer-info-btn").onclick = () => setInspector(!vs.inspectorOpen);
  root.querySelector("#viewer-fav-btn").onclick = async () => {
    const cur = currentLocId();
    const d = vs.details.get(cur) || {};
    const next = !(d.is_favorite ?? vs.isFav);
    try {
      await api.setFavorite(cur, next);
      if (d.location_id) d.is_favorite = next;
      vs.details.set(cur, d);
      vs.isFav = next;
      updateChromeTexts();
      if (vs.inspectorOpen && d.location_id) updateInspector(d);
      if (typeof vs.hooks.onFavoriteToggled === "function") vs.hooks.onFavoriteToggled(cur, next);
    } catch (e) {
      showToast("收藏操作失败：" + e.message);
    }
  };
  root.querySelector("#viewer-reveal-btn").onclick = () => runSystemAction("reveal");
  root.querySelector("#viewer-open-btn").onclick = () => runSystemAction("open");
  root.querySelector("#viewer-copy-img-btn").onclick = () => runSystemAction("copy-image");
  root.querySelector("#viewer-copy-btn").onclick = () => {
    const d = vs.details.get(currentLocId());
    if (d && d.abs_path) copyPathToClipboard(d.abs_path);
    else showToast("正在读取文件路径，请稍后再试");
  };
  root.querySelector("#viewer-del-btn").onclick = runDeleteFlow;
  root.querySelector("#viewer-prev-btn").onclick = () => navigate(-1);
  root.querySelector("#viewer-next-btn").onclick = () => navigate(1);
  root.querySelector("#viewer-retry-img").onclick = loadCurrent;
  root.querySelector("#viewer-rescan-btn").onclick = () => api.scanAll().then(() => showToast("已发起刷新索引")).catch((e) => showToast(e.message));

  const topbar = root.querySelector("#viewer-topbar");
  const pill = root.querySelector(".viewer-bottom-pill");
  for (const el of [topbar, pill]) {
    el.addEventListener("pointerenter", () => { vs.hoverChrome = true; bumpActivity(); });
    el.addEventListener("pointerleave", () => { vs.hoverChrome = false; bumpActivity(); });
    el.addEventListener("focusin", bumpActivity);
  }
  root.querySelector("#viewer-stage").addEventListener("pointermove", bumpActivity);

  document.addEventListener("keydown", onKeyDown, true);
  window.addEventListener("resize", onWindowResize);
  bindStagePointer();
  startAutoHide();

  if (withInspector) setInspector(true);
  loadCurrent();
}

function onWindowResize() {
  if (vs.open && vs.mode === "fit") resetFit();
}

export function closeViewer() {
  if (!vs.open) return;
  vs.open = false;
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  if (vs.hideTimer) { clearInterval(vs.hideTimer); vs.hideTimer = null; }
  document.removeEventListener("keydown", onKeyDown, true);
  window.removeEventListener("resize", onWindowResize);
  if (vs.root) {
    const img = vs.root.querySelector("#viewer-main-img");
    if (img) { img.onload = null; img.onerror = null; img.src = ""; }
    vs.root.remove();
  }
  const lastLoc = vs.lastAnchorLocId;
  const closeCb = vs.hooks.onClosed;
  vs.hooks = {};
  if (typeof closeCb === "function") closeCb(lastLoc);
}
