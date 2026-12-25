"""P11 关于、依赖许可、发布说明摘要与脱敏诊断信息（DEC-037）。

许可信息从当前环境 `importlib.metadata` 真实读取，不手工编造；诊断摘要默认抹除用户主目录前缀。
"""

import os
import platform
from importlib import metadata
from typing import Any

from .db import SCHEMA_VERSION

RELEASE_NOTES_SUMMARY = """图迹（Tuji）0.2.0 本地交付版里程碑摘要（SemVer 版本规则）：

· 工程与安全底座（P04–P05）：Windows 独立窗口 / 本地回环 HTTP 服务（仅 127.0.0.1、令牌与 Cookie 鉴权、严格 CSP），便携数据目录、SQLite WAL 版本迁移与升级前自动备份；手动来源目录管理（重复/父子重叠拒绝）、增量扫描、损坏隔离、实时监听、256px/1024px 缩略图缓存与 LRU 预算。
· 来源识别（P06）：Steam 安装根/userdata/账号/AppID 布局识别（只扫 userdata 防误收游戏素材）、候选目录只读发现、appmanifest 离线游戏名与自定义别名、本地 librarycache 封面（零联网）。
· 浏览与查找（P07 / P09）：游戏库→游戏详情、独立 Snipaste 时间线、单图收藏与收藏页；双密度网格、缩略图滑块记忆、游标分页与锚点保持；关键词（文件名/游戏名/别名/AppID）与日期范围简单搜索。
· 沉浸式查看器与安全删除（P08）：原图流缩放平移、双击 Fit/100%、跨页翻图、自动隐藏工具栏、信息侧栏；确认后单张移入 Windows 回收站（路径 ≥240、>500MB 等拦截与回收站差集核验，绝不永久删除）。
· 完全重复与空间整理（P10）：SHA-256 + 逐字节完全重复分组、硬链接别名区分与同步缩放、勾选确认逐项入回收站、空间/容量统计、离线来源与文件缺失区分及预览确认重关联。
· 设置中心（P11）：日常/高级分组设置、后台重建缩略图、元数据导出、数据库在线备份与安全恢复。
· 体验精修与本地交付（P12 / P14 / P15）：普通视觉与键盘可达精修、全流程生命周期验收与绿色 zip 本地交付（P13 性能专项按用户指令跳过）。
· 0.2.0 增量（DEC-041）：右键菜单与大图查看器新增「复制图片」像素位图到剪贴板（支持直接粘贴进微信等聊天框，查看器内亦支持 Ctrl+C）。

未纳入当前获批范围的条目（相册、标签、感知相似检测等）不在本列表中冒充已完成。"""

_PROD_PACKAGES = ["pywebview", "Pillow", "watchdog", "Send2Trash", "pywin32"]
_BUILD_PACKAGES = ["PyInstaller"]


def _mask_path(path_str: str) -> str:
    home = os.path.normcase(os.path.expanduser("~"))
    p = os.path.normcase(str(path_str))
    if home and p.startswith(home):
        return "<USER_HOME>" + str(path_str)[len(home) :]
    return str(path_str)


def get_about_info() -> dict[str, Any]:
    try:
        ver = metadata.version("tuji")
    except metadata.PackageNotFoundError:
        ver = "0.1.0.dev0"

    def read_pkgs(names: list[str]) -> list[dict[str, str]]:
        out = []
        for name in names:
            try:
                md = metadata.metadata(name)
                lic = str(md.get("License-Expression") or md.get("License") or "").strip()
                if len(lic) > 90:
                    lic = lic[:90] + "…"
                if not lic:
                    lic = "详见包内官方许可文本"
                out.append({"name": name, "version": str(md.get("Version") or ""), "license": lic})
            except metadata.PackageNotFoundError:
                continue
        return out

    return {
        "app_name": "图迹 (Tuji)",
        "app_version": ver,
        "schema_version": SCHEMA_VERSION,
        "python_version": platform.python_version(),
        "os_info": platform.platform(terse=True),
        "network_policy": "仅绑定本机回环地址 127.0.0.1 随机端口，使用会话令牌鉴权；完全离线、零遥测，不向外部上传截图、路径或元数据。",
        "privacy_policy": "默认只索引你在界面手动添加的目录；原图不移动、不改名，唯一删除是确认后移入系统回收站（长路径等风险文件直接拦截）。本地日志保存在数据目录 logs/ 下并做令牌与用户目录名脱敏，按大小滚动保留，不无限增长。",
        "settings_policy": "所有设置保存在本地 SQLite 数据库 setting 表中，写入前统一类型与范围校验；非法历史残留值读取时自动回退默认值，绝不阻断启动。",
        "prod_packages": read_pkgs(_PROD_PACKAGES),
        "build_packages": read_pkgs(_BUILD_PACKAGES),
        "release_notes": RELEASE_NOTES_SUMMARY,
        "shortcuts_note": "当前版本提供只读快捷键速查，暂不支持自定义改键（避免快捷键冲突与未授权行为变更）。",
    }


def build_diagnostics(db: Any, paths: Any, thumbs: Any, tasks: Any) -> dict[str, Any]:
    from datetime import datetime

    with db.connect() as conn:
        src_n = int(conn.execute("SELECT COUNT(*) FROM source").fetchone()[0])
        off_n = int(conn.execute("SELECT COUNT(*) FROM source WHERE status != 'ok'").fetchone()[0])
        loc_n = int(
            conn.execute(
                "SELECT COUNT(*) FROM file_location fl JOIN image im ON im.id=fl.image_id WHERE im.status='active'"
            ).fetchone()[0]
        )
        fav_n = int(
            conn.execute("SELECT COUNT(*) FROM image WHERE is_favorite=1 AND status='active'").fetchone()[0]
        )
    db_file = paths.db_path
    db_bytes = db_file.stat().st_size if db_file.exists() else 0
    active_tasks = tasks.list_active()
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "privacy_masking": "用户主目录路径已替换为 <USER_HOME>，不包含任何截图文件内容或完整来源列表。",
        "app": {
            "python_version": platform.python_version(),
            "os_info": platform.platform(terse=True),
            "pid": os.getpid(),
            "schema_version": SCHEMA_VERSION,
        },
        "data_dir_mode": str(getattr(paths, "data_dir_mode", "")),
        "paths_masked": {
            "data_dir": "<DATA_DIR>",
            "cache_dir": "<DATA_DIR>/cache",
            "log_dir": "<DATA_DIR>/logs",
        },
        "counts": {
            "sources_total": src_n,
            "sources_offline": off_n,
            "indexed_locations_active": loc_n,
            "favorites": fav_n,
            "active_tasks": len(active_tasks),
        },
        "storage_bytes": {
            "db_main_bytes": int(db_bytes),
            "thumb_cache_bytes": int(thumbs.cache_bytes() if thumbs else 0),
        },
    }
