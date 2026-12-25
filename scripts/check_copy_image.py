"""右键「复制图片」与查看器「复制图片 / Ctrl+C」真实浏览器端到端验收（DEC-041）。

安全与隐私保护：测试进程内运行 AppRuntime 并把模块默认剪贴板写入器替换为 Python 内存 spy，
从而验证「真实鼠标右键/点击/键盘 → HTTP 路由 → Pillow 解码与 DIB 编码 → 写入剪贴板接口」完整链路，
同时【绝不覆盖开发者当前真实系统剪贴板】。
"""

import base64
import json
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from PIL import Image, ImageStat

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp_client import CdpClient  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
EVID = ROOT / "docs" / "05-测试验收" / "evidence"
EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")


def save_shot(cdp: CdpClient, p: Path) -> None:
    cdp.eval("document.getElementById('toast-root').innerHTML = ''; true")
    time.sleep(0.3)
    raw = base64.b64decode(cdp.call("Page.captureScreenshot", {"format": "png"})["data"])
    p.write_bytes(raw)
    with Image.open(__import__("io").BytesIO(raw)) as im:
        assert im.size == (1366, 768) and ImageStat.Stat(im.convert("L")).stddev[0] > 2


def click_js(cdp: CdpClient, expr: str, timeout: float = 10.0) -> None:
    if not cdp.wait_for(
        f"(() => {{ const el = {expr}; if (el && !el.disabled) {{ el.click(); return true; }} return false; }})()",
        timeout=timeout,
    ):
        raise RuntimeError(f"点击失败: {expr}")


def must_wait(cdp: CdpClient, expr: str, timeout: float = 15.0) -> None:
    if not cdp.wait_for(expr, timeout=timeout):
        raise RuntimeError(
            f"条件超时: {expr}；toast={cdp.eval('document.getElementById("toast-root")?.innerText')}"
        )


def main() -> int:
    import tuji.clipboard_image as cb_mod
    from tuji.runtime import AppRuntime

    EVID.mkdir(parents=True, exist_ok=True)
    captured: list[bytes] = []
    orig_default = cb_mod._default_set_dib
    cb_mod._default_set_dib = lambda dib: captured.append(dib)  # 内存 spy，绝不写真实系统剪贴板

    checks: dict[str, bool] = {}
    with tempfile.TemporaryDirectory(prefix="tuji_copy_img_", ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        src = tmp_path / "截图来源"
        src.mkdir(parents=True)
        # 两张尺寸不同便于确认复制的是当前右键/当前查看的那张图
        Image.new("RGB", (960, 540), (30, 120, 210)).save(src / "横图_1920测试.png")
        Image.new("RGB", (800, 1200), (210, 80, 40)).save(src / "竖图_手机测试.png")
        now = time.time()
        import os

        os.utime(src / "横图_1920测试.png", (now - 100, now - 100))  # 时间倒序时排第 2
        os.utime(src / "竖图_手机测试.png", (now, now))  # 排第 1（默认点击第一张时先用竖图 800×1200）

        rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False).start()
        s = rt.sources.add_source("snipaste", str(src))
        rt.scanner.schedule(source_id=s["id"], kind="manual")
        assert rt.scanner.wait_idle(20)

        proc = subprocess.Popen(
            [
                str(EDGE),
                "--headless=new",
                "--disable-gpu",
                "--disable-sync",
                "--window-size=1366,768",
                "--no-first-run",
                "--no-default-browser-check",
                f"--user-data-dir={tmp_path / 'prof'}",
                "--remote-debugging-port=0",
                rt.token_url,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cdp = None
        try:
            pf = tmp_path / "prof" / "DevToolsActivePort"
            port = None
            t0 = time.time()
            while time.time() - t0 < 15:
                if pf.is_file():
                    ls = pf.read_text().splitlines()
                    if ls and ls[0].strip().isdigit():
                        port = int(ls[0].strip())
                        break
                time.sleep(0.15)
            cdp = CdpClient.from_debug_port(port, url_prefix="http://127.0.0.1:")
            cdp.call("Page.enable")
            cdp.call("Runtime.enable")
            cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": 1366, "height": 768, "deviceScaleFactor": 1, "mobile": False},
            )
            must_wait(cdp, "document.getElementById('conn-badge')?.textContent.includes('已连接')", 20)
            cdp.eval(
                "window.__ciErrs = []; window.addEventListener('error', e => window.__ciErrs.push(String(e.message))); true"
            )

            # 到 Snipaste 时间线网格
            click_js(cdp, "document.querySelector('.nav-list [data-view=\"timeline\"]')")
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length === 2")
            time.sleep(0.4)

            # 1) 右键第 2 张横图（960×540）弹出 3 项菜单
            cdp.eval(
                "document.querySelectorAll('#gallery-body .photo-card')[1].dispatchEvent(new MouseEvent('contextmenu', {bubbles:true, cancelable:true, clientX:560, clientY:360})); true"
            )
            must_wait(cdp, "!!document.getElementById('tuji-ctx-menu')")
            menu_items = cdp.eval(
                "Array.from(document.querySelectorAll('#tuji-ctx-menu .ctx-item')).map(b => b.textContent)"
            )
            checks["context_menu_has_3_items_with_copy_image"] = menu_items == [
                "查看大图与文件信息",
                "复制图片",
                "加入收藏",
            ] or (
                len(menu_items) == 3
                and menu_items[1] == "复制图片"
                and "查看大图与文件信息" in menu_items[0]
                and not any("删除" in x or "多选" in x for x in menu_items)
            )
            raw_menu = base64.b64decode(cdp.call("Page.captureScreenshot", {"format": "png"})["data"])
            (EVID / "右键菜单新增复制图片-1366x768.png").write_bytes(raw_menu)

            # 点击菜单「复制图片」→ 走真实后端编码出 960×540 的 CF_DIB 字节到内存 spy
            click_js(
                cdp,
                "Array.from(document.querySelectorAll('#tuji-ctx-menu .ctx-item')).find(b => b.textContent === '复制图片')",
            )
            must_wait(cdp, "!document.getElementById('tuji-ctx-menu')")
            must_wait(
                cdp, "document.getElementById('toast-root').innerText.includes('已复制图片（960×540）')"
            )
            checks["context_copy_image_writes_exact_bitmap_dib_to_clipboard_api"] = len(
                captured
            ) == 1 and struct.unpack_from("<ii", captured[0], 4) == (960, 540)

            # 2) 查看器顶栏「复制图片」按钮（打开第 1 张竖图 800×1200）
            click_js(cdp, "document.querySelector('#gallery-body .photo-card')")
            must_wait(
                cdp,
                "(() => { const i=document.getElementById('viewer-main-img'); return i && i.complete && i.naturalWidth > 0; })()",
            )
            click_js(cdp, "document.getElementById('viewer-copy-img-btn')")
            must_wait(
                cdp, "document.getElementById('toast-root').innerText.includes('已复制图片（800×1200）')"
            )
            checks["viewer_copy_button_copies_current_image_pixels"] = len(
                captured
            ) == 2 and struct.unpack_from("<ii", captured[1], 4) == (800, 1200)

            # 3) 查看器内 Ctrl+C 快捷键复制
            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'c', ctrlKey:true, bubbles:true, cancelable:true})); true"
            )
            time.sleep(0.2)
            # 等第三次调用发生（toast 也会更新）
            t_end = time.time() + 5
            while time.time() - t_end < 5 and len(captured) < 3:
                time.sleep(0.05)
            checks["viewer_ctrl_c_shortcut_copies_current_image"] = len(captured) == 3 and struct.unpack_from(
                "<ii", captured[2], 4
            ) == (800, 1200)

            # 4) 弹窗/输入让位：打开信息或提示弹窗后按 Ctrl+C 不触发复制（用 openModal 动态模块打开测试弹窗）
            cdp.eval(
                "import('/js/components.js').then(m => m.openModal({title:'测试让位弹窗', contentEl: document.createTextNode('x'), buttons:[{label:'关闭'}]})); true"
            )
            must_wait(cdp, "!!document.querySelector('#modal-root .modal-backdrop')")
            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'c', ctrlKey:true, bubbles:true, cancelable:true})); true"
            )
            time.sleep(0.25)
            checks["ctrl_c_yields_when_modal_open"] = len(captured) == 3
            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true})); true"
            )
            must_wait(cdp, "!document.querySelector('#modal-root .modal-backdrop')")

            # 关闭查看器重开并在 1024 窄视口验证顶栏新增按钮后不溢出
            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true})); true"
            )
            must_wait(cdp, "!document.getElementById('viewer-root')")
            cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": 1024, "height": 680, "deviceScaleFactor": 1, "mobile": False},
            )
            click_js(cdp, "document.querySelector('#gallery-body .photo-card')")
            must_wait(
                cdp,
                "(() => { const i=document.getElementById('viewer-main-img'); return i && i.complete && i.naturalWidth > 0; })()",
            )
            cdp.eval(
                "document.getElementById('viewer-stage').dispatchEvent(new PointerEvent('pointermove', {bubbles:true})); true"
            )
            time.sleep(0.4)
            checks["viewer_topbar_with_copy_button_fits_1024_without_overflow"] = cdp.eval(
                "(() => { const tb = document.getElementById('viewer-topbar'); const bs = tb.querySelectorAll('button'); const r = bs[bs.length - 1].getBoundingClientRect(); return r.right <= tb.getBoundingClientRect().right && tb.scrollWidth <= tb.clientWidth + 1 && document.documentElement.scrollWidth <= window.innerWidth; })()"
            )
            # 保存一张 1024 截图证据（包含所有顶栏按钮）
            time.sleep(0.2)
            cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": 1024, "height": 680, "deviceScaleFactor": 1, "mobile": False},
            )
            raw_narrow = base64.b64decode(cdp.call("Page.captureScreenshot", {"format": "png"})["data"])
            (EVID / "查看器顶栏含复制图片按钮窄窗适配-1024x680.png").write_bytes(raw_narrow)

            checks["no_js_runtime_errors"] = cdp.eval("(window.__ciErrs || []).length === 0")
            cdp.close()
        finally:
            rt.stop()
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except Exception:
                proc.kill()
            cb_mod._default_set_dib = orig_default

    all_ok = all(checks.values())
    out = {"checks": checks, "captured_dib_count": len(captured), "all_passed": all_ok}
    (EVID / "copy-image-browser-check.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
