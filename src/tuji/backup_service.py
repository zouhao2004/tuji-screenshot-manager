"""P11 数据保护服务：元数据导出、数据库在线备份/保留轮换与安全恢复、后台缩略图重建（DEC-037）。

安全边界：
- 只处理图库自己的数据库与元数据，绝不复制、覆盖、删除任何原始截图文件。
- 轮换只删除 `tuji_backup_YYYYMMDD_HHMMSS_xxxx.db` 严格命名的常规备份；恢复前安全备份放 `safety/` 子目录永不自动轮换。
- 读取备份文件一律只读 URI（`mode=ro` + `query_only=ON`），不改动备份文件本身、不在旁边生成 -wal 文件。
- 恢复先在临时副本完成迁移（旧版本升级到当前 schema）与完整性/外键校验，再在线写回当前库，失败自动用安全备份回滚。
"""

import json
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import AppPaths
from .db import SCHEMA_VERSION, Database
from .errors import AppError, NotFoundError, ValidationError
from .settings import SettingsService
from .sources import is_within

_BACKUP_NAME_RE = re.compile(r"^tuji_backup_\d{8}_\d{6}_[0-9a-f]{4}\.db$")


class BackupService:
    def __init__(
        self,
        db: Database,
        paths: AppPaths,
        settings: SettingsService,
        scanner: Any,
        thumbs: Any,
        tasks: Any,
        logger: Any,
    ) -> None:
        self.db = db
        self.paths = paths
        self.settings = settings
        self.scanner = scanner
        self.thumbs = thumbs
        self.tasks = tasks
        self.logger = logger
        self._rebuild_lock = threading.Lock()
        self._rebuild_tid: str | None = None
        self._rebuild_thread: threading.Thread | None = None

    # ---------------- 目录与工具 ----------------

    def default_backup_dir(self) -> Path:
        return self.paths.data_dir / "backups"

    def effective_backup_dir(self) -> Path:
        configured = str(self.settings.get_all().get("backup_dir") or "").strip()
        if configured:
            return Path(configured)
        return self.default_backup_dir()

    @staticmethod
    def ensure_writable_dir(path_str: str) -> Path:
        p = Path(path_str)
        if not p.is_absolute():
            raise ValidationError("备份目录必须是绝对路径", code="INVALID_SETTING")
        try:
            p.mkdir(parents=True, exist_ok=True)
            probe = p / f".tuji_write_probe_{os.getpid()}_{int(time.time() * 1000)}.tmp"
            probe.write_bytes(b"probe")
            os.remove(str(probe))
        except OSError as e:
            raise ValidationError(
                f"备份目录不可写（{type(e).__name__}），请检查目录权限或换一个本地目录",
                code="BACKUP_DIR_NOT_WRITABLE",
            ) from e
        return p

    @staticmethod
    def _open_readonly(db_path: Path) -> sqlite3.Connection:
        uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return conn

    def _resolve_named_db(self, name: str, category: str = "backup") -> Path:
        if not isinstance(name, str) or not name or name != os.path.basename(name) or ".." in name:
            raise ValidationError("备份文件名不合法（只能传当前备份目录内的文件名）")
        root = (
            (self.effective_backup_dir() / "safety") if category == "safety" else self.effective_backup_dir()
        )
        target = root / name
        if not is_within(str(target), str(root)) or not target.is_file():
            raise NotFoundError("指定备份文件不存在或不在当前备份目录中")
        return target

    def _backup_entry(self, p: Path, kind: str) -> dict[str, Any]:
        st = p.stat()
        ver = None
        try:
            c = self._open_readonly(p)
            try:
                ver = int(c.execute("PRAGMA user_version").fetchone()[0])
            finally:
                c.close()
        except sqlite3.Error:
            ver = None
        return {
            "name": p.name,
            "path": str(p),
            "size_bytes": int(st.st_size),
            "mtime": int(st.st_mtime),
            "kind": kind,
            "user_version": ver,
        }

    # ---------------- 数据库备份与轮换 ----------------

    def create_backup(self, kind: str = "manual") -> dict[str, Any]:
        root = self.ensure_writable_dir(str(self.effective_backup_dir()))
        now = datetime.now()
        stamp = now.strftime("%Y%m%d_%H%M%S")
        rand = secrets.token_hex(2)

        if kind == "safety":
            target_dir = root / "safety"
            target_dir.mkdir(parents=True, exist_ok=True)
            out = target_dir / f"tuji_safety_{stamp}_{rand}.db"
            entry_kind = "safety"
        else:
            out = root / f"tuji_backup_{stamp}_{rand}.db"
            entry_kind = "backup"

        src = sqlite3.connect(str(self.db.path), timeout=30.0)
        dst = sqlite3.connect(str(out), timeout=30.0)
        try:
            src.backup(dst)
        except Exception:
            try:
                dst.close()
            finally:
                src.close()
            if out.exists():
                os.remove(str(out))
            raise AppError(
                "BACKUP_CREATE_FAILED", "数据库备份创建失败，已清理未完成文件，原数据库未受影响", status=500
            )
        finally:
            try:
                src.close()
            except Exception:
                pass
            try:
                dst.close()
            except Exception:
                pass

        # 快速一致性检查
        chk = self._open_readonly(out)
        try:
            ok = str(chk.execute("PRAGMA quick_check").fetchone()[0]) == "ok"
        finally:
            chk.close()
        if not ok:
            os.remove(str(out))
            raise AppError(
                "BACKUP_VERIFY_FAILED", "新建备份未通过一致性快速检查，已删除坏备份，原库未受影响", status=500
            )

        # 常规备份按保留份数轮换（仅严格匹配本服务命名规则的文件）
        removed_old = 0
        if entry_kind == "backup":
            keep_n = int(self.settings.get_all().get("backup_keep_count") or 5)
            candidates = [x for x in root.iterdir() if x.is_file() and _BACKUP_NAME_RE.match(x.name)]
            candidates.sort(key=lambda x: (x.stat().st_mtime, x.name), reverse=True)
            for extra in candidates[keep_n:]:
                try:
                    os.remove(str(extra))
                    removed_old += 1
                except OSError:
                    pass

        entry = self._backup_entry(out, entry_kind)
        entry["rotated_deleted_count"] = removed_old
        entry["message"] = f"数据库备份已保存（{round(entry['size_bytes'] / 1024, 1)} KB）"
        return entry

    def list_backups(self) -> dict[str, Any]:
        root = self.effective_backup_dir()
        root_existed = root.is_dir()
        backups: list[dict[str, Any]] = []
        if root_existed:
            for p in sorted(root.glob("tuji_backup_*.db"), key=lambda x: x.name, reverse=True):
                if _BACKUP_NAME_RE.match(p.name):
                    try:
                        backups.append(self._backup_entry(p, "backup"))
                    except OSError:
                        continue
        safety_dir = root / "safety"
        safety_count = len(list(safety_dir.glob("tuji_safety_*.db"))) if safety_dir.is_dir() else 0
        return {
            "effective_backup_dir": str(root),
            "default_backup_dir": str(self.default_backup_dir()),
            "is_default_dir": str(root) == str(self.default_backup_dir()),
            "keep_count": int(self.settings.get_all().get("backup_keep_count") or 5),
            "backups": backups,
            "safety_backup_count": safety_count,
        }

    # ---------------- 元数据导出 ----------------

    def export_dir(self) -> Path:
        d = self.paths.data_dir / "exports"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def export_metadata(self) -> dict[str, Any]:
        d = self.export_dir()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        fname = f"tuji_metadata_{stamp}_{secrets.token_hex(2)}.json"
        out = d / fname
        with self.db.connect() as conn:
            sources = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, kind, root_path, label, steam_appid, custom_game_name, detected_layout, enabled, watch_enabled, status FROM source ORDER BY id"
                ).fetchall()
            ]
            games = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, appid, resolved_name, custom_alias FROM game ORDER BY id"
                ).fetchall()
            ]
            locations = [
                dict(r)
                for r in conn.execute(
                    "SELECT fl.abs_path, fl.file_size, fl.online, im.width, im.height, im.format, im.sort_time, im.is_favorite, im.game_id, s.label AS source_label "
                    "FROM file_location fl JOIN image im ON im.id=fl.image_id JOIN source s ON s.id=fl.source_id WHERE im.status='active' ORDER BY fl.id"
                ).fetchall()
            ]
        payload = {
            "app": "图迹 (Tuji)",
            "export_format": 1,
            "exported_at": datetime.now().isoformat(timespec="seconds"),
            "schema_version": SCHEMA_VERSION,
            "privacy_note": "本文件只包含来源配置、游戏别名、设置、索引元数据与收藏标记，不包含任何截图原图或缩略图像素。",
            "settings": self.settings.get_all(),
            "sources": sources,
            "games": games,
            "locations": locations,
        }
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return {
            "filename": fname,
            "path": str(out),
            "size_bytes": int(out.stat().st_size),
            "source_count": len(sources),
            "location_count": len(locations),
            "message": "元数据 JSON 已导出（不含原图文件），已保存在下方所示路径",
        }

    def reveal_artifact(self, filename: str, category: str) -> dict[str, Any]:
        """仅按已验证文件名在资源管理器定位本服务生成的备份或导出文件。"""
        if category == "export":
            if not filename.endswith(".json") or filename != os.path.basename(filename):
                raise ValidationError("导出文件名不合法")
            root = self.export_dir()
            target = root / filename
        elif category in ("backup", "safety"):
            target = self._resolve_named_db(filename, category)
            root = target.parent
        else:
            raise ValidationError("category 参数不合法")
        if not target.is_file() or not is_within(str(target), str(root)):
            raise NotFoundError("文件不存在或不在允许定位的目录内")
        import subprocess

        subprocess.Popen(
            ["explorer.exe", "/select,", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        return {"ok": True, "message": "已在资源管理器中定位（若窗口未置顶请查看任务栏）"}

    # ---------------- 预览恢复与安全恢复 ----------------

    def preview_restore(self, name: str) -> dict[str, Any]:
        p = self._resolve_named_db(name, "backup")
        issues: list[str] = []
        user_version = 0
        integrity_ok = False
        tables_ok = False
        source_count = image_count = location_count = 0
        try:
            conn = self._open_readonly(p)
            try:
                ic = conn.execute("PRAGMA integrity_check").fetchone()
                integrity_ok = bool(ic and str(ic[0]) == "ok")
                user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                tables = {
                    str(r[0])
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                required = {"source", "image", "file_location", "setting", "game"}
                tables_ok = required.issubset(tables)
                source_count = int(conn.execute("SELECT COUNT(*) FROM source").fetchone()[0])
                image_count = int(conn.execute("SELECT COUNT(*) FROM image").fetchone()[0])
                location_count = int(conn.execute("SELECT COUNT(*) FROM file_location").fetchone()[0])
            finally:
                conn.close()
        except sqlite3.Error as e:
            issues.append(f"文件不是可读取的有效 SQLite 数据库（{type(e).__name__}）")

        if not integrity_ok and not issues:
            issues.append("SQLite integrity_check 未通过，备份文件可能已损坏")
        if not tables_ok:
            issues.append("缺少图库核心数据表（source/image/file_location/setting/game）")
        if user_version <= 0:
            issues.append("备份文件缺少有效的数据库版本号")
        elif user_version > SCHEMA_VERSION:
            issues.append(
                f"备份数据库版本 v{user_version} 高于当前程序支持的 v{SCHEMA_VERSION}，请先升级图迹再恢复"
            )

        return {
            "name": p.name,
            "size_bytes": int(p.stat().st_size),
            "user_version": user_version,
            "current_schema_version": SCHEMA_VERSION,
            "compatible": integrity_ok and tables_ok and (1 <= user_version <= SCHEMA_VERSION),
            "issues": issues,
            "source_count": source_count,
            "image_count": image_count,
            "location_count": location_count,
            "note": "恢复只替换图库数据库（来源配置、索引、收藏、别名与设置），不会复制、覆盖或删除任何原始截图文件。恢复后若某些原图不在磁盘或已移动，会按现有离线/缺失规则显示。",
        }

    def restore_backup(self, name: str) -> dict[str, Any]:
        pv = self.preview_restore(name)
        if not pv["compatible"]:
            raise AppError(
                "BACKUP_INCOMPATIBLE",
                "备份未通过恢复预检：" + "；".join(pv["issues"]),
                status=400,
            )

        # 先请求取消正在跑的扫描并短暂等待其退出，减少锁等待
        try:
            for t in self.tasks.list_active():
                if str(t["kind"]).startswith("scan"):
                    self.tasks.request_cancel(str(t["task_id"]))
            self.scanner.wait_idle(15.0)
        except Exception:
            pass

        # 1) 强制为当前库做安全备份（放 safety 子目录，永不参与轮换）
        safety_entry = self.create_backup(kind="safety")
        safety_path = Path(safety_entry["path"])

        # 2) 临时目录内复制备份 → 升级到当前 schema → 完整性/外键检查（全程不碰当前 app.db）
        work_dir = Path(tempfile.mkdtemp(prefix="restore_work_", dir=str(self.paths.data_dir)))
        incoming = work_dir / "incoming.db"
        try:
            shutil.copy2(str(self._resolve_named_db(name, "backup")), str(incoming))
            mig_db = Database(incoming)
            mig_db.initialize()
            mc = sqlite3.connect(str(incoming), timeout=20.0)
            try:
                if str(mc.execute("PRAGMA integrity_check").fetchone()[0]) != "ok":
                    raise RuntimeError("migrated backup integrity_check failed")
                if len(mc.execute("PRAGMA foreign_key_check").fetchall()) != 0:
                    raise RuntimeError("migrated backup foreign_key_check failed")
            finally:
                mc.close()

            # 3) 持扫描互斥锁在线写回当前库，并即时做外键与完整性校验；任何异常自动从安全备份回滚
            with self.scanner._work_lock:
                try:
                    src_conn = sqlite3.connect(str(incoming), timeout=30.0)
                    dst_conn = sqlite3.connect(str(self.db.path), timeout=30.0)
                    try:
                        src_conn.backup(dst_conn)
                    finally:
                        src_conn.close()
                        dst_conn.close()
                    vc = sqlite3.connect(str(self.db.path), timeout=20.0)
                    try:
                        if str(vc.execute("PRAGMA integrity_check").fetchone()[0]) != "ok":
                            raise RuntimeError("post-restore integrity_check failed")
                        if len(vc.execute("PRAGMA foreign_key_check").fetchall()) != 0:
                            raise RuntimeError("post-restore foreign_key_check failed")
                        after_ver = int(vc.execute("PRAGMA user_version").fetchone()[0])
                        if after_ver != SCHEMA_VERSION:
                            raise RuntimeError(f"post-restore version mismatch {after_ver}")
                    finally:
                        vc.close()
                except Exception as restore_err:
                    # 自动回滚到恢复前安全备份
                    s_conn = sqlite3.connect(str(safety_path), timeout=30.0)
                    r_conn = sqlite3.connect(str(self.db.path), timeout=30.0)
                    try:
                        s_conn.backup(r_conn)
                    except Exception as rb_err:
                        raise AppError(
                            "RESTORE_ROLLBACK_FAILED",
                            f"严重告警：恢复写入失败且自动回滚异常（{type(rb_err).__name__}）。恢复前安全备份已保留在 {safety_path}，请勿清空该目录并立即联系支持处理。",
                            status=500,
                        ) from restore_err
                    finally:
                        s_conn.close()
                        r_conn.close()
                    raise AppError(
                        "RESTORE_FAILED_ROLLED_BACK",
                        f"恢复写入未通过完整性校验（{type(restore_err).__name__}），已自动回滚到恢复前数据库状态，当前数据未丢失。",
                        status=500,
                    ) from restore_err
        except AppError:
            raise
        except Exception as e:
            raise AppError(
                "RESTORE_PREPARE_FAILED",
                f"备份副本升级或预检查未通过（{type(e).__name__}），当前数据库尚未被改动，请换一个有效备份。",
                status=400,
            ) from e
        finally:
            shutil.rmtree(str(work_dir), ignore_errors=True)

        return {
            "restored": True,
            "safety_backup_name": safety_path.name,
            "safety_backup_path": str(safety_path),
            "location_count_after": int(pv["location_count"]),
            "schema_version": SCHEMA_VERSION,
            "message": "已从备份恢复图库数据库；恢复前的当前库已自动保存在安全备份中，磁盘原始截图全程未动。",
        }

    # ---------------- 后台重建缩略图任务 ----------------

    def start_rebuild_thumbs(self) -> dict[str, Any]:
        with self._rebuild_lock:
            if (
                self._rebuild_thread is not None
                and self._rebuild_thread.is_alive()
                and self._rebuild_tid is not None
            ):
                return {"task_id": self._rebuild_tid, "already_running": True}
            tid = self.tasks.create("rebuild_thumbs")
            self._rebuild_tid = tid
            self._rebuild_thread = threading.Thread(
                target=self._run_rebuild_thumbs, args=(tid,), name="tuji-rebuild-thumbs", daemon=True
            )
            self._rebuild_thread.start()
            return {"task_id": tid, "already_running": False}

    def stop(self) -> None:
        t = self._rebuild_thread
        if t is not None and t.is_alive() and self._rebuild_tid:
            try:
                self.tasks.request_cancel(self._rebuild_tid)
            except Exception:
                pass
            t.join(timeout=4.0)

    def _run_rebuild_thumbs(self, tid: str) -> None:
        self.tasks.mark_running(tid)
        try:
            with self.db.connect() as conn:
                rows = [
                    (str(r["abs_path"]), int(r["mtime_ns"]))
                    for r in conn.execute(
                        "SELECT fl.abs_path, fl.mtime_ns FROM file_location fl JOIN image im ON im.id=fl.image_id "
                        "WHERE fl.online=1 AND im.status='active'"
                    ).fetchall()
                ]
            total = len(rows)
            # 按用户批准选项：先清理旧缩略图缓存再逐张预生成（只动缓存文件，绝不动原图）
            freed = self.thumbs.clear_cache()
            self.tasks.update_counters(tid, freed_bytes=freed, failed=0)
            self.tasks.report(tid, 0, total, f"已清空旧缩略图缓存，正在逐张重建（0/{total}）…")

            ok_count = 0
            fail_count = 0
            for i, (p, mtime_ns) in enumerate(rows, start=1):
                if self.tasks.should_cancel(tid):
                    self.thumbs.enforce_budget()
                    self.tasks.finish(
                        tid, "cancelled", f"缩略图重建已取消（已重建 {ok_count} 张，原图未受影响）"
                    )
                    return
                try:
                    if os.path.isfile(p):
                        self.thumbs.get_or_create(p, mtime_ns, 256)
                        ok_count += 1
                    else:
                        fail_count += 1
                except Exception:
                    fail_count += 1
                if i % 4 == 0 or i == total:
                    self.tasks.update_counters(tid, failed=fail_count)
                    self.tasks.report(tid, i, total, f"正在重建缩略图（{i}/{total}）…")
            self.thumbs.enforce_budget()
            self.tasks.finish(
                tid,
                "done",
                f"缩略图重建完成：成功 {ok_count} 张"
                + (f"，跳过/失败 {fail_count} 张" if fail_count else "")
                + "，原图未动",
            )
        except Exception as e:
            self.logger.exception("重建缩略图异常：%s", type(e).__name__)
            self.tasks.finish(tid, "failed", f"缩略图重建未完成：{type(e).__name__}（原图未受影响）")
