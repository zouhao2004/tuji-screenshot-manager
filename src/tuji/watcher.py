"""实时目录监听：watchdog 封装、0.4s 事件合并去抖、移动/删除映射与降级恢复。"""

import logging
import os
import queue
import threading
import time
from typing import Any

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver

from .sources import SUPPORTED_EXTS, SourceService, is_hidden_name, is_within, real_path


class _Handler(FileSystemEventHandler):
    def __init__(self, owner: "LibraryWatcher") -> None:
        super().__init__()
        self.owner = owner

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self.owner.push("upsert", str(event.src_path))

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self.owner.push("upsert", str(event.src_path))

    def on_deleted(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self.owner.push("delete", str(event.src_path))

    def on_moved(self, event: Any) -> None:
        if not getattr(event, "is_directory", False):
            self.owner.push("move", str(event.src_path), str(getattr(event, "dest_path", "")))


class LibraryWatcher:
    def __init__(
        self, sources: SourceService, logger: logging.Logger, on_batch: Any, debounce_sec: float = 0.4
    ) -> None:
        self.sources = sources
        self.logger = logger
        self.on_batch = on_batch
        self.debounce_sec = debounce_sec
        self._observer: BaseObserver | None = None
        self._watches: dict[int, Any] = {}  # source_id -> ObservedWatch
        self._roots: dict[int, str] = {}
        self._q: queue.Queue[tuple[str, str, str]] = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.healthy = False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._observer = Observer()
        self._observer.daemon = True
        self._observer.start()
        self.healthy = True
        self.sync_watches()
        self._thread = threading.Thread(target=self._debounce_loop, name="tuji-watcher-debounce", daemon=True)
        self._thread.start()

    def sync_watches(self) -> None:
        if self._observer is None or not self.healthy:
            return
        desired = {
            int(s["id"]): real_path(str(s["root_path"]))
            for s in self.sources.list_all()
            if s["enabled"]
            and s["watch_enabled"]
            and s["status"] == "ok"
            and os.path.isdir(str(s["root_path"]))
        }
        for sid in list(self._watches.keys()):
            if sid not in desired:
                try:
                    self._observer.unschedule(self._watches.pop(sid))
                except Exception:
                    pass
                self._roots.pop(sid, None)
        for sid, rp in desired.items():
            if sid not in self._watches or self._roots.get(sid) != rp:
                if sid in self._watches:
                    try:
                        self._observer.unschedule(self._watches.pop(sid))
                    except Exception:
                        pass
                try:
                    self._watches[sid] = self._observer.schedule(_Handler(self), rp, recursive=True)
                    self._roots[sid] = rp
                except Exception as e:
                    self.logger.warning(
                        "来源 %s 挂载实时监听失败（%s），将依赖手动刷新降级", sid, type(e).__name__
                    )

    def _owner_for_path(self, path: str) -> int | None:
        rp = real_path(path)
        candidates = [(len(r), sid) for sid, r in self._roots.items() if is_within(rp, r)]
        return max(candidates)[1] if candidates else None

    def push(self, kind: str, src: str, dest: str = "") -> None:
        if not self.healthy:
            return
        # 仅保留可能需要的文件（目标移动路径或源路径扩展名命中，或删除事件）
        if kind in {"upsert", "move"} and dest and os.path.splitext(dest)[1].lower() not in SUPPORTED_EXTS:
            return
        if kind == "upsert" and os.path.splitext(src)[1].lower() not in SUPPORTED_EXTS:
            return
        if is_hidden_name(os.path.basename(src)):
            return
        try:
            self._q.put((kind, src, dest), timeout=1)
        except queue.Full:
            self.healthy = False

    def _debounce_loop(self) -> None:
        while not self._stop_event.is_set():
            files: dict[str, str] = {}
            moves: dict[str, str] = {}
            last_at = time.monotonic()
            try:
                item = self._q.get(timeout=0.2)
                files, moves, last_at = self._merge_first(item, files, moves, last_at)
            except queue.Empty:
                continue

            while time.monotonic() - last_at < self.debounce_sec:
                remain = max(0.02, self.debounce_sec - (time.monotonic() - last_at))
                try:
                    item = self._q.get(timeout=remain)
                    files, moves, last_at = self._merge_first(item, files, moves, last_at)
                except queue.Empty:
                    break
            if files or moves:
                self._dispatch(files, moves)

    def _merge_first(
        self,
        item: tuple[str, str, str],
        files: dict[str, str],
        moves: dict[str, str],
        last_at: float,
    ) -> tuple[dict[str, str], dict[str, str], float]:
        kind, src, dest = item
        last_at = time.monotonic()
        if kind == "move" and dest:
            moves[src] = dest
            files.pop(src, None)
        elif kind == "delete":
            files[src] = "delete"
        else:
            if src not in moves.values():
                files[src] = "upsert"
        return files, moves, last_at

    def _dispatch(self, files: dict[str, str], moves: dict[str, str]) -> None:
        by_source: dict[int, dict[str, list]] = {}

        def bucket(sid: int) -> dict[str, list]:
            if sid not in by_source:
                by_source[sid] = {"upsert": [], "delete": [], "move": []}
            return by_source[sid]

        for old_p, new_p in moves.items():
            sid = self._owner_for_path(old_p) or self._owner_for_path(new_p)
            if sid is not None:
                bucket(sid)["move"].append((os.path.normpath(old_p), os.path.normpath(new_p)))
                # 移动目标若在同一来源则无需重复走 upsert
                files.pop(new_p, None)
        for p, action in files.items():
            sid = self._owner_for_path(p)
            if sid is None:
                continue
            if action == "delete":
                bucket(sid)["delete"].append(os.path.normpath(p))
            else:
                # 排除 thumbnails 目录中的事件
                if "thumbnails" in [part.lower() for part in p.split(os.sep)]:
                    continue
                bucket(sid)["upsert"].append(os.path.normpath(p))

        for sid, b in by_source.items():
            try:
                self.on_batch(sid, b["upsert"], b["delete"], b["move"])
            except Exception as e:
                self.logger.warning("监听批次处理异常 source=%s：%s（触发降级补扫）", sid, type(e).__name__)
                self.healthy = False
                break
        if not self.healthy and self._observer is not None:
            try:
                self._observer.stop()
            except Exception:
                pass

    def watching_map(self) -> dict[int, bool]:
        if not self.healthy or self._observer is None or not self._observer.is_alive():
            return {}
        return {sid: True for sid in self._watches}

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=4.0)
        if self._observer is not None:
            try:
                self._observer.stop()
                self._observer.join(timeout=4.0)
            except Exception:
                pass
            self._observer = None
        self._watches.clear()
        self._roots.clear()
        self.healthy = False
