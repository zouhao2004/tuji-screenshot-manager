export class ApiError extends Error {
  constructor(code, message, status, retryable = false) {
    super(message);
    this.name = "ApiError";
    this.code = code;
    this.status = status;
    this.retryable = retryable;
  }
}

export async function request(path, { method = "GET", body, timeoutMs = 8000, signal } = {}) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(new DOMException("timeout", "TimeoutError")), timeoutMs);
  const onOuterAbort = () => ctrl.abort();
  if (signal) {
    if (signal.aborted) ctrl.abort();
    else signal.addEventListener("abort", onOuterAbort, { once: true });
  }
  const opts = {
    method,
    credentials: "same-origin",
    headers: body !== undefined ? { "Content-Type": "application/json" } : {},
    signal: ctrl.signal,
  };
  if (body !== undefined) opts.body = JSON.stringify(body);

  let res;
  try {
    res = await fetch(path, opts);
  } catch (err) {
    if (signal && signal.aborted) {
      throw new DOMException("aborted", "AbortError");
    }
    const isTimeout = err && err.name === "TimeoutError";
    const msg = isTimeout ? "请求超时，本地服务未及时响应" : "无法连接本地后端服务";
    throw new ApiError(isTimeout ? "TIMEOUT" : "NETWORK_ERROR", msg, 0, true);
  } finally {
    clearTimeout(timer);
    if (signal) signal.removeEventListener("abort", onOuterAbort);
  }

  let payload = null;
  try {
    payload = await res.json();
  } catch (_) {
    throw new ApiError("BAD_RESPONSE", `服务返回了无法解析的响应（HTTP ${res.status}）`, res.status, true);
  }
  if (!res.ok || !payload || payload.ok !== true) {
    const err = (payload && payload.error) || {};
    throw new ApiError(err.code || "HTTP_" + res.status, err.message || `请求失败（HTTP ${res.status}）`, res.status, Boolean(err.retryable));
  }
  return payload.data;
}

export const api = {
  bootstrap: () => request("/api/bootstrap"),
  health: () => request("/api/health"),
  settings: () => request("/api/settings"),
  patchSettings: (patch) => request("/api/settings", { method: "PATCH", body: patch }),
  resetSettings: () => request("/api/settings/reset", { method: "POST" }),
  storage: () => request("/api/storage"),
  clearCache: () => request("/api/cache/clear", { method: "POST" }),

  sources: () => request("/api/sources"),
  addSource: (payload) => request("/api/sources", { method: "POST", body: payload }),
  patchSource: (id, patch) => request(`/api/sources/${id}`, { method: "PATCH", body: patch }),
  deleteSource: (id) => request(`/api/sources/${id}`, { method: "DELETE" }),
  scanAll: () => request("/api/scan", { method: "POST", body: {} }),
  scanSource: (id) => request(`/api/sources/${id}/scan`, { method: "POST", body: {} }),
  chooseFolder: () => request("/api/sources/choose-directory", { method: "POST", timeoutMs: 190000 }),

  images: (params, signal) => request("/api/images?" + new URLSearchParams(params), { signal }),
  setFavorite: (locId, isFav) => request(`/api/images/${locId}/favorite`, { method: "POST", body: { is_favorite: isFav } }),
  fetchImageDetail: (locId) => request(`/api/images/${locId}/detail`),
  systemAction: (kind, locId) => request(`/api/actions/${kind}`, { method: "POST", body: { location_id: locId }, timeoutMs: 15000 }),
  preflightDelete: (locId) => request(`/api/images/${locId}/delete/preflight`, { method: "POST", body: {}, timeoutMs: 25000 }),
  confirmDelete: (locId, token, confirmed) => request(`/api/images/${locId}/delete/confirm`, { method: "POST", body: { delete_token: token, confirmed }, timeoutMs: 25000 }),
  activeTasks: () => request("/api/tasks/active"),
  taskDetail: (tid) => request(`/api/tasks/${encodeURIComponent(tid)}`),
  cancelTask: (tid) => request(`/api/tasks/${encodeURIComponent(tid)}/cancel`, { method: "POST", body: {} }),
  issues: () => request("/api/issues"),

  games: () => request("/api/games"),
  patchGame: (id, body) => request(`/api/games/${id}`, { method: "PATCH", body }),
  discoverSources: () => request("/api/sources/discover", { method: "POST", body: {} }),
  setSourceBinding: (id, body) => request(`/api/sources/${id}/binding`, { method: "POST", body }),

  startDedupScan: () => request("/api/dedup/scan", { method: "POST", body: {}, timeoutMs: 15000 }),
  dedupReport: () => request("/api/dedup/report", { timeoutMs: 15000 }),
  dedupPreflight: (selections) => request("/api/dedup/preflight", { method: "POST", body: { selections }, timeoutMs: 90000 }),
  dedupConfirm: (items) => request("/api/dedup/confirm", { method: "POST", body: { items, confirmed: true }, timeoutMs: 240000 }),
  maintenanceStats: () => request("/api/maintenance/stats", { timeoutMs: 30000 }),
  maintenanceMissing: () => request("/api/maintenance/missing", { timeoutMs: 30000 }),
  relinkPreview: (locationId) => request("/api/maintenance/relink/preview", { method: "POST", body: { location_id: locationId }, timeoutMs: 60000 }),
  relinkConfirm: (locationId, candidateToken) => request("/api/maintenance/relink/confirm", { method: "POST", body: { location_id: locationId, candidate_token: candidateToken }, timeoutMs: 30000 }),

  rebuildThumbs: () => request("/api/cache/rebuild-thumbs", { method: "POST", body: {}, timeoutMs: 15000 }),
  backups: () => request("/api/backups", { timeoutMs: 15000 }),
  createBackup: () => request("/api/backups/create", { method: "POST", body: {}, timeoutMs: 90000 }),
  exportMetadata: () => request("/api/backups/export-metadata", { method: "POST", body: {}, timeoutMs: 60000 }),
  revealBackupArtifact: (name, category) => request("/api/backups/reveal", { method: "POST", body: { name, category }, timeoutMs: 15000 }),
  previewRestore: (name) => request("/api/backups/preview-restore", { method: "POST", body: { name }, timeoutMs: 30000 }),
  restoreBackup: (name) => request("/api/backups/restore", { method: "POST", body: { name, confirmed: true }, timeoutMs: 120000 }),
  aboutInfo: () => request("/api/about", { timeoutMs: 15000 }),
  diagnostics: () => request("/api/diagnostics", { timeoutMs: 15000 }),
  exportDiagnostics: () => request("/api/diagnostics/export", { method: "POST", body: {}, timeoutMs: 15000 }),
};
