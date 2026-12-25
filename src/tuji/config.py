"""路径解析与便携数据目录策略（DEC-016）。"""

import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .errors import StorageError


@dataclass(frozen=True)
class AppPaths:
    data_dir: Path
    cache_dir: Path
    log_dir: Path
    run_dir: Path
    db_path: Path
    data_dir_mode: str  # portable | fallback | custom
    data_dir_notice: str | None


def executable_base_dir() -> Path:
    """打包后取 exe 所在目录；源码运行取项目根目录（src/tuji/config.py 向上两级）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def _can_write_dir(target: Path) -> bool:
    try:
        target.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=target, prefix=".write_probe_", delete=True) as f:
            f.write("ok")
            f.flush()
        return True
    except OSError:
        return False


def resolve_paths(explicit_data_dir: Path | str | None = None) -> AppPaths:
    """按显式参数/环境变量 > 便携 data/ > 回退目录的优先级解析数据目录并检测写权限。"""
    custom = explicit_data_dir or os.environ.get("TUJI_DATA_DIR")
    notice: str | None = None

    if custom:
        base = Path(custom).resolve()
        if not _can_write_dir(base):
            raise StorageError(
                f"指定的数据目录不可写：{base.name}（请检查路径权限或磁盘状态）", code="DATA_DIR_UNWRITABLE"
            )
        mode = "custom"
    else:
        base = executable_base_dir() / "data"
        if _can_write_dir(base):
            mode = "portable"
        else:
            local_app = os.environ.get("LOCALAPPDATA")
            base = (
                Path(local_app).resolve() / "Tuji"
                if local_app
                else (Path.home() / "AppData" / "Local" / "Tuji").resolve()
            )
            if not _can_write_dir(base):
                raise StorageError(
                    "程序目录与系统回退目录均不可写，无法保存本地数据", code="DATA_DIR_UNWRITABLE"
                )
            mode = "fallback"
            notice = "程序所在目录不可写，数据已临时回退到系统本地应用数据目录。若希望纯便携模式，请将程序解压到普通有写权限的目录。"

    cache_dir = base / "cache"
    log_dir = base / "logs"
    run_dir = base / "run"
    for sub in (cache_dir / "thumbs", log_dir, run_dir):
        try:
            sub.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise StorageError("数据子目录创建失败，请检查磁盘权限", code="DATA_SUBDIR_UNWRITABLE") from e

    return AppPaths(
        data_dir=base,
        cache_dir=cache_dir,
        log_dir=log_dir,
        run_dir=run_dir,
        db_path=base / "app.db",
        data_dir_mode=mode,
        data_dir_notice=notice,
    )
