"""pywebview 桌面窗口封装（ADR-003：窗口加载本地回环服务地址）。"""

import ctypes
import os
from pathlib import Path
from typing import Any

from .errors import AppError


def webview2_runtime_installed() -> bool:
    bases = [os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")]
    for b in bases:
        if not b:
            continue
        app_dir = Path(b) / "Microsoft" / "EdgeWebView" / "Application"
        try:
            if app_dir.is_dir() and any(p.is_dir() and p.name[0].isdigit() for p in app_dir.iterdir()):
                return True
        except OSError:
            continue
    return False


def _native_message_box(title: str, text: str) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x40)
    except Exception:
        pass


def run_window(url: str, title: str = "图迹") -> Any:
    """在调用线程（须主线程）打开桌面窗口并进入 GUI 事件循环，返回 window 句柄对象。"""
    if not webview2_runtime_installed():
        _native_message_box(
            f"{title} - 缺少 WebView2 运行时",
            "未检测到 Microsoft Edge WebView2 运行时，窗口无法打开。\n"
            "本程序为完全离线软件，不会自动联网下载。请联系系统管理员或通过官方离线渠道安装 WebView2 后重试。",
        )
        raise AppError("WEBVIEW2_MISSING", "系统缺少 WebView2 运行时", status=503)

    import webview

    window = webview.create_window(
        title,
        url=url,
        width=1360,
        height=880,
        min_size=(1024, 680),
        background_color="#fbfbfd",
        text_select=True,
    )
    if window is None:
        raise AppError("WINDOW_CREATE_FAILED", "无法创建桌面窗口", status=500)

    webview.start(gui="edgechromium", debug=False)
    return window


def close_window(window: Any) -> None:
    try:
        window.destroy()
    except Exception:
        pass
