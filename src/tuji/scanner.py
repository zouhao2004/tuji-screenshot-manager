"""分批扫描、增量更新、取消恢复与监听增量入库服务（DEC-027）。"""

import logging
import os
import queue
import threading
import time
from collections.abc import Callable
from typing import Any

from .db import Database
from .errors import AppError
from .imaging import ImageMeta, ImageRejectError, ThumbManager, inspect_image
from .sources import (
    SourceService,
    is_allowed_source_media_file,
    is_within,
    real_path,
    scan_walk_roots_for_source,
)
from .tasks import TaskRegistry


class ScanService:
    def __init__(
        self,
        db: Database,
        sources: SourceService,
        thumbs: ThumbManager,
        tasks: TaskRegistry,
        logger: logging.Logger,
        batch_size: int = 50,
        game_resolver: Callable[[Any, int, str], tuple[int | None, str | None]] | None = None,
    ) -> None:
        self.db = db
        self.sources = sources
        self.thumbs = thumbs
        self.tasks = tasks
        self.logger = logger
        self.batch_size = max(5, batch_size)
        self.game_resolver = game_resolver
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._stopping = False
        self._gen_lock = threading.Lock()
        self.library_rev = 0  # 监听增量落库版本号，供前端轻量轮询感知外部文件变化
        self._work_lock = threading.Lock()  # 全量扫描与监听增量写入互斥，防并发收尾冲突
        self._issue_counts: dict[str, int] = {}
        self._task_notes: dict[str, list[str]] = {}
        self._task_totals: dict[str, dict[str, int]] = {}

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stopping = False
        self._thread = threading.Thread(target=self._run_loop, name="tuji-scanner", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stopping = True
        for t in self.tasks.list_active():
            try:
                self.tasks.request_cancel(str(t["task_id"]))
            except Exception:
                pass
        self._queue.put(None)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=6.0)

    def schedule(self, source_id: int | None = None, kind: str = "manual") -> str:
        if source_id is not None:
            self.sources.get(source_id)
        if len(self.tasks.list_active()) >= 12:
            raise AppError("SCAN_QUEUE_BUSY", "扫描任务较多，请稍后再试", status=429)
        tid = self.tasks.create("scan_all" if source_id is None else "scan_source")
        self.tasks.update_counters(tid, discovered=0, indexed=0, skipped=0, failed=0)
        self._issue_counts[tid] = 0
        self._task_totals[tid] = {"idx": 0, "skip": 0, "fail": 0, "done": 0, "disc": 0}
        self._task_notes[tid] = []
        self._queue.put({"task_id": tid, "source_id": source_id, "kind": kind})
        return tid

    def wait_idle(self, timeout: float = 20.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            active = [t for t in self.tasks.list_active() if t["kind"] in {"scan_all", "scan_source"}]
            if not active and self._queue.empty():
                return True
            time.sleep(0.1)
        return False

    def cancel(self, task_id: str) -> dict[str, Any]:
        return self._cancel_impl(task_id)

    def _cancel_impl(self, task_id: str) -> dict[str, Any]:
        state = self.tasks.request_cancel(task_id)
        return {"task_id": task_id, "state": state}

    def _run_loop(self) -> None:
        while not self._stopping:
            try:
                job = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if job is None:
                break
            tid = str(job["task_id"])
            try:
                if self.tasks.should_cancel(tid):
                    self.tasks.finish(tid, "cancelled", "任务在排队时被取消")
                    continue
                self.tasks.mark_running(tid)
                with self._work_lock:
                    if job["source_id"] is None:
                        results: list[str] = []
                        for s in self.sources.list_all():
                            if self.tasks.should_cancel(tid):
                                break
                            results.append(self._scan_one_source(int(s["id"]), tid))
                        if self.tasks.should_cancel(tid) or "cancelled" in results:
                            self._finish_cancelled(tid)
                        elif "failed_partial" in results:
                            cur = self.tasks.get(tid)
                            self._finish_partial(
                                tid,
                                int(cur.get("processed", 0)),
                                "部分来源扫描中途离线，已保留全部已有索引与收藏",
                            )
                        else:
                            self._finish_done(tid)
                    else:
                        res = self._scan_one_source(int(job["source_id"]), tid)
                        if res == "cancelled" or self.tasks.should_cancel(tid):
                            self._finish_cancelled(tid)
                        elif res == "failed_partial":
                            self._finish_partial(
                                tid,
                                int(self._task_totals.get(tid, {}).get("done", 0)),
                                "扫描中途来源离线，已保留全部已有索引与收藏",
                            )
                        else:
                            self._finish_done(tid)
            except Exception as e:
                self.logger.error(
                    "扫描任务异常 task=%s type=%s: %s", tid, type(e).__name__, str(e)[:160], exc_info=True
                )
                try:
                    self.tasks.finish(tid, "failed", "扫描过程中发生内部错误，已保留已提交批次")
                except Exception:
                    pass
            finally:
                self._queue.task_done()

    def _next_gen(self) -> int:
        with self._gen_lock:
            with self.db.connect() as conn:
                row = conn.execute("SELECT COALESCE(MAX(last_scan_gen),0) FROM file_location").fetchone()
            max_db = int(row[0]) if row and row[0] is not None else 0
            return max(int(time.time() * 1000), max_db + 1)

    def _can_read_root(self, root: str) -> tuple[bool, str, str]:
        try:
            it = os.scandir(root)
            it.close()
            return True, "ok", ""
        except FileNotFoundError:
            return False, "offline", "来源目录不存在或磁盘未挂载"
        except PermissionError:
            return False, "denied", "没有读取该来源目录的权限"
        except OSError as e:
            return False, "offline", f"来源目录暂时不可访问（{type(e).__name__}）"

    def _scan_one_source(self, source_id: int, tid: str) -> str:
        """扫描单个来源并累计到任务总进度；不自行结束任务（由 _run_loop 统一收尾）。

        返回 "done"（含离线跳过本来源）| "cancelled" | "failed_partial"（扫描中途根目录故障）。
        """
        totals = self._task_totals.setdefault(tid, {"idx": 0, "skip": 0, "fail": 0, "done": 0})
        base_disc = self.tasks.get(tid)["counters"].get("discovered", 0)
        source = self.sources.get(source_id)
        if not source["enabled"]:
            self._record_message(tid, f"来源“{source['label']}”已停用，跳过")
            return "done"

        root = real_path(str(source["root_path"]))
        ok, st_code, st_msg = self._can_read_root(root)
        if not ok:
            # 根目录离线/无权限：保留所有已有索引与收藏，不执行缺失清理
            self.sources.set_status(source_id, st_code, st_msg)
            self._record_message(tid, f"来源离线或不可读（{source['label']}），已跳过并保留已有索引")
            return "done"

        self.sources.set_status(source_id, "ok", None)
        gen = self._next_gen()
        from .sources import WalkStats, iter_source_images

        stats = WalkStats()
        batch: list[tuple[str, os.stat_result]] = []
        cancelled = False
        root_error = False

        def flush_batch() -> None:
            nonlocal batch
            if not batch:
                return
            d, s_cnt, f_cnt = self._process_batch(source_id, tid, batch, gen)
            totals["idx"] += d
            totals["skip"] += s_cnt
            totals["fail"] += f_cnt
            totals["done"] += len(batch)
            batch.clear()
            # 累计发现数 = 进入本来源前其它来源累计 + 本来源当前已发现
            self.tasks.update_counters(
                tid,
                discovered=base_disc + stats.yielded,
                indexed=totals["idx"],
                skipped=totals["skip"],
                failed=totals["fail"],
            )
            self.tasks.report(tid, totals["done"])

        try:
            from itertools import chain

            walk_roots = scan_walk_roots_for_source(source, root)
            walk_streams = (iter_source_images(wr, stats) for wr in walk_roots)
            for path, st in chain.from_iterable(walk_streams):
                batch.append((path, st))
                if len(batch) >= self.batch_size:
                    flush_batch()
                    if self.tasks.should_cancel(tid):
                        cancelled = True
                        break
            if not cancelled and batch:
                flush_batch()
        except OSError:
            root_error = True

        if root_error:
            self.sources.set_status(source_id, "offline", "扫描过程中来源目录不可访问")
            return "failed_partial"
        if cancelled or self.tasks.should_cancel(tid):
            return "cancelled"

        # 完整走完本来源扫描才标记本次未见到（外部删除/移走）的位置为离线，收藏与元数据保留
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE file_location SET online=0 WHERE source_id=? AND last_scan_gen < ?",
                (source_id, gen),
            )
        self.sources.touch_last_scan(source_id)
        self.thumbs.enforce_budget()
        return "done"

    def _process_batch(
        self, source_id: int, tid: str, batch: list[tuple[str, os.stat_result]], gen: int
    ) -> tuple[int, int, int]:
        """返回 (新增或更新, 未变化跳过, 失败隔离)。SQL 事务短，解码与缩略图生成在事务外完成。"""
        paths = [p for p, _ in batch]
        placeholders = ",".join("?" for _ in paths)
        with self.db.connect() as conn:
            rows = conn.execute(
                f"SELECT id, image_id, abs_path, file_size, mtime_ns, online FROM file_location "
                f"WHERE source_id=? AND abs_path IN ({placeholders})",
                [source_id, *paths],
            ).fetchall()
        existing_by_norm = {os.path.normcase(str(r["abs_path"])): dict(r) for r in rows}

        unchanged_paths: list[str] = []
        to_inspect: list[tuple[str, os.stat_result]] = []
        for p, st in batch:
            old = existing_by_norm.get(os.path.normcase(os.path.normpath(p)))
            if (
                old
                and int(old["online"]) == 1
                and int(old["file_size"]) == st.st_size
                and int(old["mtime_ns"]) == st.st_mtime_ns
            ):
                unchanged_paths.append(p)
            else:
                to_inspect.append((p, st))

        # 事务外解码校验
        valid_items: list[tuple[str, os.stat_result, ImageMeta, bool]] = []
        failed_items: list[tuple[str, str, str]] = []
        root_real = real_path(str(self.sources.get(source_id)["root_path"]))
        for p, st in to_inspect:
            if not is_within(p, root_real):
                continue
            try:
                meta = inspect_image(p)
                old = existing_by_norm.get(os.path.normcase(os.path.normpath(p)))
                # 已存在文件元数据未变但因离线重新上线只需恢复 online=1
                if (
                    old
                    and int(old["file_size"]) == st.st_size
                    and int(old["mtime_ns"]) == st.st_mtime_ns
                    and int(old["online"]) == 0
                ):
                    valid_items.append((p, st, meta, True))
                else:
                    valid_items.append((p, st, meta, False))
            except ImageRejectError as e:
                failed_items.append((p, e.reason_code, e.detail))

        now_ts = int(time.time())
        # 短事务写库
        with self.db.connect() as conn:
            for p in unchanged_paths:
                conn.execute(
                    "UPDATE file_location SET online=1, last_scan_gen=? WHERE source_id=? AND abs_path=?",
                    (gen, source_id, p),
                )
            changed_pairs: list[tuple[int, str, os.stat_result]] = []
            for p, st, meta, only_restore in valid_items:
                gid, acct = self.game_resolver(conn, source_id, p) if self.game_resolver else (None, None)
                if only_restore:
                    conn.execute(
                        "UPDATE file_location SET online=1, last_scan_gen=?, steam_account_id=? WHERE source_id=? AND abs_path=?",
                        (gen, acct, source_id, p),
                    )
                    if old is not None:
                        conn.execute("UPDATE image SET game_id=? WHERE id=?", (gid, int(old["image_id"])))
                    continue
                stamp = max(1, int(st.st_mtime_ns // 1_000_000))
                old = existing_by_norm.get(os.path.normcase(os.path.normpath(p)))
                if old:
                    iid = int(old["image_id"])
                    conn.execute(
                        "UPDATE image SET width=?, height=?, format=?, sort_time=?, time_source=?, ctime=?, "
                        "status='active', thumb_stamp=?, game_id=?, updated_at=? WHERE id=?",
                        (
                            meta.width,
                            meta.height,
                            meta.fmt,
                            meta.sort_time,
                            meta.time_source,
                            meta.ctime,
                            stamp,
                            gid,
                            now_ts,
                            iid,
                        ),
                    )
                    conn.execute(
                        "UPDATE file_location SET file_size=?, mtime_ns=?, online=1, last_scan_gen=?, steam_account_id=? "
                        "WHERE source_id=? AND abs_path=?",
                        (st.st_size, st.st_mtime_ns, gen, acct, source_id, p),
                    )
                else:
                    cur = conn.execute(
                        "INSERT INTO image(sha256, width, height, format, sort_time, time_source, ctime, is_favorite, "
                        "game_id, status, thumb_stamp, first_seen_at, updated_at) VALUES(NULL,?,?,?,?,?,?,0,?,'active',?,?,?)",
                        (
                            meta.width,
                            meta.height,
                            meta.fmt,
                            meta.sort_time,
                            meta.time_source,
                            meta.ctime,
                            gid,
                            stamp,
                            now_ts,
                            now_ts,
                        ),
                    )
                    iid = int(cur.lastrowid or 0)
                    conn.execute(
                        "INSERT INTO file_location(image_id, source_id, abs_path, file_size, mtime_ns, online, last_scan_gen, steam_account_id) "
                        "VALUES(?,?,?,?,?,1,?,?)",
                        (iid, source_id, os.path.normpath(p), st.st_size, st.st_mtime_ns, gen, acct),
                    )
                changed_pairs.append((iid, p, st))
            # 失败但已存在的文件只推进 last_scan_gen，避免被收尾误判为缺失；不更新 mtime_ns 以便下次重试解码
            failed_paths = {p for p, _, _ in failed_items}
            for p in failed_paths:
                conn.execute(
                    "UPDATE file_location SET last_scan_gen=? WHERE source_id=? AND abs_path=?",
                    (gen, source_id, p),
                )

            issue_budget = max(0, 50 - self._issue_counts.get(tid, 0))
            for p, code, detail in failed_items[:issue_budget]:
                conn.execute(
                    "INSERT INTO scan_issue(task_id, source_id, file_name, reason_code, detail, created_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (tid, source_id, os.path.basename(p), code, detail, now_ts),
                )
            self._issue_counts[tid] = self._issue_counts.get(tid, 0) + min(len(failed_items), issue_budget)

        # 事务提交后生成网格缩略图（256px），1024px 在请求预览时按需生成并持久缓存
        for _iid, p, st in changed_pairs:
            try:
                self.thumbs.get_or_create(p, st.st_mtime_ns, 256)
            except Exception:
                pass

        return len(changed_pairs), len(unchanged_paths), len(failed_items)

    def apply_watch_batch(
        self,
        source_id: int,
        upsert_paths: list[str],
        deleted_paths: list[str],
        moved_pairs: list[tuple[str, str]],
    ) -> None:
        """监听驱动的局部增量（绝不做全目录 missing 收尾）。"""
        with self._work_lock:
            source = self.sources.get(source_id)
            root_real = real_path(str(source["root_path"]))
            is_steam_root_layout = (
                source.get("kind") == "steam" and source.get("detected_layout") == "steam_root"
            )
            ud_root = os.path.join(root_real, "userdata")

            def allowed_watch(p: str) -> bool:
                if not is_allowed_source_media_file(p, root_real):
                    return False
                if is_steam_root_layout and not is_within(p, ud_root):
                    return False
                return True

            moved_ok: list[tuple[str, os.stat_result]] = []
            moved_direct = 0
            now_ts = int(time.time())
            with self.db.connect() as conn:
                for old_p, new_p in moved_pairs:
                    old_row = conn.execute(
                        "SELECT id, image_id FROM file_location WHERE source_id=? AND abs_path=?",
                        (source_id, old_p),
                    ).fetchone()
                    if old_row and not allowed_watch(new_p):
                        # 移入排除目录（如 thumbnails/）等同于从有效图库移出，仅标离线不删索引
                        conn.execute("UPDATE file_location SET online=0 WHERE id=?", (int(old_row["id"]),))
                        continue
                    if old_row and allowed_watch(new_p) and os.path.isfile(new_p):
                        try:
                            meta = inspect_image(new_p)
                            st = os.stat(new_p)
                        except (ImageRejectError, OSError):
                            continue
                        # 目标路径若已被另一条位置占用则不覆盖，按普通新增处理
                        occupied = conn.execute(
                            "SELECT id FROM file_location WHERE abs_path=? AND id<>?",
                            (new_p, int(old_row["id"])),
                        ).fetchone()
                        if occupied is None:
                            mgid, macct = (
                                self.game_resolver(conn, source_id, new_p)
                                if self.game_resolver
                                else (None, None)
                            )
                            conn.execute(
                                "UPDATE file_location SET abs_path=?, file_size=?, mtime_ns=?, online=1, steam_account_id=? WHERE id=?",
                                (
                                    os.path.normpath(new_p),
                                    st.st_size,
                                    st.st_mtime_ns,
                                    macct,
                                    int(old_row["id"]),
                                ),
                            )
                            conn.execute(
                                "UPDATE image SET width=?, height=?, format=?, sort_time=?, time_source=?, ctime=?, "
                                "thumb_stamp=?, game_id=?, updated_at=? WHERE id=?",
                                (
                                    meta.width,
                                    meta.height,
                                    meta.fmt,
                                    meta.sort_time,
                                    meta.time_source,
                                    meta.ctime,
                                    max(1, int(st.st_mtime_ns // 1_000_000)),
                                    mgid,
                                    now_ts,
                                    int(old_row["image_id"]),
                                ),
                            )
                            moved_direct += 1
                            moved_ok.append((new_p, st))
                for dp in deleted_paths:
                    conn.execute(
                        "UPDATE file_location SET online=0 WHERE source_id=? AND abs_path=?",
                        (source_id, os.path.normpath(dp)),
                    )

            # 移动新位置的缩略图按需/直接生成（保留原 image_id 与收藏）
            for p, st in moved_ok:
                try:
                    self.thumbs.get_or_create(p, st.st_mtime_ns, 256)
                except Exception:
                    pass

            # 未直接匹配的旧移动源按普通新增路径处理
            extra = [p for p in upsert_paths if allowed_watch(p)]
            if extra:
                batch = []
                for p in extra[:200]:
                    try:
                        batch.append((p, os.stat(p)))
                    except OSError:
                        pass
                gen = self._next_gen()
                for i in range(0, len(batch), self.batch_size):
                    self._process_batch(source_id, "watch_local", batch[i : i + self.batch_size], gen)
            if moved_direct or deleted_paths or extra:
                with self._gen_lock:
                    self.library_rev += 1
            if moved_direct or deleted_paths:
                self.logger.debug(
                    "监听更新 source=%s 移动直改=%d 删除标记=%d", source_id, moved_direct, len(deleted_paths)
                )

    # ---------- 任务状态持久化辅助 ----------
    def _record_message(self, tid: str, message: str) -> None:
        self._task_notes.setdefault(tid, []).append(message)

    def _finish_done(self, tid: str) -> None:
        t = self.tasks.get(tid)
        if t["state"] in {"cancelled", "failed", "done"}:
            return
        c = t["counters"]
        notes = "；".join(self._task_notes.pop(tid, []))
        msg = f"完成：新增/更新 {c.get('indexed', 0)}，跳过 {c.get('skipped', 0)}，失败隔离 {c.get('failed', 0)}"
        if notes:
            msg = f"{msg}（{notes}）"
        self.tasks.finish(tid, "done", msg)
        self._persist_task(tid)

    def _finish_cancelled(self, tid: str) -> None:
        self.tasks.finish(tid, "cancelled", "已取消：已提交批次保留，未扫描位置保持原索引")
        self._task_notes.pop(tid, None)
        self._persist_task(tid)

    def _finish_partial(self, tid: str, done: int, message: str) -> None:
        self.tasks.finish(tid, "failed", message)
        self._task_notes.pop(tid, None)
        self._persist_task(tid)

    def _persist_task(self, tid: str) -> None:
        t = self.tasks.get(tid)
        c = t["counters"]
        try:
            with self.db.connect() as conn:
                conn.execute(
                    "INSERT INTO scan_task(task_id, kind, state, processed, indexed, skipped, total_hint, error_summary, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,NULL,?,?,?) ON CONFLICT(task_id) DO UPDATE SET state=excluded.state, "
                    "processed=excluded.processed, indexed=excluded.indexed, skipped=excluded.skipped, updated_at=excluded.updated_at",
                    (
                        tid,
                        t["kind"],
                        t["state"],
                        t["processed"],
                        c.get("indexed", 0),
                        c.get("skipped", 0),
                        t["message"],
                        int(time.time()),
                        int(time.time()),
                    ),
                )
        except Exception:
            pass
