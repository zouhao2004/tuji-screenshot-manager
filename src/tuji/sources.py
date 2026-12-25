"""来源目录管理、路径规范化与递归遍历安全规则（DEC-027）。"""

import os
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .db import Database
from .errors import AppError, NotFoundError, StorageError, ValidationError
from .steam import LAYOUT_LABELS, classify_steam_layout

SUPPORTED_EXTS = {".png", ".jpg", ".jpeg"}
_VALID_KINDS = {"snipaste", "steam"}
REPARSE_POINT_ATTR = 0x400


def norm_abs(path_str: str) -> str:
    cleaned = path_str.strip().strip('"').strip("'")
    if not cleaned:
        raise ValidationError("目录路径不能为空", code="SOURCE_PATH_EMPTY")
    p = Path(cleaned)
    if not p.is_absolute():
        raise ValidationError(
            "请输入包含盘符的绝对目录路径（例如 D:/Screenshots）", code="SOURCE_PATH_NOT_ABSOLUTE"
        )
    return os.path.normpath(str(p.resolve()))


def real_path(path_str: str) -> str:
    return os.path.normpath(os.path.realpath(path_str))


def is_within(child_path: str, root_realpath: str) -> bool:
    try:
        c = os.path.normcase(real_path(child_path))
        r = os.path.normcase(root_realpath)
        return os.path.commonpath([c, r]) == r
    except ValueError:
        return False


def roots_overlap(real_a: str, real_b: str) -> str:
    """返回 'same' | 'nested' | '' 表示两个来源根是否相同或存在父子嵌套。"""
    a = os.path.normcase(os.path.normpath(real_a))
    b = os.path.normcase(os.path.normpath(real_b))
    if a == b:
        return "same"
    try:
        if os.path.commonpath([a, b]) in {a, b}:
            return "nested"
    except ValueError:
        pass
    return ""


@dataclass
class WalkStats:
    yielded: int = 0
    hidden_skipped: int = 0
    link_skipped: int = 0
    permission_errors: int = 0
    non_image_files: int = 0


class SourceService:
    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    def _row_to_dict(row: Any) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "kind": str(row["kind"]),
            "root_path": str(row["root_path"]),
            "label": str(row["label"]),
            "enabled": bool(row["enabled"]),
            "watch_enabled": bool(row["watch_enabled"]),
            "status": str(row["status"]),
            "last_error": row["last_error"],
            "last_scan_at": row["last_scan_at"],
            "created_at": int(row["created_at"]),
            "steam_appid": row["steam_appid"] if "steam_appid" in row.keys() else None,
            "custom_game_name": row["custom_game_name"] if "custom_game_name" in row.keys() else None,
            "detected_layout": str(row["detected_layout"] or "") if "detected_layout" in row.keys() else "",
            "detected_label": LAYOUT_LABELS.get(
                str(row["detected_layout"] or "") if "detected_layout" in row.keys() else "",
                LAYOUT_LABELS["snipaste_folder"]
                if str(row["kind"]) == "snipaste"
                else LAYOUT_LABELS["steam_custom"],
            ),
        }

    def get(self, source_id: int) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM source WHERE id=?", (source_id,)).fetchone()
        if row is None:
            raise NotFoundError("来源目录不存在")
        return self._row_to_dict(row)

    def list_all(self, watching_map: dict[int, bool] | None = None) -> list[dict[str, Any]]:
        watching_map = watching_map or {}
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM source ORDER BY id").fetchall()
            agg = {
                int(r["source_id"]): (int(r["n"]), int(r["bytes"] or 0), int(r["accts"]))
                for r in conn.execute(
                    "SELECT fl.source_id, COUNT(*) AS n, SUM(fl.file_size) AS bytes, "
                    "COUNT(DISTINCT fl.steam_account_id) AS accts FROM file_location fl "
                    "JOIN image im ON im.id=fl.image_id "
                    "WHERE fl.online=1 AND im.status='active' GROUP BY fl.source_id"
                ).fetchall()
            }
            counts = {sid: v[0] for sid, v in agg.items()}
        out = []
        for r in rows:
            d = self._row_to_dict(r)
            sid = d["id"]
            d["image_count"] = counts.get(sid, 0)
            _, size_bytes, accts = agg.get(sid, (0, 0, 0))
            d["image_bytes"] = size_bytes
            d["steam_account_count"] = accts
            d["watching"] = (
                bool(watching_map.get(sid, False))
                and d["enabled"]
                and d["watch_enabled"]
                and d["status"] == "ok"
            )
            out.append(d)
        return out

    def add_source(self, kind: str, root_path: str, label: str | None = None) -> dict[str, Any]:
        if kind not in _VALID_KINDS:
            raise ValidationError("来源类型必须是 snipaste 或 steam", code="INVALID_SOURCE_KIND")
        norm = norm_abs(root_path)
        rp = real_path(norm)
        p = Path(rp)
        if not p.exists():
            raise AppError("SOURCE_MISSING", "所选目录不存在，请确认路径正确", status=400)
        if not p.is_dir():
            raise AppError("SOURCE_NOT_DIRECTORY", "所选路径不是文件夹，请选择存放截图的目录", status=400)
        try:
            with os.scandir(rp):
                pass
        except PermissionError as e:
            raise AppError("SOURCE_DENIED", "没有该文件夹的读取权限，请更换目录或检查权限", status=400) from e
        except OSError as e:
            raise AppError("SOURCE_UNREADABLE", "文件夹暂时无法访问（可能磁盘未连接）", status=400) from e

        with self.db.connect() as conn:
            rows = conn.execute("SELECT root_path, label FROM source").fetchall()
        for r in rows:
            other_real = real_path(str(r["root_path"]))
            overlap = roots_overlap(rp, other_real)
            if overlap == "same":
                raise ValidationError(
                    f"该目录已在来源列表中（{r['label']}），无需重复添加", code="SOURCE_ALREADY_ADDED"
                )
            if overlap == "nested":
                raise ValidationError(
                    f"该目录与已有来源“{r['label']}”存在父子包含关系，为避免重复索引请只保留其中一层目录",
                    code="SOURCE_OVERLAP",
                )

        now = int(time.time())
        detected_layout = classify_steam_layout(rp)[0] if kind == "steam" else "snipaste_folder"
        clean_label = (label or "").strip()[:80]
        if not clean_label:
            if kind == "steam" and detected_layout == "steam_userdata":
                clean_label = "Steam 游戏截图 (userdata)"
            else:
                clean_label = Path(rp).name or ("Steam 目录" if kind == "steam" else "Snipaste 目录")

        with self.db.connect() as conn:
            cur = conn.execute(
                "INSERT INTO source(kind, root_path, label, enabled, watch_enabled, status, created_at, detected_layout) "
                "VALUES(?, ?, ?, 1, 1, 'ok', ?, ?)",
                (kind, rp, clean_label, now, detected_layout),
            )
            sid = int(cur.lastrowid or 0)
        return self.get(sid)

    def update_source(self, source_id: int, patch: dict[str, Any]) -> dict[str, Any]:
        self.get(source_id)
        if not isinstance(patch, dict) or not patch:
            raise ValidationError("更新内容不能为空")
        fields: list[str] = []
        values: list[Any] = []
        for k, v in patch.items():
            if k == "label":
                if not isinstance(v, str) or not (1 <= len(v.strip()) <= 80):
                    raise ValidationError("来源名称须为 1 到 80 个字符", code="INVALID_SOURCE_LABEL")
                fields.append("label=?")
                values.append(v.strip())
            elif k in {"enabled", "watch_enabled"}:
                if type(v) is not bool:
                    raise ValidationError(f"{k} 必须为 true/false 布尔值")
                fields.append(f"{k}=?")
                values.append(1 if v else 0)
            else:
                raise ValidationError(f"不支持的来源字段：{k}")
        values.append(source_id)
        with self.db.connect() as conn:
            conn.execute(f"UPDATE source SET {', '.join(fields)} WHERE id=?", values)
        return self.get(source_id)

    def remove_source(self, source_id: int) -> dict[str, int]:
        """只删除数据库索引记录，绝不触碰磁盘原图文件。"""
        self.get(source_id)
        try:
            with self.db.connect() as conn:
                rows = conn.execute(
                    "SELECT DISTINCT image_id FROM file_location WHERE source_id=?", (source_id,)
                ).fetchall()
                cand_ids = [int(r["image_id"]) for r in rows]
                conn.execute("DELETE FROM file_location WHERE source_id=?", (source_id,))
                removed_images = 0
                for iid in cand_ids:
                    left = conn.execute(
                        "SELECT COUNT(*) AS n FROM file_location WHERE image_id=?", (iid,)
                    ).fetchone()[0]
                    if left == 0:
                        conn.execute("DELETE FROM image WHERE id=?", (iid,))
                        removed_images += 1
                conn.execute("DELETE FROM source WHERE id=?", (source_id,))
        except StorageError as e:
            raise StorageError("移除来源索引失败，原图文件未做任何改动") from e
        return {"removed": 1, "index_images_removed": removed_images}

    def set_status(self, source_id: int, status: str, last_error: str | None = None) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE source SET status=?, last_error=? WHERE id=?", (status, last_error, source_id)
            )

    def touch_last_scan(self, source_id: int, ts: int | None = None) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE source SET last_scan_at=?, status='ok', last_error=NULL WHERE id=?",
                (ts or int(time.time()), source_id),
            )


def is_hidden_name(name: str) -> bool:
    return name.startswith(".")


def is_reparse_or_link(entry: os.DirEntry[str]) -> bool:
    try:
        st = entry.stat(follow_symlinks=False)
        attrs = getattr(st, "st_file_attributes", 0)
        return bool(entry.is_symlink() or (attrs & REPARSE_POINT_ATTR))
    except OSError:
        return False


def iter_source_images(root_realpath: str, stats: WalkStats) -> Iterator[tuple[str, os.stat_result]]:
    """迭代来源根下的 PNG/JPG/JPEG 文件；跳过隐藏目录、thumbnails 子目录与越界/循环联接。"""
    root_r = real_path(root_realpath)
    visited: set[str] = set()
    stack = [root_r]
    while stack:
        current = stack.pop()
        cr = real_path(current)
        key = os.path.normcase(cr)
        if key in visited:
            continue
        if not is_within(cr, root_r):
            stats.link_skipped += 1
            continue
        visited.add(key)
        try:
            entries = list(os.scandir(current))
        except PermissionError:
            stats.permission_errors += 1
            continue
        except OSError:
            raise  # 根目录读取异常交由上层标记离线，不静默跳过

        for entry in entries:
            name = entry.name
            if is_hidden_name(name):
                stats.hidden_skipped += 1
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if name.lower() == "thumbnails":
                        stats.hidden_skipped += 1
                        continue
                    if is_reparse_or_link(entry):
                        target_r = real_path(entry.path)
                        if not is_within(target_r, root_r) or os.path.normcase(target_r) in visited:
                            stats.link_skipped += 1
                            continue
                        stack.append(target_r)
                    else:
                        stack.append(entry.path)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
            except PermissionError:
                stats.permission_errors += 1
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext not in SUPPORTED_EXTS:
                stats.non_image_files += 1
                continue
            try:
                st = entry.stat(follow_symlinks=True)
            except OSError:
                stats.permission_errors += 1
                continue
            stats.yielded += 1
            yield entry.path, st


def is_allowed_source_media_file(abs_path: str, root_real: str) -> bool:
    """供监听与扫描统一判断：是否在授权根内、非排除目录（thumbnails/隐藏目录）、白名单扩展名。"""
    if not is_within(abs_path, root_real):
        return False
    ext = os.path.splitext(abs_path)[1].lower()
    if ext not in SUPPORTED_EXTS:
        return False
    try:
        rel = os.path.relpath(abs_path, root_real)
    except ValueError:
        return False
    parts = rel.split(os.sep)
    for seg in parts[:-1]:
        if seg.lower() == "thumbnails" or seg.startswith("."):
            return False
    return True


def scan_walk_roots_for_source(source: dict[str, Any], root_real: str) -> list[str]:
    """按已识别布局收窄实际遍历起点，防止 Steam 安装根把游戏库素材图当截图索引。"""
    if source.get("kind") == "steam" and source.get("detected_layout") == "steam_root":
        ud = real_path(os.path.join(root_real, "userdata"))
        return [ud] if Path(ud).is_dir() and is_within(ud, root_real) else []
    return [root_real]
