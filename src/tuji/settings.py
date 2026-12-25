"""应用设置仓储：校验、持久化与默认恢复（P11 DEC-037 扩充）。"""

import json
import os
import time
from typing import Any

from .db import Database
from .errors import StorageError, ValidationError

DEFAULT_SETTINGS: dict[str, Any] = {
    "theme_choice": "light",  # DEC-020 默认浅色优先
    "view_mode": "immersive",
    "reduce_motion": False,
    "cache_limit_mb": 1024,  # DEC-027 缩略图缓存默认 1 GB
    "thumb_size_px": 220,  # DEC-031 网格缩略图最小宽度（像素）
    "default_view": "games",  # DEC-037 下次启动默认首页
    "startup_sync_enabled": True,  # DEC-037 启动自动增量同步（下次启动生效）
    "viewer_autohide_sec": 3,  # DEC-037 查看器工具栏自动隐藏秒数（0=不自动隐藏）
    "backup_dir": "",  # DEC-037 空串代表默认 <data_dir>/backups
    "backup_keep_count": 5,  # DEC-037 常规备份自动保留份数
}

_ALLOWED_THEMES = {"light", "dark", "system"}
_ALLOWED_VIEWS = {"immersive", "compact"}
_ALLOWED_DEFAULT_VIEWS = {"games", "timeline", "favorites"}


class SettingsService:
    def __init__(self, db: Database) -> None:
        self.db = db

    def get_all(self) -> dict[str, Any]:
        merged = dict(DEFAULT_SETTINGS)
        try:
            with self.db.connect() as conn:
                rows = conn.execute("SELECT key, value_json FROM setting").fetchall()
        except StorageError as e:
            raise StorageError("读取本地设置失败，请检查数据目录状态", code="STORAGE_READ_FAILED") from e
        for row in rows:
            key = str(row["key"])
            if key in DEFAULT_SETTINGS:
                try:
                    val = json.loads(str(row["value_json"]))
                except ValueError:
                    continue
                try:
                    self._validate_value(key, val)
                    merged[key] = val
                except ValidationError:
                    # 忽略非法历史残留值，回退该项默认设置
                    continue
        return merged

    def _validate_value(self, key: str, value: Any) -> None:
        if key == "theme_choice":
            if not isinstance(value, str) or value not in _ALLOWED_THEMES:
                raise ValidationError("主题选项必须是 light、dark 或 system", code="INVALID_SETTING")
        elif key == "view_mode":
            if not isinstance(value, str) or value not in _ALLOWED_VIEWS:
                raise ValidationError("网格密度选项必须是 immersive 或 compact", code="INVALID_SETTING")
        elif key == "reduce_motion":
            if type(value) is not bool:
                raise ValidationError("减少动态效果必须是布尔值 true/false", code="INVALID_SETTING")
        elif key == "cache_limit_mb":
            if type(value) is not int or not (256 <= value <= 20480):
                raise ValidationError(
                    "缩略图缓存上限必须是 256 到 20480 之间的整数（MB）", code="INVALID_SETTING"
                )
        elif key == "thumb_size_px":
            if type(value) is not int or not (140 <= value <= 360):
                raise ValidationError(
                    "缩略图宽度必须是 140 到 360 之间的整数（像素）", code="INVALID_SETTING"
                )
        elif key == "default_view":
            if not isinstance(value, str) or value not in _ALLOWED_DEFAULT_VIEWS:
                raise ValidationError("默认启动页必须是 games、timeline 或 favorites", code="INVALID_SETTING")
        elif key == "startup_sync_enabled":
            if type(value) is not bool:
                raise ValidationError("启动自动增量同步必须是布尔值 true/false", code="INVALID_SETTING")
        elif key == "viewer_autohide_sec":
            if type(value) is not int or value not in (0, 3, 5):
                raise ValidationError(
                    "查看器自动隐藏秒数只支持 0（不自动隐藏）、3 或 5", code="INVALID_SETTING"
                )
        elif key == "backup_dir":
            if not isinstance(value, str) or len(value) > 240:
                raise ValidationError("备份目录路径长度不能超过 240 字符", code="INVALID_SETTING")
            v = value.strip()
            if v:
                if not os.path.isabs(v) or v.startswith("\\\\"):
                    raise ValidationError(
                        "备份目录必须是本机绝对路径（不支持相对路径或网络共享路径）", code="INVALID_SETTING"
                    )
        elif key == "backup_keep_count":
            if type(value) is not int or value not in (3, 5, 10):
                raise ValidationError("备份保留份数只支持 3、5 或 10", code="INVALID_SETTING")
        else:
            raise ValidationError(f"不支持的设置项：{key}", code="UNKNOWN_SETTING")

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict) or not patch:
            raise ValidationError("设置更新内容必须是非空 JSON 对象")
        for key, value in patch.items():
            self._validate_value(key, value)

        now = int(time.time())
        try:
            with self.db.connect() as conn:
                for key, value in patch.items():
                    conn.execute(
                        "INSERT INTO setting(key, value_json, updated_at) VALUES(?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                        (key, json.dumps(value, ensure_ascii=False), now),
                    )
        except StorageError as e:
            raise StorageError() from e
        return self.get_all()

    def reset(self) -> dict[str, Any]:
        return self.update(dict(DEFAULT_SETTINGS))
