"""原图安全回收站删除守卫与受控系统集成（ADR-002 / DEC-006 / DEC-033）。

安全红线（全模块适用）：
- 绝不永久删除用户文件；不调用 os.remove / os.unlink / rmtree / 任何强制清空回收站接口。
- 回收站不可用、路径长度 >=240 字符、单文件 >500MB、快照变化、越出授权根，一律停止删除。
- send2trash 返回成功但未经回收站条目差集核验，绝不报告“已安全移入回收站”。
"""

import os
import secrets
import subprocess
import threading
import time
from typing import Any, Protocol

from send2trash import send2trash

from .db import Database
from .errors import AppError, NotFoundError
from .sources import is_within, real_path

MAX_SAFE_PATH_LEN = 240
MAX_TRASH_FILE_BYTES = 500 * 1024 * 1024  # 500 MB 保守上限，防超出回收站配额绕过
TOKEN_TTL_SECONDS = 120
_DELETE_VERB_HINT = "请前往系统资源管理器手动处理（图迹不会在应用内强制永久删除）。"


class RecycleBinReader(Protocol):
    def paths(self) -> set[str]: ...

    def new_entries_orig_full(self, before_paths: set[str]) -> list[str]: ...


class ShellRecycleBinReader:
    """系统回收站只读快照与差集核验。

    性能与准确性设计（P08 打包实测修正 BUG-009）：
    - 大回收站（如 1 万条目）用 Shell COM 遍历 `it.Path` 首次需 13–16s，会导致预检超时与严重卡顿；
      改为只读列举各可访问 SID 目录下的 `$R` 数据文件快照（约 20–30ms）做差集。
    - 差集新增的 `$R` 文件通常仅 1 个，直接只读解析其对应 `$I` 元数据头中的原始完整路径（UTF-16LE，
      支持超长路径与真实扩展名，不受资源管理器隐藏扩展名影响）；仅当个别 `$I` 解析失败时才回退 Shell COM。
    - 全程只读，绝不修改或清空回收站任何文件。
    """

    def _recycle_root(self) -> str:
        drive = (
            os.environ.get("SystemDrive")
            or os.path.splitdrive(os.environ.get("SystemRoot", r"C:\Windows"))[0]
        )
        return os.path.join(drive + "\\", "$Recycle.Bin")

    def paths(self) -> set[str]:
        root = self._recycle_root()
        # 根目录不可列举说明回收站不可访问，抛 OSError 交由 preflight 拦截
        subdirs = os.listdir(root)
        out: set[str] = set()
        for sub in subdirs:
            sp = os.path.join(root, sub)
            if not os.path.isdir(sp):
                continue
            try:
                names = os.listdir(sp)
            except OSError:
                # 其它用户 SID 目录无权限属正常情况，跳过
                continue
            for n in names:
                if n.startswith("$R"):
                    out.add(os.path.normcase(os.path.normpath(os.path.join(sp, n))))
        return out

    @staticmethod
    def _parse_i_original_path(r_file: str) -> str | None:
        import struct

        base = os.path.basename(r_file)
        ip = os.path.join(os.path.dirname(r_file), "$I" + base[2:])
        with open(ip, "rb") as f:
            b = f.read(64 * 1024)
        if len(b) < 28:
            return None
        ver = struct.unpack_from("<Q", b, 0)[0]
        if ver == 2:
            plen = struct.unpack_from("<I", b, 24)[0]
            if plen <= 0 or plen > 32768 or len(b) < 28 + plen * 2:
                return None
            raw = b[28 : 28 + plen * 2].decode("utf-16-le")
        elif ver == 1 and len(b) >= 24:
            raw = b[24:].decode("utf-16-le", errors="strict")
        else:
            return None
        path = raw.split("\x00", 1)[0]
        if not path or (not os.path.splitdrive(path)[0] and not path.startswith("\\\\")):
            return None
        return os.path.normpath(path)

    def new_entries_orig_full(self, before_paths: set[str]) -> list[str]:
        before_norm = {os.path.normcase(os.path.normpath(p)) for p in before_paths}
        after = self.paths()
        new_r = sorted(p for p in after if p not in before_norm)
        found: list[str] = []
        pending = list(new_r)
        for _attempt in range(6):
            if not pending:
                break
            still: list[str] = []
            for rp in pending:
                try:
                    orig = self._parse_i_original_path(rp)
                except Exception:
                    orig = None
                if orig:
                    if orig not in found:
                        found.append(orig)
                else:
                    still.append(rp)
            pending = still
            if pending:
                time.sleep(0.08)
        unresolved = bool(pending)

        # 兜底：仅当有新条目但 $I 元数据未能解析时，才用 Shell COM 解析一次（慢路径极少触发）
        if unresolved:
            import pythoncom

            pythoncom.CoInitialize()
            try:
                import win32com.client

                shell = win32com.client.Dispatch("Shell.Application")
                ns = shell.Namespace(0xA)
                if ns is not None:
                    new_r_set = set(new_r)
                    for it in ns.Items():
                        try:
                            p = os.path.normcase(os.path.normpath(str(it.Path)))
                            if p not in new_r_set:
                                continue
                            orig_dir = str(ns.GetDetailsOf(it, 1) or "") or str(
                                it.ExtendedProperty("System.Recycle.DeletedFrom") or ""
                            )
                            name = str(ns.GetDetailsOf(it, 0) or "")
                            if orig_dir and name:
                                cand = os.path.normpath(os.path.join(orig_dir, name))
                                if cand not in found:
                                    found.append(cand)
                        except Exception:
                            continue
            finally:
                pythoncom.CoUninitialize()
        return found


def _default_send(path_str: str) -> None:
    send2trash(path_str)


def get_location_context(db: Database, location_id: int) -> dict[str, Any] | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT fl.id AS location_id, fl.image_id, fl.abs_path, fl.file_size, fl.online, "
            "im.status AS image_status, im.width, im.height, im.format, im.sort_time, im.time_source, "
            "im.ctime, im.is_favorite, im.game_id, s.id AS source_id, s.label AS source_label, "
            "s.kind AS source_kind, s.root_path, s.status AS source_status, "
            "g.appid AS game_appid, g.resolved_name AS game_resolved_name, g.custom_alias AS game_custom_alias "
            "FROM file_location fl "
            "JOIN image im ON im.id=fl.image_id JOIN source s ON s.id=fl.source_id "
            "LEFT JOIN game g ON g.id=im.game_id WHERE fl.id=?",
            (location_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def resolve_safe_owned_path(db: Database, location_id: int) -> str:
    """仅按受控 location_id 解析路径并确认仍在授权来源根内、文件真实存在。"""
    row = get_location_context(db, location_id)
    if row is None or str(row["image_status"]) != "active":
        raise NotFoundError("该图片索引不存在或已移除")
    abs_path = str(row["abs_path"])
    root_real = real_path(str(row["root_path"]))
    if not is_within(abs_path, root_real):
        raise AppError("PATH_OUT_OF_SOURCE", "文件路径超出已授权来源目录范围，已拒绝操作", status=403)
    if abs_path.startswith("\\\\"):
        raise AppError(
            "RECYCLE_BIN_UNAVAILABLE", "网络共享路径不支持应用内回收站核验，已停止删除", status=400
        )
    if not os.path.isfile(abs_path):
        raise AppError("FILE_MISSING", "磁盘原文件已被移动或删除，无法执行该操作", status=410)
    return abs_path


class TrashService:
    """单张回收站删除的两阶段预检与确认执行服务（线程安全）。"""

    def __init__(
        self,
        db: Database,
        *,
        sender: Any | None = None,
        bin_reader: RecycleBinReader | None = None,
    ) -> None:
        self.db = db
        self._sender = sender or _default_send
        self._bin_reader: RecycleBinReader = bin_reader or ShellRecycleBinReader()
        self._tokens: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def _cleanup_expired_locked(self) -> None:
        now = time.time()
        for k in [k for k, v in self._tokens.items() if v["expires_at"] < now]:
            self._tokens.pop(k, None)

    def _guard_common(self, row: dict[str, Any]) -> os.stat_result:
        abs_path = str(row["abs_path"])
        root_real = real_path(str(row["root_path"]))
        if not is_within(abs_path, root_real):
            raise AppError("PATH_OUT_OF_SOURCE", "文件不在授权来源目录内，已拒绝删除", status=403)
        # 先长度预检，任何后续文件系统调用都不触发，更绝不调用删除
        if len(abs_path) >= MAX_SAFE_PATH_LEN or len(os.path.normpath(abs_path)) >= MAX_SAFE_PATH_LEN:
            raise AppError(
                "DELETE_BLOCKED_UNSAFE_PATH",
                f"路径长度 {max(len(abs_path), len(os.path.normpath(abs_path)))} 字符过长（安全上限 {MAX_SAFE_PATH_LEN - 1} 字符）：超长路径可能被系统绕过回收站直接永久删除。{_DELETE_VERB_HINT}",
                status=400,
            )
        if abs_path.startswith("\\\\"):
            raise AppError("RECYCLE_BIN_UNAVAILABLE", "网络路径不保证进入本地回收站，已停止删除", status=400)
        if str(row["image_status"]) != "active":
            raise NotFoundError("该图片已被移除索引")
        if not os.path.isfile(abs_path):
            raise AppError("FILE_MISSING", "磁盘原文件已不存在（可能被移动或删除），未执行删除", status=410)
        try:
            st = os.stat(abs_path)
        except OSError as e:
            raise AppError("FILE_UNREADABLE", "无法读取原文件属性，已停止删除", status=400) from e
        if st.st_size <= 0 or st.st_size > MAX_TRASH_FILE_BYTES:
            raise AppError(
                "DELETE_BLOCKED_TOO_LARGE",
                "文件为空或体积超过 500MB 安全上限（可能超出系统回收站配额而被永久删除），"
                + _DELETE_VERB_HINT,
                status=400,
            )
        return st

    def preflight(self, location_id: int) -> dict[str, Any]:
        row = get_location_context(self.db, location_id)
        if row is None or str(row["image_status"]) != "active":
            raise NotFoundError("该图片索引不存在或已移除")
        if int(row["online"]) != 1 or str(row["source_status"]) in {"offline", "missing"}:
            raise AppError("SOURCE_OFFLINE", "来源当前离线或不可用，为保护原图已停止删除", status=503)
        st = self._guard_common(row)

        # 探测系统回收站当前可访问性（只读查询，失败说明回收站不可用，直接拦截）
        try:
            self._bin_reader.paths()
        except Exception as e:
            raise AppError(
                "RECYCLE_BIN_UNAVAILABLE",
                "当前无法访问系统回收站，已停止删除以保护原图。" + _DELETE_VERB_HINT,
                status=503,
            ) from e

        token = secrets.token_urlsafe(24)
        now = time.time()
        with self._lock:
            self._cleanup_expired_locked()
            self._tokens[token] = {
                "location_id": int(location_id),
                "image_id": int(row["image_id"]),
                "abs_path": str(row["abs_path"]),
                "file_size": st.st_size,
                "mtime_ns": st.st_mtime_ns,
                "expires_at": now + TOKEN_TTL_SECONDS,
            }
        game_name = (
            row["game_custom_alias"]
            or row["game_resolved_name"]
            or (f"未知游戏 ({row['game_appid']})" if row["game_appid"] is not None else None)
        )
        return {
            "location_id": int(location_id),
            "title": os.path.basename(str(row["abs_path"])),
            "file_size": st.st_size,
            "source_label": str(row["source_label"]),
            "source_kind": str(row["source_kind"]),
            "game_name": game_name,
            "thumb_url": f"/img/{int(location_id)}/thumb?size=256",
            "delete_token": token,
            "expires_in_seconds": TOKEN_TTL_SECONDS,
            "recycle_bin_checked": True,
        }

    def execute(
        self,
        location_id: int,
        delete_token: Any,
        confirmed: Any,
    ) -> dict[str, Any]:
        if confirmed is not True:
            raise AppError(
                "DELETE_NOT_CONFIRMED", "删除需要明确确认（confirmed=true），已取消执行", status=400
            )
        if not isinstance(delete_token, str) or not delete_token:
            raise AppError("DELETE_TOKEN_INVALID", "缺少有效的删除确认凭证，请重新点击删除", status=400)

        with self._lock:
            self._cleanup_expired_locked()
            rec = self._tokens.pop(delete_token, None)  # 一次性消费，任何结果都不可重放
        if rec is None:
            raise AppError(
                "DELETE_TOKEN_INVALID_OR_EXPIRED",
                "删除确认凭证不存在、已使用或已过期，未执行任何删除，请重新发起",
                status=409,
            )
        if int(rec["location_id"]) != int(location_id):
            raise AppError("DELETE_TOKEN_MISMATCH", "删除确认凭证与目标图片不匹配，已拒绝执行", status=409)

        abs_path = str(rec["abs_path"])
        row = get_location_context(self.db, location_id)
        if row is None or str(row["abs_path"]) != abs_path or str(row["image_status"]) != "active":
            raise AppError("FILE_MISSING", "目标索引已变更或移除，未执行删除", status=410)

        st_now = self._guard_common(row)  # 内含长度/大小/存在性二次拦截
        if st_now.st_size != rec["file_size"] or st_now.st_mtime_ns != rec["mtime_ns"]:
            raise AppError(
                "FILE_CHANGED_SINCE_PREFLIGHT",
                "文件自弹出确认后被外部修改或替换，为避免误删已停止执行；请刷新后重新确认",
                status=409,
            )

        try:
            before_paths = self._bin_reader.paths()
        except Exception as e:
            raise AppError(
                "RECYCLE_BIN_UNAVAILABLE",
                "无法读取系统回收站状态，已停止删除。" + _DELETE_VERB_HINT,
                status=503,
            ) from e

        # 调用唯一删除动作：系统回收站接口（绝无 os.remove / unlink 回退分支）
        send_error: Exception | None = None
        try:
            self._sender(abs_path)
        except Exception as e:
            send_error = e

        origin_still_exists = os.path.exists(abs_path)
        if send_error is not None and origin_still_exists:
            raise AppError(
                "RECYCLE_FAILED",
                f"系统回收站未能接收该文件（{type(send_error).__name__}），原图仍保留在原位置未丢失，已停止操作。",
                status=500,
            )

        # 核验：原位置已消失 + 回收站新增条目的原始路径与目标精确匹配
        verified = False
        if not origin_still_exists:
            try:
                orig_list = self._bin_reader.new_entries_orig_full(before_paths)
                target_norm = os.path.normcase(os.path.normpath(abs_path))
                for orig in orig_list:
                    if os.path.normcase(os.path.normpath(orig)) == target_norm:
                        verified = True
                        break
                    # 兼容资源管理器隐藏已知扩展名显示的细微差异
                    if (
                        os.path.splitext(orig)[1] == ""
                        and os.path.normcase(os.path.normpath(orig + os.path.splitext(abs_path)[1]))
                        == target_norm
                    ):
                        verified = True
                        break
            except Exception:
                verified = False

        if not verified:
            # 无论原文件是否还在，绝不报成功；原位置消失时给最强告警提醒保护回收站
            with self.db.connect() as conn:
                conn.execute("UPDATE file_location SET online=0 WHERE id=?", (location_id,))
            raise AppError(
                "RECYCLE_VERIFY_FAILED",
                "严重告警：未能确认该文件已进入系统回收站（原位置可能已变动）！切勿清空系统回收站，请立即检查系统回收站内容。",
                status=500,
            )

        # 核验通过后才从图库索引移除该位置，并清理无位置引用的孤儿 image 行
        with self.db.connect() as conn:
            iid_row = conn.execute("SELECT image_id FROM file_location WHERE id=?", (location_id,)).fetchone()
            iid = int(iid_row["image_id"]) if iid_row is not None else int(rec["image_id"])
            conn.execute("DELETE FROM file_location WHERE id=?", (location_id,))
            left = conn.execute(
                "SELECT COUNT(*) AS n FROM file_location WHERE image_id=?", (iid,)
            ).fetchone()[0]
            if int(left) == 0:
                conn.execute("DELETE FROM image WHERE id=?", (iid,))
        self._cleanup_expired_locked()
        return {
            "deleted": True,
            "recycle_verified": True,
            "location_id": location_id,
            "message": "已移入 Windows 系统回收站（可在系统回收站中还原）",
        }


# ---------------- 系统集成动作（仅受控 location_id） ----------------


def reveal_in_explorer(db: Database, location_id: int, launcher: Any | None = None) -> dict[str, Any]:
    abs_path = resolve_safe_owned_path(db, location_id)
    popen_fn = launcher or subprocess.Popen
    try:
        # 参数数组无 shell 拼接，防命令注入；/select, 单独成参由 Windows 列表转换正确加引号
        popen_fn(["explorer.exe", "/select,", abs_path])
    except OSError as e:
        raise AppError(
            "EXPLORER_LAUNCH_FAILED",
            f"无法启动资源管理器定位（{type(e).__name__}）。替代步骤：按 Win+E 打开资源管理器，手动粘贴路径所在目录查看：{os.path.dirname(abs_path)}",
            status=500,
        ) from e
    return {"ok": True, "action": "reveal", "message": "已在资源管理器中定位（若窗口未置顶请查看任务栏）"}


def open_with_default_app(db: Database, location_id: int, opener: Any | None = None) -> dict[str, Any]:
    abs_path = resolve_safe_owned_path(db, location_id)
    fn = opener or os.startfile
    try:
        fn(abs_path)
    except OSError as e:
        raise AppError(
            "DEFAULT_APP_OPEN_FAILED",
            f"无法调用默认程序打开（{type(e).__name__}）。替代步骤：在资源管理器中右键该文件选择「打开方式」，或复制路径后手动打开。路径：{abs_path}",
            status=500,
        ) from e
    return {
        "ok": True,
        "action": "open",
        "message": "已请求默认看图程序打开（若未响应请检查系统默认应用关联）",
    }
