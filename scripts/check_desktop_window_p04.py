"""P04 验收脚本：真实 pywebview 桌面窗口启动、加载正式前端并干净退出。

注意：脚本不设置任何 --no-sandbox 浏览器参数；若在外层 AI 沙箱内运行，由外部命令环境变量临时传入。
"""

import json
import tempfile
import threading
import time
from pathlib import Path

import webview

ROOT = Path(__file__).resolve().parents[1]
EVID = ROOT / "docs" / "05-测试验收" / "evidence"


def main() -> int:
    from tuji.runtime import AppRuntime

    EVID.mkdir(parents=True, exist_ok=True)
    res = {"window_loaded": False, "loaded_ms": None, "closed_cleanly": False}
    with tempfile.TemporaryDirectory(prefix="tuji_p04_win_", ignore_cleanup_errors=True) as tmp:
        t0 = time.perf_counter()
        rt = AppRuntime(data_dir=Path(tmp) / "data", port=0).start()
        window = webview.create_window("图迹", url=rt.token_url, width=1200, height=800, min_size=(960, 640))

        def on_loaded() -> None:
            res["window_loaded"] = True
            res["loaded_ms"] = round((time.perf_counter() - t0) * 1000, 1)

            def close_later() -> None:
                # 留 1.5 秒让前端模块请求 /api/bootstrap 与 /api/settings
                time.sleep(1.5)
                res["bootstrap_hits"] = rt.ctx.bootstrap_hits
                res["settings_read_hits"] = rt.ctx.settings_read_hits
                window.destroy()

            threading.Thread(target=close_later, daemon=True).start()

        window.events.loaded += on_loaded

        def safety_close() -> None:
            time.sleep(20)
            try:
                window.destroy()
            except Exception:
                pass

        threading.Thread(target=safety_close, daemon=True).start()
        try:
            webview.start(gui="edgechromium", debug=False)
            res["closed_cleanly"] = True
        except Exception as e:
            res["exception"] = f"{type(e).__name__}: {e}"
        finally:
            res["bootstrap_hits_final"] = rt.ctx.bootstrap_hits
            res["settings_read_hits_final"] = rt.ctx.settings_read_hits
            rt.stop()

    out = EVID / "P04-desktop-window-check.json"
    out.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(res, ensure_ascii=False, indent=2))
    ok = res["window_loaded"] and res["closed_cleanly"] and res.get("bootstrap_hits_final", 0) >= 1
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
