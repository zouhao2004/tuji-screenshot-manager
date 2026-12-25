"""调用系统原生文件夹选择对话框（独立线程创建/销毁 tkinter 根窗口）。"""

import queue
import threading


def pick_folder_native(initial_dir: str = "") -> str | None:
    result_q: queue.Queue[str | None] = queue.Queue(maxsize=1)

    def _run() -> None:
        try:
            import tkinter as tk
            from tkinter import filedialog

            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            try:
                path = filedialog.askdirectory(
                    parent=root,
                    title="选择要添加的截图文件夹（图迹只读索引，不移动原图）",
                    initialdir=initial_dir or None,
                    mustexist=True,
                )
            finally:
                root.destroy()
            result_q.put(path if path else None)
        except Exception:
            result_q.put(None)

    t = threading.Thread(target=_run, name="tuji-native-folder-dialog", daemon=True)
    t.start()
    t.join(timeout=180)
    try:
        return result_q.get_nowait()
    except queue.Empty:
        return None
