"""Steam 候选来源目录发现（DEC-029）。

只在用户点击「查找候选目录」时由后端调用；结果仅作候选展示，绝不自动添加来源。
`steam_roots_provider` 可注入，使开发与自动化测试完全脱离真实注册表。
"""

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .db import Database
from .sources import real_path, roots_overlap
from .steam import read_libraryfolders


def default_steam_registry_roots() -> list[str]:
    """生产环境默认读取器：只读 HKCU\\Software\\Valve\\Steam 的 SteamPath/SteamInstallPath。"""
    roots: list[str] = []
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", 0, winreg.KEY_READ) as key:
            for value_name in ("SteamPath", "SteamInstallPath"):
                try:
                    val, _ = winreg.QueryValueEx(key, value_name)
                except OSError:
                    continue
                if isinstance(val, str) and val.strip():
                    roots.append(os.path.normpath(val.strip()))
    except OSError:
        return []
    return list(dict.fromkeys(roots))


class DiscoveryService:
    def __init__(
        self,
        db: Database,
        steam_roots_provider: Callable[[], list[str]] | None = None,
    ) -> None:
        self.db = db
        self._steam_roots_provider = steam_roots_provider or default_steam_registry_roots

    def _count_account_dirs(self, userdata_path: str) -> int:
        n = 0
        try:
            with os.scandir(userdata_path) as it:
                for entry in it:
                    if entry.name.startswith("."):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            n += 1
                    except OSError:
                        continue
        except OSError:
            return 0
        return n

    def discover(self) -> dict[str, Any]:
        notes: list[str] = [
            "候选目录仅供参考，只有在你点击「确认添加」后才会收录；Snipaste 目录请直接手动添加。",
            "其它游戏库（libraryfolders.vdf）仅用于只读查找本地游戏名称，不作为截图来源自动收录。",
        ]
        try:
            raw_roots = self._steam_roots_provider() or []
        except Exception:
            raw_roots = []
            notes.insert(0, "未能从系统配置读取 Steam 安装位置，你仍可手动粘贴或选择目录添加。")

        with self.db.connect() as conn:
            existing_rows = conn.execute("SELECT label, root_path FROM source").fetchall()
        existing = [(str(r["label"]), real_path(str(r["root_path"]))) for r in existing_rows]

        candidates: list[dict[str, Any]] = []
        seen_paths: set[str] = set()
        extra_libraries: list[dict[str, str]] = []
        seen_lib_paths: set[str] = set()

        def add_candidate(path: str, basis: str, confidence: str) -> None:
            rp = real_path(path)
            key = os.path.normcase(rp)
            if key in seen_paths:
                return
            seen_paths.add(key)
            already = False
            overlap_label: str | None = None
            for lbl, other_real in existing:
                rel = roots_overlap(rp, other_real)
                if rel == "same":
                    already = True
                    break
                if rel == "nested":
                    overlap_label = lbl
            acc_count = self._count_account_dirs(rp)
            candidates.append(
                {
                    "kind": "steam",
                    "path": rp,
                    "label": f"Steam 截图（{Path(rp).name}）",
                    "basis": basis,
                    "confidence": confidence,
                    "account_dir_count": acc_count,
                    "already_added": already,
                    "overlap_label": overlap_label,
                }
            )

        checked_roots: list[str] = []
        for raw in raw_roots[:10]:
            if not isinstance(raw, str) or not raw.strip():
                continue
            rp = real_path(raw.strip())
            if not Path(rp).is_dir() or rp in checked_roots:
                continue
            checked_roots.append(rp)
            ud = os.path.join(rp, "userdata")
            ud_real = real_path(ud)
            if Path(ud_real).is_dir():
                add_candidate(
                    ud_real,
                    f"Steam userdata 目录（路径配置探测自 {rp}；含 {self._count_account_dirs(ud_real)} 个账号子目录）",
                    "high",
                )
            elif Path(rp).name.lower() == "userdata":
                add_candidate(rp, f"Steam userdata 目录（{rp}）", "high")

            # 解析 libraryfolders.vdf 找其它库（区分客户端 userdata 与游戏库）
            lf_vdf = os.path.join(rp, "steamapps", "libraryfolders.vdf")
            libs = read_libraryfolders(lf_vdf) if os.path.isfile(lf_vdf) else []
            for lib in libs[:20]:
                lib_real = real_path(lib)
                key = os.path.normcase(lib_real)
                if key in {os.path.normcase(rp) for r in checked_roots}:
                    continue
                lib_ud = real_path(os.path.join(lib_real, "userdata"))
                if Path(lib_ud).is_dir():
                    add_candidate(
                        lib_ud,
                        f"来自 libraryfolders.vdf 的目录且含 userdata 子目录（{lib_real}）",
                        "medium",
                    )
                lib_sa = real_path(os.path.join(lib_real, "steamapps"))
                if Path(lib_sa).is_dir() and key not in seen_lib_paths:
                    seen_lib_paths.add(key)
                    extra_libraries.append({"library_path": lib_real, "steamapps_path": lib_sa})

        # 候选中已有 Steam 根的 steamapps 也一并作为 manifest 搜索目录
        manifest_dirs = list(
            dict.fromkeys(
                [
                    os.path.join(r, "steamapps")
                    for r in checked_roots
                    if Path(os.path.join(r, "steamapps")).is_dir()
                ]
                + [el["steamapps_path"] for el in extra_libraries]
            )
        )

        return {
            "candidates": candidates,
            "extra_libraries": extra_libraries,
            "manifest_dirs": manifest_dirs,
            "notes": notes,
        }
