"""P10 完全重复整理、空间分析、失效位置与预览重关联（DEC-034 / DEC-035）。

边界：
- 感知相似候选检测暂缓不做；不做移动/重命名原图；不做永久删除。
- 批量移入回收站仅限重复对比页获批场景（单批最多 100 张），逐项复用 TrashService 安全守卫，
  强制每组保留项在磁盘存在且内容一致，逐项报告成功/失败，绝不部分失败后回退永久删除。
- 重关联只在已授权来源根内查找候选并更新索引路径，保留原 image_id / 收藏 / 元数据。
"""

import hashlib
import os
import secrets
import threading
import time
from typing import Any

from .config import AppPaths
from .db import Database
from .errors import AppError, NotFoundError, ValidationError
from .imaging import ImageRejectError, ThumbManager, inspect_image
from .sources import WalkStats, is_within, iter_source_images, norm_abs, real_path, scan_walk_roots_for_source
from .tasks import TaskRegistry
from .trash_guard import TrashService, get_location_context

CHUNK_BYTES = 256 * 1024
MAX_BATCH_DELETE = 100
RELINK_MAX_SCAN_FILES = 30000
RELINK_MAX_CANDIDATES = 60
RELINK_TOKEN_TTL = 180
DEDUP_TASK_KIND = "dedup"


def _sha256_file(abs_path: str, is_cancelled: Any = None) -> str | None:
    h = hashlib.sha256()
    with open(abs_path, "rb") as f:
        while True:
            if is_cancelled is not None and is_cancelled():
                return None
            chunk = f.read(CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _byte_identical(path_a: str, path_b: str) -> bool:
    try:
        if os.path.getsize(path_a) != os.path.getsize(path_b):
            return False
        with open(path_a, "rb") as fa, open(path_b, "rb") as fb:
            while True:
                ba = fa.read(CHUNK_BYTES)
                bb = fb.read(CHUNK_BYTES)
                if ba != bb:
                    return False
                if not ba:
                    return True
    except OSError:
        return False


def _phys_key(st: os.stat_result) -> tuple[int, int]:
    return (int(st.st_dev), int(st.st_ino))


class DedupService:
    def __init__(
        self,
        db: Database,
        thumbs: ThumbManager,
        trash: TrashService,
        tasks: TaskRegistry,
        logger: Any,
        paths: AppPaths,
    ) -> None:
        self.db = db
        self.thumbs = thumbs
        self.trash = trash
        self.tasks = tasks
        self.logger = logger
        self.paths = paths
        self._lock = threading.Lock()
        self._worker: threading.Thread | None = None
        self._active_task_id: str | None = None
        self._stop_event = threading.Event()
        self._last_report: dict[str, Any] | None = None
        self._relink_tokens: dict[str, dict[str, Any]] = {}

    # ---------------- 生命周期 ----------------

    def stop(self) -> None:
        self._stop_event.set()
        w = self._worker
        if w is not None and w.is_alive() and w is not threading.current_thread():
            w.join(timeout=5.0)

    def _is_cancelled(self, task_id: str) -> bool:
        if self._stop_event.is_set():
            return True
        try:
            return self.tasks.should_cancel(task_id)
        except NotFoundError:
            return True

    # ---------------- 完全重复检测（只读扫描） ----------------

    def start_scan(self) -> dict[str, Any]:
        with self._lock:
            if self._worker is not None and self._worker.is_alive() and self._active_task_id:
                return {"task_id": self._active_task_id, "already_running": True}
            tid = self.tasks.create(DEDUP_TASK_KIND, total_hint=None)
            self._active_task_id = tid
            self._worker = threading.Thread(
                target=self._run_scan, args=(tid,), name="tuji-dedup", daemon=True
            )
            self._worker.start()
            return {"task_id": tid, "already_running": False}

    def is_scanning(self) -> bool:
        with self._lock:
            return bool(self._worker is not None and self._worker.is_alive())

    def _load_online_candidates(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT fl.id AS location_id, fl.image_id, fl.source_id, fl.abs_path, "
                    "s.label AS source_label, s.kind AS source_kind, "
                    "im.width, im.height, im.sort_time "
                    "FROM file_location fl JOIN source s ON s.id=fl.source_id "
                    "JOIN image im ON im.id=fl.image_id "
                    "WHERE im.status='active' AND fl.online=1 AND s.status='ok' AND s.enabled=1 "
                    "ORDER BY fl.id"
                ).fetchall()
            ]
        items: list[dict[str, Any]] = []
        for r in rows:
            p = str(r["abs_path"])
            try:
                st = os.stat(p)
            except OSError:
                # 磁盘暂时读不到的位置跳过本次检测（离线/缺失状态由 missing 接口单独报告）
                continue
            items.append(
                {
                    "location_id": int(r["location_id"]),
                    "image_id": int(r["image_id"]),
                    "source_id": int(r["source_id"]),
                    "source_label": str(r["source_label"]),
                    "source_kind": str(r["source_kind"]),
                    "abs_path": p,
                    "title": os.path.basename(p),
                    "size": int(st.st_size),
                    "mtime_ns": int(st.st_mtime_ns),
                    "width": int(r["width"]),
                    "height": int(r["height"]),
                    "sort_time": int(r["sort_time"]),
                    "phys_key": _phys_key(st),
                    "nlink": int(st.st_nlink),
                    "thumb_url": f"/img/{int(r['location_id'])}/thumb?size=256",
                }
            )
        return items

    def _run_scan(self, task_id: str) -> None:
        t0 = time.perf_counter()
        self.tasks.mark_running(task_id)
        try:
            items = self._load_online_candidates()
            logical_total = sum(int(it["size"]) for it in items)
            unique_phys: dict[tuple[int, int], int] = {}
            for it in items:
                unique_phys.setdefault(it["phys_key"], int(it["size"]))
            physical_total = sum(unique_phys.values())

            by_size: dict[int, list[dict[str, Any]]] = {}
            for it in items:
                if it["size"] > 0:
                    by_size.setdefault(int(it["size"]), []).append(it)
            size_buckets = {k: v for k, v in by_size.items() if len(v) >= 2}
            size_candidates = [it for b in size_buckets.values() for it in b]
            self.tasks.report(task_id, 0, len(size_candidates), "大小预筛完成，正在计算 SHA-256 指纹…")
            self.tasks.update_counters(task_id, hashed=0, cache_hits=0, size_candidates=len(size_candidates))

            with self.db.connect() as conn:
                hash_cache: dict[int, tuple[str, int, int]] = {
                    int(r["location_id"]): (str(r["sha256"]), int(r["file_size"]), int(r["mtime_ns"]))
                    for r in conn.execute(
                        "SELECT location_id, sha256, file_size, mtime_ns FROM location_hash"
                    ).fetchall()
                }

            pending_writes: list[tuple[int, str, int, int, int]] = []

            def flush_writes() -> None:
                if not pending_writes:
                    return
                batch = list(pending_writes)
                pending_writes.clear()
                with self.db.connect() as conn:
                    conn.executemany(
                        "INSERT INTO location_hash(location_id, sha256, file_size, mtime_ns, updated_at) "
                        "VALUES(?,?,?,?,?) ON CONFLICT(location_id) DO UPDATE SET "
                        "sha256=excluded.sha256, file_size=excluded.file_size, "
                        "mtime_ns=excluded.mtime_ns, updated_at=excluded.updated_at",
                        batch,
                    )

            is_cancelled = lambda: self._is_cancelled(task_id)  # noqa: E731
            hashed_files = 0
            cache_hits = 0
            processed = 0
            cancelled = False
            hashed_items: list[dict[str, Any]] = []

            for it in size_candidates:
                if is_cancelled():
                    cancelled = True
                    break
                lid: int = int(it["location_id"])
                size = int(it["size"])
                mtime_ns = int(it["mtime_ns"])
                cached = hash_cache.get(lid)
                sha: str | None = None
                if cached and cached[1] == size and cached[2] == mtime_ns:
                    sha = cached[0]
                    cache_hits += 1
                else:
                    sha = _sha256_file(it["abs_path"], is_cancelled)
                    if sha is None:
                        cancelled = True
                        break
                    try:
                        st_after = os.stat(it["abs_path"])
                    except OSError:
                        processed += 1
                        continue
                    if int(st_after.st_size) != size or int(st_after.st_mtime_ns) != mtime_ns:
                        # 计算过程中文件被外部改动：本轮不计入分组，避免索引/字节快照错位
                        processed += 1
                        continue
                    pending_writes.append((lid, sha, size, mtime_ns, int(time.time())))
                    hashed_files += 1
                    hash_cache[lid] = (sha, size, mtime_ns)
                    if len(pending_writes) >= 16:
                        flush_writes()
                it["sha256"] = sha
                hashed_items.append(it)
                processed += 1
                if processed % 4 == 0 or processed == len(size_candidates):
                    self.tasks.update_counters(task_id, hashed=hashed_files, cache_hits=cache_hits)
                    self.tasks.report(
                        task_id,
                        processed,
                        len(size_candidates),
                        f"正在计算内容指纹（{processed}/{len(size_candidates)}）…",
                    )

            if cancelled:
                flush_writes()
                self.tasks.finish(
                    task_id, "cancelled", "重复检测已取消；已算好的哈希缓存已保留供下次加速，未改动任何原图"
                )
                return

            flush_writes()

            # 按 (size, sha256) 分组后做逐字节核对，防止哈希碰撞或伪造缓存误判
            by_sha: dict[tuple[int, str], list[dict[str, Any]]] = {}
            for it in hashed_items:
                by_sha.setdefault((it["size"], it["sha256"]), []).append(it)

            groups: list[dict[str, Any]] = []
            alias_groups: list[dict[str, Any]] = []
            for (size, sha), bucket in sorted(
                by_sha.items(), key=lambda kv: (-len(kv[1]) * kv[0][0], -kv[0][0])
            ):
                if len(bucket) < 2:
                    continue
                # 逐字节等价类划分
                byte_clusters: list[list[dict[str, Any]]] = []
                for cand in bucket:
                    placed = False
                    for bc in byte_clusters:
                        if _byte_identical(bc[0]["abs_path"], cand["abs_path"]):
                            bc.append(cand)
                            placed = True
                            break
                    if not placed:
                        byte_clusters.append([cand])

                for bi, members in enumerate(byte_clusters):
                    if len(members) < 2:
                        continue
                    groups_key = f"{sha}" if len(byte_clusters) == 1 else f"{sha}:{bi}"
                    g_entry = self._build_group(groups_key, size, sha, members)
                    if g_entry["cluster_count"] >= 2:
                        groups.append(g_entry)
                    else:
                        alias_groups.append(g_entry)

            groups.sort(key=lambda g: (-g["est_reclaimable_bytes"], -g["file_size"]))
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            total_est_reclaim = sum(g["est_reclaimable_bytes"] for g in groups)
            report = {
                "generated_at": time.time(),
                "elapsed_ms": elapsed_ms,
                "cancelled": False,
                "online_location_count": len(items),
                "online_physical_count": len(unique_phys),
                "logical_total_bytes": logical_total,
                "physical_total_bytes": physical_total,
                "size_candidate_files": len(size_candidates),
                "hashed_files": hashed_files,
                "hash_cache_hits": cache_hits,
                "group_count": len(groups),
                "duplicate_member_count": sum(len(g["members"]) for g in groups),
                "est_reclaimable_bytes": total_est_reclaim,
                "alias_group_count": len(alias_groups),
                "groups": groups,
                "alias_groups": alias_groups,
            }
            with self._lock:
                self._last_report = report
            self.tasks.update_counters(
                task_id, hashed=hashed_files, cache_hits=cache_hits, groups=len(groups)
            )
            self.tasks.finish(
                task_id,
                "done",
                f"检测完成：发现 {len(groups)} 组完全重复（估算可释放 {round(total_est_reclaim / 1048576, 2)} MB）",
            )
        except Exception as e:
            self.logger.exception("重复检测任务异常：%s", type(e).__name__)
            self.tasks.finish(task_id, "failed", f"重复检测未完成：{type(e).__name__}（未改动任何原图）")

    @staticmethod
    def _member_out(m: dict[str, Any], cluster_idx: int, cluster_size: int) -> dict[str, Any]:
        return {
            "location_id": m["location_id"],
            "image_id": m["image_id"],
            "title": m["title"],
            "abs_path": m["abs_path"],
            "file_size": m["size"],
            "mtime_ns": m["mtime_ns"],
            "width": m["width"],
            "height": m["height"],
            "sort_time": m["sort_time"],
            "source_id": m["source_id"],
            "source_label": m["source_label"],
            "source_kind": m["source_kind"],
            "thumb_url": m["thumb_url"],
            "nlink": m["nlink"],
            "cluster_index": cluster_idx,
            "cluster_member_count": cluster_size,
            "clean_independent": m["nlink"] == 1 and cluster_size == 1,
            "suggested_keep": False,
        }

    def _build_group(
        self, group_key: str, size: int, sha: str, members: list[dict[str, Any]]
    ) -> dict[str, Any]:
        phys_clusters: dict[tuple[int, int], list[dict[str, Any]]] = {}
        for m in members:
            phys_clusters.setdefault(m["phys_key"], []).append(m)
        sorted_clusters = sorted(
            phys_clusters.values(),
            key=lambda cm: min((m["mtime_ns"] for m in cm), default=0),
        )
        out_members: list[dict[str, Any]] = []
        for ci, cm in enumerate(sorted_clusters):
            cm_sorted = sorted(cm, key=lambda m: (len(m["abs_path"]), m["mtime_ns"], m["location_id"]))
            for m in cm_sorted:
                out_members.append(self._member_out(m, ci, len(cm)))
        # 默认建议保留第一物理副本中的首选路径（原始 mtime 最早的一组）
        first_phys_ids = {m["location_id"] for m in sorted_clusters[0]} if sorted_clusters else set()
        keep_candidates = [m for m in out_members if m["location_id"] in first_phys_ids]
        keep_id = keep_candidates[0]["location_id"] if keep_candidates else None
        for m in out_members:
            m["suggested_keep"] = m["location_id"] == keep_id

        image_ids = {m["image_id"] for m in members}
        cluster_count = len(sorted_clusters)
        est_reclaim = (cluster_count - 1) * size if cluster_count >= 2 else 0
        note_parts = []
        if cluster_count < 2:
            note_parts.append(
                "同一物理文件的多个路径/硬链接别名：删除其中一路径不会释放物理磁盘空间，不列入清理收益"
            )
        if len(image_ids) < len(members):
            note_parts.append("部分位置指向同一图迹 image_id（重复索引位置），索引合并与磁盘文件请区分看待")
        if cluster_count >= 2 and any(not m["clean_independent"] for m in out_members):
            note_parts.append(
                "含硬链接或同一物理文件多路径别名成员：删除单一别名不释放空间，仅对无其它链接的独立副本默认开放勾选"
            )

        return {
            "group_key": group_key,
            "sha256": sha,
            "file_size": size,
            "member_count": len(out_members),
            "cluster_count": cluster_count,
            "logical_bytes": len(out_members) * size,
            "physical_bytes": cluster_count * size,
            "est_reclaimable_bytes": est_reclaim,
            "suggested_keep_location_id": keep_id,
            "has_duplicate_index": len(image_ids) < len(members),
            "note": "；".join(note_parts),
            "members": out_members,
        }

    def get_report(self) -> dict[str, Any]:
        with self._lock:
            rep = self._last_report
        if rep is None:
            return {
                "has_result": False,
                "is_scanning": self.is_scanning(),
                "groups": [],
                "alias_groups": [],
                "stale_location_ids": [],
                "stale_group_keys": [],
            }
        out: dict[str, Any] = {k: v for k, v in rep.items() if k not in ("groups", "alias_groups")}
        stale_locs: set[int] = set()
        stale_groups: list[str] = []
        out_groups = []
        for g in rep["groups"]:
            g_copy = {k: v for k, v in g.items() if k != "members"}
            members = [dict(m) for m in g["members"]]
            is_stale = False
            for m in members:
                try:
                    st = os.stat(m["abs_path"])
                    if int(st.st_size) != m["file_size"] or int(st.st_mtime_ns) != m["mtime_ns"]:
                        is_stale = True
                except OSError:
                    is_stale = True
                if is_stale:
                    stale_locs.add(m["location_id"])
            if is_stale:
                stale_groups.append(g["group_key"])
            g_copy["stale"] = is_stale
            g_copy["members"] = members
            out_groups.append(g_copy)

        out_alias = []
        for g in rep["alias_groups"]:
            gc = {k: v for k, v in g.items() if k != "members"}
            gc["members"] = [dict(m) for m in g["members"]]
            out_alias.append(gc)

        out.update(
            {
                "has_result": True,
                "is_scanning": self.is_scanning(),
                "stale_location_ids": sorted(stale_locs),
                "stale_group_keys": stale_groups,
                "groups": out_groups,
                "alias_groups": out_alias,
            }
        )
        return out

    # ---------------- 空间统计 ----------------

    def space_stats(self, storage_extra: dict[str, Any]) -> dict[str, Any]:
        with self.db.connect() as conn:
            sources = [
                dict(r)
                for r in conn.execute(
                    "SELECT s.id AS source_id, s.label, s.kind, s.status, "
                    "COUNT(fl.id) AS file_count, COALESCE(SUM(fl.file_size),0) AS bytes "
                    "FROM source s LEFT JOIN file_location fl ON fl.source_id=s.id AND fl.online=1 "
                    "GROUP BY s.id ORDER BY bytes DESC"
                ).fetchall()
            ]
            games = [
                dict(r)
                for r in conn.execute(
                    "SELECT im.game_id, "
                    "COALESCE(g.custom_alias, g.resolved_name, CASE WHEN g.appid IS NOT NULL THEN '未知游戏 (' || g.appid || ')' ELSE 'Snipaste / 未归属游戏' END) AS game_name, "
                    "COUNT(fl.id) AS file_count, COALESCE(SUM(fl.file_size),0) AS bytes "
                    "FROM file_location fl JOIN image im ON im.id=fl.image_id "
                    "LEFT JOIN game g ON g.id=im.game_id WHERE fl.online=1 AND im.status='active' "
                    "GROUP BY im.game_id ORDER BY bytes DESC LIMIT 30"
                ).fetchall()
            ]
            formats = [
                dict(r)
                for r in conn.execute(
                    "SELECT COALESCE(NULLIF(UPPER(im.format), ''), 'UNKNOWN') AS format, "
                    "COUNT(fl.id) AS file_count, COALESCE(SUM(fl.file_size),0) AS bytes "
                    "FROM file_location fl JOIN image im ON im.id=fl.image_id "
                    "WHERE fl.online=1 AND im.status='active' GROUP BY UPPER(im.format) ORDER BY bytes DESC"
                ).fetchall()
            ]
            largest = [
                dict(r)
                for r in conn.execute(
                    "SELECT fl.id AS location_id, fl.file_size, fl.abs_path, fl.mtime_ns, "
                    "im.width, im.height, im.sort_time, s.label AS source_label "
                    "FROM file_location fl JOIN image im ON im.id=fl.image_id "
                    "JOIN source s ON s.id=fl.source_id "
                    "WHERE fl.online=1 AND im.status='active' ORDER BY fl.file_size DESC LIMIT 20"
                ).fetchall()
            ]
            tot = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(fl.file_size),0) AS b "
                "FROM file_location fl JOIN image im ON im.id=fl.image_id "
                "WHERE fl.online=1 AND im.status='active'"
            ).fetchone()
            loc_paths = [
                str(r["abs_path"])
                for r in conn.execute(
                    "SELECT fl.abs_path FROM file_location fl JOIN image im ON im.id=fl.image_id "
                    "WHERE fl.online=1 AND im.status='active' LIMIT 100000"
                ).fetchall()
            ]

        unique_phys: dict[tuple[int, int], int] = {}
        for p in loc_paths:
            try:
                st = os.stat(p)
            except OSError:
                continue
            k = _phys_key(st)
            unique_phys.setdefault(k, int(st.st_size))

        db_main = self.db.path.stat().st_size if self.db.path.exists() else 0
        wal_path = self.db.path.with_name(self.db.path.name + "-wal")
        db_wal = wal_path.stat().st_size if wal_path.exists() else 0

        for item in largest:
            item["title"] = os.path.basename(str(item["abs_path"]))
            item["thumb_url"] = f"/img/{item['location_id']}/thumb?size=256"

        return {
            "logical_total_bytes": int(tot["b"] or 0),
            "logical_location_count": int(tot["n"] or 0),
            "physical_total_bytes": sum(unique_phys.values()),
            "physical_file_count": len(unique_phys),
            "sources": sources,
            "games": games,
            "formats": formats,
            "largest_files": largest,
            "cache_bytes": int(storage_extra.get("cache_bytes") or 0),
            "cache_limit_mb": int(storage_extra.get("cache_limit_mb") or 0),
            "db_file_bytes": db_main + db_wal,
            "db_main_file_bytes": db_main,
            "db_wal_bytes": db_wal,
            "disk_free_bytes": int(storage_extra.get("disk_free_bytes") or 0),
        }

    # ---------------- 失效位置（离线来源 vs 文件缺失） ----------------

    def get_missing(self) -> dict[str, Any]:
        with self.db.connect() as conn:
            srcs = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, kind, label, root_path, status, last_error, enabled FROM source ORDER BY id"
                ).fetchall()
            ]
            loc_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT fl.id AS location_id, fl.image_id, fl.source_id, fl.abs_path, "
                    "fl.file_size, fl.mtime_ns, fl.online, im.width, im.height, im.sort_time, "
                    "s.label AS source_label FROM file_location fl "
                    "JOIN image im ON im.id=fl.image_id JOIN source s ON s.id=fl.source_id "
                    "WHERE im.status='active' ORDER BY im.sort_time DESC, fl.id DESC"
                ).fetchall()
            ]

        by_src: dict[int, dict[str, int]] = {}
        for lr in loc_rows:
            sid = int(lr["source_id"])
            st = by_src.setdefault(sid, {"total": 0, "online": 0})
            st["total"] += 1
            if int(lr["online"]) == 1:
                st["online"] += 1

        offline_srcs: list[dict[str, Any]] = []
        online_src_ids: set[int] = set()
        for s in srcs:
            root_ok = os.path.isdir(str(s["root_path"]))
            is_off = str(s["status"]) != "ok" or not root_ok
            sid = int(s["id"])
            st = by_src.get(sid, {"total": 0, "online": 0})
            if is_off:
                offline_srcs.append(
                    {
                        "source_id": sid,
                        "label": s["label"],
                        "kind": s["kind"],
                        "root_path": s["root_path"],
                        "status": s["status"],
                        "total_locations": st["total"],
                        "online_locations": st["online"],
                        "last_error": s["last_error"],
                    }
                )
            else:
                online_src_ids.add(sid)

        missing_all: list[dict[str, Any]] = []
        for lr in loc_rows:
            if int(lr["source_id"]) not in online_src_ids:
                continue
            p = str(lr["abs_path"])
            disk_missing = not os.path.isfile(p)
            db_offline = int(lr["online"]) != 1
            if disk_missing or db_offline:
                missing_all.append(
                    {
                        "location_id": int(lr["location_id"]),
                        "image_id": int(lr["image_id"]),
                        "title": os.path.basename(p),
                        "abs_path": p,
                        "file_size": int(lr["file_size"]),
                        "mtime_ns": int(lr["mtime_ns"]),
                        "width": int(lr["width"]),
                        "height": int(lr["height"]),
                        "sort_time": int(lr["sort_time"]),
                        "source_id": int(lr["source_id"]),
                        "source_label": str(lr["source_label"]),
                        "db_online": int(lr["online"]),
                        "reason": "来源目录在线，但磁盘原路径找不到该文件（可能被外部移动/改名/删除）"
                        if disk_missing
                        else "数据库中标记为离线位置（磁盘当前可找到文件时可重新扫描恢复）",
                    }
                )
        return {
            "offline_sources": offline_srcs,
            "offline_source_count": len(offline_srcs),
            "missing_locations": missing_all[:300],
            "missing_total_count": len(missing_all),
            "returned_missing_count": min(300, len(missing_all)),
        }

    # ---------------- 预览重关联（只更新索引路径，不动原图） ----------------

    def preview_relink(self, location_id: int) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT fl.id, fl.abs_path, fl.file_size, fl.image_id, "
                "im.width, im.height, s.label AS source_label, s.root_path, s.kind, "
                "s.detected_layout, s.status AS source_status "
                "FROM file_location fl JOIN image im ON im.id=fl.image_id "
                "JOIN source s ON s.id=fl.source_id WHERE fl.id=?",
                (int(location_id),),
            ).fetchone()
            hash_row = conn.execute(
                "SELECT sha256 FROM location_hash WHERE location_id=?", (int(location_id),)
            ).fetchone()

        if row is None:
            raise NotFoundError("该文件位置记录不存在")
        root_real = real_path(str(row["root_path"]))
        if not os.path.isdir(root_real):
            raise AppError(
                "SOURCE_OFFLINE", "来源根目录当前离线或不可访问，无法在其中查找关联候选", status=503
            )

        old_abs = str(row["abs_path"])
        if os.path.isfile(old_abs):
            return {
                "can_relink": False,
                "location_id": int(location_id),
                "old_path": old_abs,
                "reason": "原路径上的文件当前已存在：请直接使用「重新扫描来源」恢复在线状态，无需重新关联。",
                "candidates": [],
            }

        expected_sha = str(hash_row["sha256"]) if hash_row and hash_row["sha256"] else None
        old_name = os.path.normcase(os.path.basename(old_abs))
        old_size = int(row["file_size"])

        now = time.time()
        with self._lock:
            self._relink_tokens = {
                t: v for t, v in self._relink_tokens.items() if float(v["expires_at"]) > now
            }

        src_info = {"kind": row["kind"], "detected_layout": row["detected_layout"]}
        walk_roots = scan_walk_roots_for_source(src_info, root_real)
        scanned_files = 0
        walk_truncated = False
        size_hits: list[tuple[str, os.stat_result]] = []
        wstats = WalkStats()
        for wr in walk_roots:
            if walk_truncated:
                break
            for p, st in iter_source_images(wr, wstats):
                scanned_files += 1
                if int(st.st_size) == old_size:
                    try:
                        real_st = os.stat(
                            p
                        )  # DirEntry.stat 在 Windows 上 st_ino 恒为 0，须用 os.stat 取真实文件索引
                    except OSError:
                        continue
                    size_hits.append((os.path.normpath(p), real_st))
                if scanned_files >= RELINK_MAX_SCAN_FILES:
                    walk_truncated = True
                    break

        size_hits.sort(
            key=lambda ps: (
                0 if os.path.normcase(os.path.basename(ps[0])) == old_name else 1,
                len(ps[0]),
            )
        )

        # 按物理文件（st_dev, st_ino）合并同一份文件的多个路径别名候选，优先展示无冲突路径
        phys_groups: dict[tuple[int, int], list[tuple[str, os.stat_result]]] = {}
        phys_order: list[tuple[int, int]] = []
        for p, st in size_hits:
            k = _phys_key(st)
            if k not in phys_groups:
                phys_groups[k] = []
                phys_order.append(k)
            phys_groups[k].append((p, st))

        with self.db.connect() as conn:
            existing_paths = {
                str(r["abs_path"]): int(r["id"])
                for r in conn.execute("SELECT id, abs_path FROM file_location").fetchall()
            }

        candidates: list[dict[str, Any]] = []
        for k in phys_order:
            if len(candidates) >= RELINK_MAX_CANDIDATES:
                break
            group_paths = phys_groups[k]
            valid_paths = [
                (p, st)
                for p, st in group_paths
                if os.path.normcase(os.path.normpath(p)) != os.path.normcase(os.path.normpath(old_abs))
            ]
            if not valid_paths:
                continue
            hash_src_path = valid_paths[0][0]
            try:
                cand_sha = _sha256_file(hash_src_path)
            except OSError:
                continue
            if cand_sha is None:
                continue
            basis = ""
            confidence = ""
            cand_pool = valid_paths
            if expected_sha:
                if cand_sha != expected_sha:
                    continue
                basis = "sha256"
                confidence = "exact"
            else:
                # 无缓存哈希时按“大小 + 分辨率”筛选（同名候选优先），由用户对照缩略图人工确认
                dim_ok: list[tuple[str, os.stat_result]] = []
                for vp, vst in valid_paths:
                    try:
                        meta = inspect_image(vp)
                    except ImageRejectError:
                        continue
                    if int(meta.width) == int(row["width"]) and int(meta.height) == int(row["height"]):
                        dim_ok.append((vp, vst))
                if not dim_ok:
                    continue
                cand_pool = dim_ok
                has_same_name = any(os.path.normcase(os.path.basename(p)) == old_name for p, _ in dim_ok)
                basis = "name+size+dims" if has_same_name else "size+dims"
                confidence = "heuristic"

            # 在同一份物理文件中优先挑选无索引冲突、同名且路径较短者展示
            ranked = sorted(
                cand_pool,
                key=lambda ps: (
                    1
                    if (existing_paths.get(ps[0]) is not None and existing_paths[ps[0]] != int(location_id))
                    else 0,
                    len(ps[0]),
                ),
            )
            best_p, best_st = ranked[0]
            ex_for_best = existing_paths.get(best_p)
            this_conflict = ex_for_best is not None and ex_for_best != int(location_id)
            token = secrets.token_urlsafe(24)
            expires_at = now + RELINK_TOKEN_TTL
            entry = {
                "location_id": int(location_id),
                "abs_path": norm_abs(best_p),
                "file_size": int(best_st.st_size),
                "mtime_ns": int(best_st.st_mtime_ns),
                "sha256": cand_sha,
                "match_basis": basis,
                "expires_at": expires_at,
            }
            with self._lock:
                self._relink_tokens[token] = entry
            candidates.append(
                {
                    "candidate_token": token,
                    "abs_path": norm_abs(best_p),
                    "file_size": int(best_st.st_size),
                    "mtime_ns": int(best_st.st_mtime_ns),
                    "width": int(row["width"]),
                    "height": int(row["height"]),
                    "match_basis": basis,
                    "confidence": confidence,
                    "conflict": bool(this_conflict),
                    "conflict_location_id": int(ex_for_best) if ex_for_best is not None else None,
                    "other_physical_paths": max(0, len(valid_paths) - 1),
                    "thumb_url": f"/img/relink/{token}",
                }
            )

        candidates.sort(
            key=lambda c: (1 if c["conflict"] else 0, c["match_basis"] != "sha256", c["abs_path"])
        )
        return {
            "can_relink": True,
            "location_id": int(location_id),
            "old_path": old_abs,
            "title": os.path.basename(old_abs),
            "old_file_size": old_size,
            "expected_sha256_available": bool(expected_sha),
            "match_explanation": (
                "已按此前缓存的 SHA-256 内容哈希精确匹配（内容与原文件完全一致）"
                if expected_sha
                else "该位置此前未缓存 SHA-256，按精确字节大小 + 相同宽高尺寸匹配（同名候选优先排前）；请对照缩略图确认是同一张图"
            ),
            "scanned_files": scanned_files,
            "walk_truncated": walk_truncated,
            "candidates": candidates,
        }

    def get_relink_candidate(self, token: str) -> dict[str, Any]:
        with self._lock:
            entry = self._relink_tokens.get(token)
        if entry is None:
            raise NotFoundError("候选关联凭证不存在")
        if float(entry["expires_at"]) <= time.time():
            with self._lock:
                self._relink_tokens.pop(token, None)
            raise NotFoundError("候选关联凭证已过期，请重新点击预览匹配")
        return dict(entry)

    def confirm_relink(self, location_id: int, candidate_token: str) -> dict[str, Any]:
        entry = self.get_relink_candidate(candidate_token)
        if int(entry["location_id"]) != int(location_id):
            raise AppError("RELINK_TOKEN_MISMATCH", "关联凭证与目标位置不匹配，已拒绝", status=409)
        ctx_row = get_location_context(self.db, int(location_id))
        if ctx_row is None:
            raise NotFoundError("原文件位置索引已被移除")

        cand_abs = str(entry["abs_path"])
        root_real = real_path(str(ctx_row["root_path"]))
        if not is_within(real_path(cand_abs), root_real):
            raise AppError("PATH_OUT_OF_SOURCE", "候选文件超出授权来源目录范围，已拒绝关联", status=403)
        if not os.path.isfile(cand_abs):
            raise AppError("FILE_MISSING", "候选文件已被移走或删除，请重新预览匹配", status=410)
        st = os.stat(cand_abs)
        if int(st.st_size) != int(entry["file_size"]) or int(st.st_mtime_ns) != int(entry["mtime_ns"]):
            raise AppError(
                "FILE_CHANGED_SINCE_PREVIEW", "候选文件自预览后已被外部修改，请重新预览确认", status=409
            )
        cand_sha = _sha256_file(cand_abs)
        if entry["sha256"] and cand_sha != entry["sha256"]:
            raise AppError(
                "FILE_CHANGED_SINCE_PREVIEW", "候选文件内容已变化（哈希不符），已停止关联", status=409
            )

        norm_target = norm_abs(cand_abs)
        with self.db.connect() as conn:
            clash = conn.execute(
                "SELECT id FROM file_location WHERE abs_path = ? COLLATE NOCASE", (norm_target,)
            ).fetchone()
            if clash and int(clash["id"]) != int(location_id):
                raise AppError(
                    "RELINK_TARGET_CONFLICT",
                    "目标文件路径已被另一条图库索引位置占用；为避免覆盖冲突已停止关联，请改选其它候选或先处理冲突位置。",
                    status=409,
                )
            conn.execute(
                "UPDATE file_location SET abs_path=?, file_size=?, mtime_ns=?, online=1 WHERE id=?",
                (norm_target, int(st.st_size), int(st.st_mtime_ns), int(location_id)),
            )
            conn.execute(
                "UPDATE location_hash SET file_size=?, mtime_ns=?, sha256=? WHERE location_id=?",
                (int(st.st_size), int(st.st_mtime_ns), cand_sha or "", int(location_id)),
            )
            # 只刷新缩略图版本戳；保留原 image_id、sort_time、is_favorite、game_id、分辨率与尺寸元数据
            conn.execute(
                "UPDATE image SET thumb_stamp=?, updated_at=? WHERE id=?",
                (max(1, int(st.st_mtime_ns) // 1_000_000), int(time.time()), int(ctx_row["image_id"])),
            )
        with self._lock:
            self._relink_tokens.pop(candidate_token, None)
        return {
            "relinked": True,
            "location_id": int(location_id),
            "image_id": int(ctx_row["image_id"]),
            "old_path": str(ctx_row["abs_path"]),
            "new_path": norm_target,
            "thumb_url": f"/img/{int(location_id)}/thumb?size=256",
            "message": "已更新图库索引路径（原图位置未改动，收藏与游戏归属已保留）",
        }

    # ---------------- 重复副本批量移入回收站（逐项复用 TrashService） ----------------

    @staticmethod
    def _clean_int_list(vals: Any, field_name: str) -> list[int]:
        if not isinstance(vals, list) or not all(type(v) is int for v in vals):
            raise ValidationError(f"{field_name} 必须为整数数组")
        return [int(v) for v in vals]

    def preflight_batch(self, selections: Any) -> dict[str, Any]:
        if not isinstance(selections, list) or not selections:
            raise ValidationError("selections 必须为非空数组")
        parsed: list[tuple[str, int, list[int]]] = []
        all_del_ids: list[int] = []
        all_keep_ids: set[int] = set()
        for s in selections:
            if not isinstance(s, dict):
                raise ValidationError("selections 元素格式不正确")
            gk = str(s.get("group_key") or "")[:80]
            keep_raw = s.get("keep_location_id")
            if type(keep_raw) is not int:
                raise ValidationError("keep_location_id 必须为整数")
            keep_id = int(keep_raw)
            del_ids = self._clean_int_list(s.get("delete_location_ids"), "delete_location_ids")
            if keep_id in del_ids:
                raise ValidationError("同一组中不能把“保留项”本身也选入删除", code="KEEP_IN_DELETE_LIST")
            all_del_ids.extend(del_ids)
            all_keep_ids.add(keep_id)
            parsed.append((gk, keep_id, del_ids))

        if not all_del_ids:
            raise ValidationError("请至少勾选一张需要移入回收站的重复副本")
        if len(all_del_ids) > MAX_BATCH_DELETE:
            raise ValidationError(f"单次最多处理 {MAX_BATCH_DELETE} 张，请分批确认整理")
        if len(set(all_del_ids)) != len(all_del_ids):
            raise ValidationError("同一文件被重复勾选，请刷新列表后再试", code="DUPLICATE_SELECTION")
        if set(all_del_ids) & all_keep_ids:
            raise ValidationError(
                "某组保留项被其它组选入了待删清单，已拒绝本次提交", code="KEEP_IN_DELETE_LIST"
            )

        row_ids = list(set(all_del_ids) | set(all_keep_ids))
        path_map: dict[int, str] = {}
        with self.db.connect() as conn:
            for chunk_start in range(0, len(row_ids), 200):
                chunk = row_ids[chunk_start : chunk_start + 200]
                qmarks = ",".join("?" for _ in chunk)
                for r in conn.execute(
                    f"SELECT id, abs_path FROM file_location WHERE id IN ({qmarks})", chunk
                ).fetchall():
                    path_map[int(r["id"])] = str(r["abs_path"])

        ready: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        ready_bytes = 0
        est_release_bytes = 0

        for gk, keep_id, del_ids in parsed:
            keep_path = path_map.get(keep_id)
            if not keep_path or not os.path.isfile(keep_path):
                for did in del_ids:
                    skipped.append(
                        {
                            "location_id": did,
                            "group_key": gk,
                            "reason": "保留项当前在磁盘上不存在（可能已被移动或删除），已跳过整组以保护内容",
                        }
                    )
                continue
            if keep_id in del_ids:
                continue

            for did in del_ids:
                del_path = path_map.get(did)
                if not del_path or not os.path.isfile(del_path):
                    skipped.append(
                        {
                            "location_id": did,
                            "group_key": gk,
                            "reason": "原文件已不在原路径（可能已被外部移动或处理）",
                        }
                    )
                    continue
                try:
                    st_keep = os.stat(keep_path)
                    st_del = os.stat(del_path)
                except OSError:
                    skipped.append(
                        {"location_id": did, "group_key": gk, "reason": "读取文件属性失败，已跳过"}
                    )
                    continue
                if _phys_key(st_keep) == _phys_key(st_del):
                    skipped.append(
                        {
                            "location_id": did,
                            "group_key": gk,
                            "reason": "与保留项是同一物理文件（硬链接/路径别名），删除它不释放空间且避免混淆，已跳过",
                        }
                    )
                    continue
                if not _byte_identical(keep_path, del_path):
                    skipped.append(
                        {
                            "location_id": did,
                            "group_key": gk,
                            "reason": "文件内容已不再与该组保留项一致（可能被外部修改），已跳过",
                        }
                    )
                    continue
                try:
                    pf = self.trash.preflight(did)
                except AppError as e:
                    skipped.append({"location_id": did, "group_key": gk, "reason": e.message})
                    continue
                fsize = int(st_del.st_size)
                ready.append(
                    {
                        "location_id": did,
                        "keep_location_id": keep_id,
                        "group_key": gk,
                        "title": os.path.basename(del_path),
                        "abs_path": del_path,
                        "thumb_url": pf["thumb_url"],
                        "file_size": fsize,
                        "delete_token": pf["delete_token"],
                        "expires_in_seconds": pf["expires_in_seconds"],
                        "nlink": int(st_del.st_nlink),
                    }
                )
                ready_bytes += fsize
                if int(st_del.st_nlink) == 1:
                    est_release_bytes += fsize

        return {
            "ready": ready,
            "skipped": skipped,
            "ready_count": len(ready),
            "skipped_count": len(skipped),
            "ready_bytes": ready_bytes,
            "est_release_bytes": est_release_bytes,
        }

    def confirm_batch(self, items_payload: Any, confirmed: Any) -> dict[str, Any]:
        if confirmed is not True:
            raise AppError("DELETE_NOT_CONFIRMED", "批量移入回收站需要明确确认（confirmed=true）", status=400)
        if not isinstance(items_payload, list) or not items_payload:
            raise ValidationError("待执行清单 items 必须为非空数组")
        if len(items_payload) > MAX_BATCH_DELETE:
            raise ValidationError(f"单次最多执行 {MAX_BATCH_DELETE} 项")

        parsed_items: list[tuple[int, str, int]] = []
        del_ids: list[int] = []
        keep_ids: set[int] = set()
        for it in items_payload:
            if not isinstance(it, dict):
                raise ValidationError("items 元素格式不正确")
            lid = it.get("location_id")
            kid = it.get("keep_location_id")
            token = it.get("delete_token")
            if type(lid) is not int or type(kid) is not int or not isinstance(token, str) or not token:
                raise ValidationError("items 中 location_id/keep_location_id/delete_token 类型不正确")
            parsed_items.append((int(lid), token, int(kid)))
            del_ids.append(int(lid))
            keep_ids.add(int(kid))
        if len(set(del_ids)) != len(del_ids):
            raise ValidationError("清单中存在重复 location_id")
        if set(del_ids) & keep_ids:
            raise ValidationError("清单中保留项与待删位置重叠，已拒绝整批执行", code="KEEP_IN_DELETE_LIST")

        id_list = list(set(del_ids) | set(keep_ids))
        path_map: dict[int, str] = {}
        with self.db.connect() as conn:
            for chunk_start in range(0, len(id_list), 200):
                chunk = id_list[chunk_start : chunk_start + 200]
                qmarks = ",".join("?" for _ in chunk)
                for r in conn.execute(
                    f"SELECT id, abs_path, file_size FROM file_location WHERE id IN ({qmarks})", chunk
                ).fetchall():
                    path_map[int(r["id"])] = str(r["abs_path"])

        results: list[dict[str, Any]] = []
        success_count = 0
        fail_count = 0
        success_bytes = 0

        for loc_id, token, keep_id in parsed_items:
            keep_path = path_map.get(keep_id)
            del_path = path_map.get(loc_id)
            title = os.path.basename(del_path) if del_path else str(loc_id)
            if not keep_path or not os.path.isfile(keep_path):
                results.append(
                    {
                        "location_id": loc_id,
                        "title": title,
                        "ok": False,
                        "code": "KEEP_FILE_MISSING",
                        "message": "执行前检测到该组保留项已不在磁盘上，已跳过本项删除以保护唯一内容",
                    }
                )
                fail_count += 1
                continue
            try:
                st_keep = os.stat(keep_path)
                st_del = os.stat(del_path) if del_path else None
                if st_del is not None and _phys_key(st_keep) == _phys_key(st_del):
                    raise AppError(
                        "HARDLINK_ALIAS_PROTECT",
                        "执行前核对发现待删项与保留项为同一物理文件（硬链接），已跳过",
                        status=409,
                    )
                res = self.trash.execute(loc_id, token, True)
            except AppError as e:
                results.append(
                    {"location_id": loc_id, "title": title, "ok": False, "code": e.code, "message": e.message}
                )
                fail_count += 1
                continue
            except OSError as e:
                results.append(
                    {
                        "location_id": loc_id,
                        "title": title,
                        "ok": False,
                        "code": "IO_CHECK_FAILED",
                        "message": f"执行前文件状态检查失败（{type(e).__name__}），本项已安全跳过",
                    }
                )
                fail_count += 1
                continue
            fsize = int(st_del.st_size) if st_del is not None else 0
            success_count += 1
            success_bytes += fsize
            results.append(
                {
                    "location_id": loc_id,
                    "title": title,
                    "ok": True,
                    "message": str(res.get("message") or "已移入系统回收站"),
                }
            )

        return {
            "results": results,
            "success_count": success_count,
            "fail_count": fail_count,
            "success_bytes": success_bytes,
            "note": "文件已移入 Windows 系统回收站；在清空回收站之前文件仍占用磁盘空间（可在系统回收站中还原），清空后图迹无法找回。",
        }
