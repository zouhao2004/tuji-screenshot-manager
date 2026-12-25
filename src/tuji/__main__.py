"""命令行入口：python -m tuji（默认打开桌面窗口；--no-window 仅起本地服务）。"""

import argparse
import atexit
import hashlib
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

from .config import executable_base_dir
from .runtime import AppRuntime
from .server import web_root_dir
from .window import run_window


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tuji", description="图迹 · 本地截图管理应用")
    p.add_argument("--no-window", action="store_true", help="不打开桌面窗口，仅启动本地服务供浏览器访问")
    p.add_argument("--port", type=int, default=0, help="本地回环端口（默认 0 自动分配随机端口）")
    p.add_argument("--data-dir", type=Path, default=None, help="指定隔离数据目录（默认程序旁便携 data/）")
    p.add_argument(
        "--self-check",
        type=Path,
        default=None,
        metavar="OUT_JSON",
        help="执行启动自检：初始化并启动服务后写出 JSON 结果到指定路径再退出（不打开桌面窗口）",
    )
    return p


def _safe_print(msg: str) -> None:
    # PyInstaller --windowed 无控制台包中 sys.stdout 可能为 None，必须保护避免启动即崩溃
    if sys.stdout is None:
        return
    try:
        print(msg, flush=True)
    except OSError:
        pass


def _native_dialog(title: str, text: str, style: int = 0x10) -> None:
    if os.name == "nt":
        import ctypes

        try:
            ctypes.windll.user32.MessageBoxW(None, text, title, style)
        except Exception:
            pass


def _acquire_instance_mutex(data_dir_hint: str) -> tuple[int | None, bool]:
    """按数据目录粒度加 Windows 内核命名互斥锁，防重复双击同一目录实例互相覆盖 server.json/DB。

    进程退出或崩溃由 OS 自动释放互斥锁，不留陈旧锁文件。非 Windows 平台直接放行。
    """
    if os.name != "nt":
        return None, True
    import ctypes

    key = hashlib.sha256(
        os.path.normcase(os.path.abspath(data_dir_hint)).encode("utf-8", errors="replace")
    ).hexdigest()[:20]
    k32 = ctypes.windll.kernel32
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    k32.CreateMutexW.restype = ctypes.c_void_p
    k32.GetLastError.restype = ctypes.c_ulong
    handle = int(k32.CreateMutexW(None, 0, f"Local\\TujiInstance_{key}") or 0)
    already = int(k32.GetLastError()) == 183  # ERROR_ALREADY_EXISTS
    return (handle or None), (not already)


def _close_mutex_handle(handle: int | None) -> None:
    if handle and os.name == "nt":
        import ctypes

        k32 = ctypes.windll.kernel32
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle(ctypes.c_void_p(handle))


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    hint_dir = (
        str(args.data_dir)
        if args.data_dir is not None
        else (os.environ.get("TUJI_DATA_DIR") or str(executable_base_dir() / "data"))
    )
    mutex_handle, acquired = _acquire_instance_mutex(hint_dir)
    if mutex_handle:
        atexit.register(_close_mutex_handle, mutex_handle)
    if not acquired:
        msg = (
            "图迹已在同一数据目录上运行中，本次重复启动已拦截。\n"
            "请先关闭已打开的图迹窗口；如需同时运行另一套独立测试环境，请用 --data-dir 指定不同目录。"
        )
        _safe_print(msg)
        if not args.no_window and args.self_check is None:
            _native_dialog("图迹 - 已在运行", msg, 0x30)
        return 4

    stop_event = threading.Event()

    runtime: AppRuntime | None = None
    try:
        runtime = AppRuntime(data_dir=args.data_dir, port=args.port).start()
    except Exception as e:
        if sys.stderr is not None:
            try:
                print(f"启动失败：{e}", file=sys.stderr)
            except OSError:
                pass
        if not args.no_window and args.self_check is None:
            _native_dialog("图迹 - 启动失败", f"图迹本地服务初始化失败，程序即将退出。\n\n原因：{e}", 0x10)
        return 2

    _safe_print(f"本地服务地址（浏览器可直接访问）：{runtime.token_url}")

    def on_signal(signum: int, frame: object) -> None:
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, on_signal)
        except (OSError, ValueError):
            pass

    if args.self_check is not None:
        result = {
            "ok": True,
            "port": runtime.port,
            "token_url_host": "127.0.0.1",
            "data_dir_mode": runtime.paths.data_dir_mode,
            "db_initialized": True,
            "web_index_exists": (web_root_dir() / "index.html").is_file(),
        }
        args.self_check.parent.mkdir(parents=True, exist_ok=True)
        args.self_check.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        runtime.stop()
        return 0

    if args.no_window:
        # 周期检查 HTTP 服务线程是否已被 /api/shutdown 停掉，实现优雅退出
        try:
            while not stop_event.is_set():
                t = runtime.server._thread
                if t is not None and not t.is_alive():
                    break
                stop_event.wait(0.2)
        except KeyboardInterrupt:
            pass
        finally:
            runtime.stop()
        return 0

    # 默认桌面窗口模式：窗口关闭即退出进程并停止本地服务
    def watch_http_exit() -> None:
        while True:
            time.sleep(0.5)
            t = runtime.server._thread
            if t is not None and not t.is_alive():
                stop_event.set()
                break

    threading.Thread(target=watch_http_exit, daemon=True).start()
    try:
        run_window(runtime.token_url, title="图迹")
        # run_window 返回时 GUI 循环已结束
        runtime.stop()
        return 0
    except KeyboardInterrupt:
        pass
    except Exception as e:
        if sys.stderr is not None:
            try:
                print(f"窗口启动或运行失败：{e}", file=sys.stderr)
            except OSError:
                pass
        if args.self_check is None:
            _native_dialog("图迹 - 窗口启动失败", f"图迹桌面窗口启动失败，程序即将退出。\n\n原因：{e}", 0x10)
        return 3
    finally:
        runtime.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
