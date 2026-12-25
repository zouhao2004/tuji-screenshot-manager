"""P04 真实浏览器端到端验收：Edge 无头模式 + CDP 驱动点击、持久化、刷新恢复、存储失败回滚与截图。"""

import base64
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp_client import CdpClient  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
EVID = ROOT / "docs" / "05-测试验收" / "evidence"
EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
if not EDGE.is_file():
    EDGE = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")


def save_shot(client: CdpClient, path: Path, width: int, height: int) -> None:
    client.call(
        "Emulation.setDeviceMetricsOverride",
        {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False},
    )
    client.wait_for("!document.fonts || document.fonts.status === 'loaded'", timeout=5)
    time.sleep(0.25)
    data = client.call("Page.captureScreenshot", {"format": "png"})["data"]
    path.write_bytes(base64.b64decode(data))


def main() -> int:
    from tuji.errors import StorageError
    from tuji.runtime import AppRuntime

    EVID.mkdir(parents=True, exist_ok=True)
    for f in EVID.glob("P04-*.png"):
        f.unlink()

    checks: dict[str, bool] = {}
    with tempfile.TemporaryDirectory(prefix="tuji_p04_cdp_", ignore_cleanup_errors=True) as prof:
        rt = AppRuntime(data_dir=Path(prof) / "data", port=0).start()
        proc = subprocess.Popen(
            [
                str(EDGE),
                "--headless=new",
                "--disable-gpu",
                "--disable-sync",
                "--no-first-run",
                "--no-default-browser-check",
                f"--user-data-dir={prof}",
                "--remote-debugging-port=0",
                rt.token_url,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cdp: CdpClient | None = None
        try:
            port = None
            t0 = time.time()
            port_file = Path(prof) / "DevToolsActivePort"
            while time.time() - t0 < 15:
                if port_file.is_file():
                    lines = port_file.read_text(encoding="utf-8").splitlines()
                    if lines and lines[0].strip().isdigit():
                        port = int(lines[0].strip())
                        break
                time.sleep(0.1)
            if port is None:
                raise RuntimeError("未获取到 Edge DevTools 端口")
            cdp = CdpClient.from_debug_port(port, url_prefix="http://127.0.0.1:")
            cdp.call("Page.enable")
            cdp.call("Runtime.enable")

            cdp.wait_for("!!document.querySelector('[data-view=\"settings\"]')")
            cdp.eval("document.querySelector('[data-view=\"settings\"]').click()")
            checks["page_ready"] = cdp.wait_for(
                "!!document.querySelector('#theme-seg') && document.querySelector('#conn-badge')?.textContent.includes('已连接')"
            )
            checks["initial_light_theme"] = cdp.eval("document.documentElement.dataset.theme") == "light"
            dom = cdp.eval("document.documentElement.outerHTML") or ""
            checks["no_mock_data_in_dom"] = all(k not in dom for k in ("星港远征", "SAMPLE_DATA", "原型场景"))
            checks["no_horizontal_overflow_1366"] = cdp.eval(
                "document.documentElement.scrollWidth <= window.innerWidth"
            )

            save_shot(cdp, EVID / "P04-浅色设置页-1366x768.png", 1366, 768)

            # 1) 真实点击「深色」按钮 -> 保存到后端 -> 计算颜色验证可读性
            cdp.eval("document.querySelector('[data-theme-choice=\"dark\"]').click()")
            saved_dark = cdp.wait_for(
                "document.querySelector('#save-status-text')?.textContent.includes('已保存到本地') && document.documentElement.dataset.theme === 'dark'"
            )
            checks["click_dark_saved"] = saved_dark
            label_color_dark = cdp.eval("getComputedStyle(document.querySelector('.setting-label')).color")
            td_color_dark = cdp.eval(
                "getComputedStyle(document.querySelector('.meta-table td:last-child')).color"
            )
            checks["dark_label_contrast_color_ok"] = (
                label_color_dark == "rgb(245, 245, 247)" and td_color_dark == "rgb(245, 245, 247)"
            )
            save_shot(cdp, EVID / "P04-深色设置页-1366x768.png", 1366, 768)

            # 2) 页面刷新（reload）后恢复深色
            cdp.call("Page.reload")
            reload_ok = cdp.wait_for(
                "document.documentElement.dataset.theme === 'dark' && !!document.querySelector('#theme-seg')"
            )
            checks["dark_restored_after_page_reload"] = reload_ok
            api_get = cdp.eval("fetch('/api/settings').then(r=>r.json()).then(j=>j.data.theme_choice)")
            checks["backend_db_stored_dark"] = api_get == "dark"

            # 3) 注入后端存储故障 -> 点击浅色 -> 回滚到深色并出现错误提示 -> 恢复后点重试成功
            orig_update = rt.settings.update

            def broken_update(patch: dict) -> dict:
                raise StorageError("模拟磁盘写入失败（验收测试注入）")

            rt.settings.update = broken_update  # type: ignore[method-assign]
            try:
                cdp.eval("document.querySelector('[data-theme-choice=\"light\"]').click()")
                err_shown = cdp.wait_for("!!document.getElementById('settings-error-box')")
                time.sleep(0.3)
                rolled_back = cdp.eval("document.documentElement.dataset.theme") == "dark"
                checks["storage_failure_shows_error_and_rolls_back"] = bool(err_shown and rolled_back)
                save_shot(cdp, EVID / "P04-保存失败回滚提示-1366x768.png", 1366, 768)
            finally:
                rt.settings.update = orig_update  # type: ignore[method-assign]

            cdp.eval("document.querySelector('#settings-error-box button')?.click()")
            retry_ok = cdp.wait_for(
                "!document.getElementById('settings-error-box') && document.documentElement.dataset.theme === 'light'"
            )
            checks["retry_save_succeeds"] = retry_ok

            # 4) 切到概览页检查空库真实文案并截 1920×1080 图
            cdp.eval("document.querySelector('[data-view=\"overview\"]').click()")
            ov_ready = cdp.wait_for("document.body.innerText.includes('正式模式不会显示任何示例或模拟图片')")
            checks["overview_empty_library_real_text"] = bool(ov_ready)
            save_shot(cdp, EVID / "P04-浅色概览空库引导-1920x1080.png", 1920, 1080)

        finally:
            if cdp:
                cdp.close()
            rt.stop()
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    shots = {p.name: p.stat().st_size for p in EVID.glob("P04-*.png")}
    out = {
        "checks": checks,
        "screenshots_bytes": shots,
        "all_passed": all(checks.values()) and len(shots) == 4 and all(v > 20000 for v in shots.values()),
    }
    (EVID / "P04-browser-check.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
