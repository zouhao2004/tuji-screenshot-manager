"""正式工程 PyInstaller 绿色目录构建脚本（输出到 build/dist，不入仓库）。"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    sep = ";" if sys.platform.startswith("win") else ":"
    web_src = ROOT / "src" / "tuji" / "web"
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--name",
        "Tuji",
        "--distpath",
        str(ROOT / "build" / "dist"),
        "--workpath",
        str(ROOT / "build" / "work"),
        "--specpath",
        str(ROOT / "build"),
        "--collect-all",
        "webview",
        "--add-data",
        f"{web_src}{sep}tuji/web",
    ]
    # 确保冻结包内 importlib.metadata 能读取真实依赖版本与许可证（P11 关于与许可页）
    for dist_name in ("pywebview", "Pillow", "watchdog", "Send2Trash", "pywin32", "tuji"):
        cmd.extend(["--copy-metadata", dist_name])
    cmd.append(str(ROOT / "src" / "tuji" / "__main__.py"))
    # 使用模块方式打包入口文件时确保能 import tuji 包
    env = dict(__import__("os").environ)
    env["PYTHONPATH"] = str(ROOT / "src") + (":" if sep == ":" else ";") + env.get("PYTHONPATH", "")
    # 直接给 PyInstaller 传包入口脚本需指向独立 launcher，避免 __main__.py 相对导入失效
    launcher = ROOT / "build" / "launcher.py"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text(
        "from tuji.__main__ import main\nif __name__ == '__main__':\n    raise SystemExit(main())\n",
        encoding="utf-8",
    )
    cmd[-1] = str(launcher)
    proc = subprocess.run(cmd, cwd=str(ROOT), env=env)
    if proc.returncode != 0:
        return proc.returncode
    exe = ROOT / "build" / "dist" / "Tuji" / ("Tuji.exe" if sys.platform.startswith("win") else "Tuji")
    print(f"构建完成：{exe}")
    return 0 if exe.is_file() else 1


if __name__ == "__main__":
    raise SystemExit(main())
