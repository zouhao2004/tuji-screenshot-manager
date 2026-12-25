"""应用运行时生命周期：组装路径、日志、数据库、设置、扫描、缩略图、监听与 HTTP 服务。"""

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .backup_service import BackupService
from .config import AppPaths, resolve_paths
from .db import Database
from .dedup import DedupService
from .dialog import pick_folder_native
from .discovery import DiscoveryService
from .games import GameService
from .imaging import ThumbManager
from .logging_setup import close_logging, configure_logging
from .scanner import ScanService
from .server import AppContext, AppServer
from .settings import SettingsService
from .sources import SourceService
from .tasks import TaskRegistry
from .trash_guard import TrashService
from .watcher import LibraryWatcher


class AppRuntime:
    def __init__(
        self,
        data_dir: Path | str | None = None,
        port: int = 0,
        *,
        auto_scan: bool = True,
        enable_watcher: bool = True,
        steam_roots_provider: Callable[[], list[str]] | None = None,
    ) -> None:
        self.paths: AppPaths = resolve_paths(data_dir)
        self.logger: logging.Logger = configure_logging(self.paths.log_dir)
        self.db = Database(self.paths.db_path)
        self.db.initialize()
        self.settings = SettingsService(self.db)
        self.tasks = TaskRegistry()
        self.trash = TrashService(self.db)
        self.sources = SourceService(self.db)
        self.games = GameService(self.db)
        self.discovery = DiscoveryService(self.db, steam_roots_provider)
        self.thumbs = ThumbManager(self.paths, lambda: int(self.settings.get_all()["cache_limit_mb"]))
        self.scanner = ScanService(
            self.db,
            self.sources,
            self.thumbs,
            self.tasks,
            self.logger,
            game_resolver=self.games.resolve_for_conn,
        )
        self.watcher = LibraryWatcher(self.sources, self.logger, self.scanner.apply_watch_batch)
        self.dedup = DedupService(self.db, self.thumbs, self.trash, self.tasks, self.logger, self.paths)
        self.backup = BackupService(
            self.db, self.paths, self.settings, self.scanner, self.thumbs, self.tasks, self.logger
        )
        self._enable_watcher = enable_watcher
        self._auto_scan = auto_scan

        self.ctx = AppContext(
            paths=self.paths,
            db=self.db,
            settings=self.settings,
            tasks=self.tasks,
            logger=self.logger,
            sources=self.sources,
            scanner=self.scanner,
            thumbs=self.thumbs,
            games=self.games,
            discovery=self.discovery,
            trash=self.trash,
            dedup=self.dedup,
            backup=self.backup,
            sync_watches_fn=self.sync_watches,
            remove_source_safe_fn=self.remove_source_safe,
            choose_folder_fn=pick_folder_native,
            watching_map_fn=self.watching_map,
        )
        self.server = AppServer(self.ctx, port=port)
        self.ctx.stop_callback = self.stop  # 覆盖为整机优雅停机（HTTP+监听+扫描+日志）
        self.port: int = int(self.server.httpd.server_address[1])
        self.url: str = self.server.url
        self.token_url: str = self.server.token_url
        self.startup_token: str = self.ctx.startup_token
        self._run_file: Path = self.paths.run_dir / "server.json"
        self._stopping = False
        self._stop_lock = threading.Lock()
        self._stop_done = threading.Event()
        self._started = False

    def sync_watches(self) -> None:
        if self._enable_watcher:
            self.watcher.sync_watches()

    def watching_map(self) -> dict[int, bool]:
        if not self._enable_watcher:
            return {}
        return self.watcher.watching_map()

    def remove_source_safe(self, source_id: int) -> dict[str, Any]:
        # 与正在执行的扫描互斥，避免外键删除冲突
        with self.scanner._work_lock:
            res = self.sources.remove_source(source_id)
        self.sync_watches()
        return {**res, "removed": True}

    def start(self) -> "AppRuntime":
        if self._started:
            return self
        self.server.start()
        self.scanner.start()
        if self._enable_watcher:
            try:
                self.watcher.start()
            except Exception as e:
                self.logger.warning("实时监听启动失败（%s），降级为启动与手动扫描", type(e).__name__)

        meta: dict[str, Any] = {
            "pid": os.getpid(),
            "port": self.port,
            "url": self.url,
            "token_url": self.token_url,
            "startup_token": self.startup_token,
            "started_at": time.time(),
        }
        self._run_file.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        self._started = True
        self.logger.info("本地服务已启动：127.0.0.1:%d，数据模式 %s", self.port, self.paths.data_dir_mode)

        # DEC-027 + DEC-037：启动增量同步（有已启用来源且 startup_sync_enabled 开启时调度）
        if (
            self._auto_scan
            and bool(self.settings.get_all().get("startup_sync_enabled", True))
            and self.sources.list_all()
        ):
            try:
                self.scanner.schedule(None, kind="startup")
            except Exception as e:
                self.logger.warning("启动增量同步调度失败：%s", type(e).__name__)
        return self

    def stop(self) -> None:
        with self._stop_lock:
            already = self._stopping
            if not already:
                self._stopping = True
        if already:
            # 其他线程正在执行停机清理：等待其完成（避免主线程先退出导致守护线程未清理完）
            self._stop_done.wait(timeout=15.0)
            return
        try:
            self.server.stop()
            for t in self.tasks.list_active():
                try:
                    self.tasks.request_cancel(str(t["task_id"]))
                except Exception:
                    pass
            self.watcher.stop()
            self.backup.stop()
            self.dedup.stop()
            self.scanner.stop()
            try:
                if self._run_file.exists():
                    self._run_file.unlink()
            except OSError:
                pass
            self.logger.info("本地服务已停止，运行资源已释放")
            close_logging()
        finally:
            self._stop_done.set()
