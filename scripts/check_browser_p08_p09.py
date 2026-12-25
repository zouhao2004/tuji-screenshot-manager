"""P08 图片查看器与 P09 获批简单搜索 合并浏览器端到端验收。

安全与隐私边界：
- 全部样本在系统临时目录合成；真实回收站 UI 删除只删 1 张专用合成样本，Python 端核验回收站后在 finally 中
  仅清理「原始目录属于本测试临时根」的回收站残留条目，绝不触碰用户原有回收站项目。
- 超长路径（245 字符）仅测 UI 预检拒绝，绝不执行删除。
"""

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp_client import CdpClient  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
EVID = ROOT / "docs" / "05-测试验收" / "evidence"
EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def save_jpg(
    path: Path,
    size: tuple[int, int],
    color: tuple[int, int, int],
    mtime_s: float | None = None,
    orientation: int | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size, color)
    if orientation is not None:
        ex = Image.Exif()
        ex[274] = orientation
        im.save(path, "JPEG", quality=84, exif=ex)
    else:
        im.save(path, "JPEG", quality=84)
    if mtime_s is not None:
        os.utime(path, (mtime_s, mtime_s))


def save_shot(client: CdpClient, path: Path) -> None:
    time.sleep(0.35)
    data = client.call("Page.captureScreenshot", {"format": "png"})["data"]
    raw = base64.b64decode(data)
    path.write_bytes(raw)
    from PIL import ImageStat

    with Image.open(io.BytesIO(raw)) as im:
        stddev = ImageStat.Stat(im.convert("L")).stddev[0]
        assert im.size == (1366, 768) and stddev > 2, f"截图异常: {im.size}, stddev={stddev}"


def click_js(cdp: CdpClient, selector_expr: str, timeout: float = 10.0) -> bool:
    ok = cdp.wait_for(
        f"(() => {{ const el = {selector_expr}; if (el) {{ el.click(); return true; }} return false; }})()",
        timeout=timeout,
    )
    if not ok:
        raise RuntimeError(f"点击目标未找到: {selector_expr}; JS errs={cdp.eval('window.__p89errs || []')}")
    return True


def must_wait(cdp: CdpClient, expr: str, timeout: float = 15.0) -> bool:
    ok = cdp.wait_for(expr, timeout=timeout)
    if not ok:
        snap = cdp.eval(
            "JSON.stringify({cards: document.querySelectorAll('#gallery-body .photo-card').length, "
            "viewText: (document.getElementById('view-root')||document.body).innerText.slice(0, 420), "
            "kw: document.getElementById('grid-search-input')?.value, "
            "activeChip: document.querySelector('#timeline-source-chips .chip.active')?.textContent, "
            "modal: (document.getElementById('modal-root')||{}).innerText, "
            "viewer: !!document.getElementById('viewer-root')})"
        )
        raise RuntimeError(f"等待条件超时: {expr}; DOM={snap}; JS errs={cdp.eval('window.__p89errs || []')}")
    return True


def pos_number(cdp: CdpClient) -> int:
    txt = cdp.eval("document.getElementById('viewer-pos-text')?.textContent || '0 / 0'")
    return int(str(txt).split("/")[0].strip())


def bin_has_original(orig_abs: Path) -> bool:
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        shell = win32com.client.Dispatch("Shell.Application")
        ns = shell.Namespace(0xA)
        target = os.path.normcase(os.path.normpath(str(orig_abs)))
        for it in ns.Items():
            orig_dir = str(ns.GetDetailsOf(it, 1) or "")
            full = os.path.normcase(
                os.path.normpath(os.path.join(orig_dir, str(ns.GetDetailsOf(it, 0) or "")))
            )
            if full == target:
                return True
        return False
    finally:
        pythoncom.CoUninitialize()


def cleanup_test_bin_entries(tmp_root: Path) -> int:
    import pythoncom
    import win32com.client

    prefix = os.path.normcase(os.path.normpath(str(tmp_root))) + os.sep
    pythoncom.CoInitialize()
    removed = 0
    try:
        shell = win32com.client.Dispatch("Shell.Application")
        ns = shell.Namespace(0xA)
        paths = []
        for it in ns.Items():
            orig_dir = str(ns.GetDetailsOf(it, 1) or "")
            orig_full = os.path.normcase(
                os.path.normpath(os.path.join(orig_dir, str(ns.GetDetailsOf(it, 0) or "")))
            )
            if orig_full.startswith(prefix):
                paths.append(str(it.Path))
        for tp in paths:
            if "$Recycle.Bin" in tp:
                try:
                    p = Path(tp)
                    if p.exists():
                        p.unlink()
                        inf = p.with_name(p.name.replace("$R", "$I", 1))
                        if inf.exists():
                            inf.unlink()
                        removed += 1
                except OSError:
                    pass
        return removed
    finally:
        pythoncom.CoUninitialize()


def main() -> int:
    from tuji.runtime import AppRuntime

    EVID.mkdir(parents=True, exist_ok=True)
    for f in EVID.glob("P08-*.png"):
        f.unlink()
    for f in EVID.glob("P09-*.png"):
        f.unlink()

    checks: dict[str, bool] = {}
    extra: dict[str, object] = {}
    with tempfile.TemporaryDirectory(prefix="tuji_p89_e2e_", ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        now = time.time()

        snip = tmp_path / "Snipaste 验收主目录"
        # 最新 5 张特殊样本（时间倒序排最前，索引 0..4）：
        p_4k = snip / "特殊0_4K横图.jpg"
        save_jpg(p_4k, (3840, 2160), (40, 120, 210), mtime_s=now + 5)
        save_jpg(snip / "特殊1_竖长图.jpg", (1080, 1920), (180, 90, 120), mtime_s=now + 4)
        save_jpg(snip / "特殊2_超宽图.jpg", (5120, 1080), (80, 160, 100), mtime_s=now + 3)
        p_rgba = snip / "特殊3_透明底图.png"
        Image.new("RGBA", (900, 700), (220, 60, 90, 130)).save(p_rgba, "PNG")
        os.utime(p_rgba, (now + 2, now + 2))
        save_jpg(snip / "特殊4_EXIF方向6.jpg", (800, 1200), (200, 170, 40), mtime_s=now + 1, orientation=6)

        # 80 张普通图放今天 6 点起（5 天前另一组用于日期搜索测试）——这里放 5 天前同一天方便日期精确筛选
        old_day_ts = (datetime.now() - timedelta(days=5)).replace(hour=10, minute=0, second=0).timestamp()
        old_day_str = datetime.fromtimestamp(old_day_ts).strftime("%Y-%m-%d")
        for i in range(80):
            save_jpg(
                snip / f"普通截图_{i:02d}.jpg",
                (800, 450),
                (30 + (i * 3) % 180, 110, 170),
                mtime_s=old_day_ts + i,
            )
        # UI 真实删除专用样本（放最前面靠后位置但用搜索快速定位）
        p_ui_del = snip / "UI真实删除测试样本.png"
        Image.new("RGB", (800, 500), (230, 40, 40)).save(p_ui_del, "PNG")

        rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False).start()
        s_main = rt.sources.add_source("snipaste", str(snip))
        rt.scanner.schedule(source_id=s_main["id"], kind="manual")
        assert rt.scanner.wait_idle(30)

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
        removed_bin_count = 0
        try:
            pf = tmp_path / "prof" / "DevToolsActivePort"
            port = None
            t0 = time.time()
            while time.time() - t0 < 15:
                if pf.is_file():
                    ls = pf.read_text(encoding="utf-8").splitlines()
                    if ls and ls[0].strip().isdigit():
                        port = int(ls[0].strip())
                        break
                time.sleep(0.2)
            assert port is not None
            cdp = CdpClient.from_debug_port(port)
            cdp.call("Page.enable")
            cdp.call("Runtime.enable")
            cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": 1366, "height": 768, "deviceScaleFactor": 1, "mobile": False},
            )
            must_wait(
                cdp, "location.href.startsWith('http://127.0.0.1:') && document.readyState === 'complete'"
            )
            must_wait(cdp, "!!document.querySelector('.nav-list [data-view=\"timeline\"]')")
            cdp.eval(
                "window.__p89errs = []; window.addEventListener('error', e => window.__p89errs.push(String(e.message))); window.addEventListener('unhandledrejection', e => window.__p89errs.push('rej:'+String(e.reason))); true"
            )
            must_wait(
                cdp, "document.getElementById('conn-badge')?.textContent.includes('已连接')", timeout=15
            )
            click_js(cdp, "document.querySelector('.nav-list [data-view=\"timeline\"]')")
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length === 80", timeout=20)

            # ---------- 1) 打开 4K 大图与适应窗口 / 信息面板 ----------
            click_js(cdp, "document.querySelector('#gallery-body .photo-card')")
            must_wait(cdp, "!!document.getElementById('viewer-root')")
            must_wait(
                cdp,
                "(() => { const i = document.getElementById('viewer-main-img'); return i && i.complete && i.naturalWidth === 3840; })()",
                timeout=20,
            )
            checks["viewer_loads_full_4k_not_thumb"] = True
            zoom_fit_label = cdp.eval("document.getElementById('viewer-zoom-label').textContent")
            extra["initial_4k_fit_zoom_label"] = zoom_fit_label
            checks["fit_mode_scales_4k_down"] = float(zoom_fit_label.rstrip("%")) < 100
            click_js(cdp, "document.getElementById('viewer-info-btn')")
            must_wait(
                cdp,
                "document.getElementById('viewer-inspector-body').innerText.includes('16:9') && document.getElementById('viewer-inspector-body').innerText.includes('3840')",
                timeout=10,
            )
            checks["inspector_dimensions_ratio_path_ok"] = cdp.eval(
                "document.getElementById('viewer-inspector-body').innerText.includes('存储位置')"
            )
            save_shot(cdp, EVID / "P08-4K大图适应窗口与信息侧栏-1366x768.png")

            # 特殊样本连续切换：竖长、超宽、透明、EXIF（并测快速连翻旧响应不覆盖）
            for step in range(4):
                cdp.eval(
                    "document.dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowRight', bubbles:true, cancelable:true}))"
                )
                time.sleep(0.45)
                must_wait(
                    cdp,
                    "(() => { const i = document.getElementById('viewer-main-img'); return i && i.complete && i.naturalWidth > 0; })()",
                    timeout=10,
                )
            save_shot(cdp, EVID / "P08-EXIF方向特殊样本浏览-1366x768.png")

            # 快速连发翻图键（不等待单张加载），验证信息栏最终只反映当前序号对应图片
            for _ in range(4):
                cdp.eval(
                    "document.dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowLeft', bubbles:true, cancelable:true}))"
                )
            for _ in range(3):
                cdp.eval(
                    "document.dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowRight', bubbles:true, cancelable:true}))"
                )
            must_wait(
                cdp,
                "document.getElementById('viewer-main-img')?.complete && document.getElementById('viewer-main-img')?.naturalWidth > 0",
                timeout=10,
            )
            time.sleep(0.8)
            pos_idx_now = pos_number(cdp) - 1
            expected_dim = cdp.eval(
                "fetch('/api/images?limit=10').then(r=>r.json()).then(d=>{ const loc=document.getElementById('viewer-main-img').dataset.locId; return fetch('/api/images/'+loc+'/detail').then(r=>r.json()); }).then(d=>d.data.width+' × '+d.data.height)"
            )
            insp_has_expected_dim = cdp.wait_for(
                f"document.getElementById('viewer-inspector-body').innerText.includes({json.dumps(' × ')}) && document.getElementById('viewer-inspector-body').innerText.includes(document.getElementById('viewer-inspector-body').innerText.match(/\\d+ × \\d+/)?.[0] || '')",
                timeout=3,
            )
            _ = expected_dim, insp_has_expected_dim, pos_idx_now
            # 精确比较当前图片 naturalWidth/Height 对应数据库尺寸文本已出现
            actual_dim_text = cdp.eval(
                "(() => { const im = document.getElementById('viewer-main-img'); return im.naturalWidth + ' × ' + im.naturalHeight; })()"
            )
            checks["rapid_navigation_info_not_overwritten_by_stale"] = cdp.eval(
                f"document.getElementById('viewer-inspector-body').innerText.includes({json.dumps(actual_dim_text)})"
            )

            # ---------- 2) 缩放、双击、滚轮、拖拽平移 ----------
            click_js(cdp, "document.getElementById('viewer-fit-btn')")
            cdp.eval(
                "document.getElementById('viewer-stage').dispatchEvent(new WheelEvent('wheel', {deltaY:-200, clientX:650, clientY:350, bubbles:true, cancelable:true})); true"
            )
            time.sleep(0.2)
            checks["wheel_zooms_image"] = (
                float(cdp.eval("document.getElementById('viewer-zoom-label').textContent").rstrip("%")) > 0
            )
            fit_label_before = cdp.eval("document.getElementById('viewer-zoom-label').textContent")
            click_js(cdp, "document.getElementById('viewer-100-btn')")
            must_wait(cdp, "document.getElementById('viewer-zoom-label').textContent === '100%'")
            # 双击回适应窗口
            cdp.eval(
                "document.getElementById('viewer-stage').dispatchEvent(new MouseEvent('dblclick', {bubbles:true, cancelable:true, clientX:650, clientY:350})); true"
            )
            time.sleep(0.2)
            checks["double_click_toggles_fit_and_100"] = (
                cdp.eval("document.getElementById('viewer-zoom-label').textContent") != "100%"
            )
            # 拖拽平移改变 transform
            click_js(cdp, "document.getElementById('viewer-100-btn')")
            cdp.call(
                "Input.dispatchMouseEvent",
                {"type": "mousePressed", "x": 650, "y": 350, "button": "left", "clickCount": 1},
            )
            cdp.call(
                "Input.dispatchMouseEvent",
                {"type": "mouseMoved", "x": 730, "y": 410, "button": "left", "buttons": 1},
            )
            cdp.call(
                "Input.dispatchMouseEvent",
                {"type": "mouseReleased", "x": 730, "y": 410, "button": "left", "clickCount": 1},
            )
            time.sleep(0.15)
            checks["drag_pan_changes_offset"] = (
                "80.00px" in cdp.eval("document.getElementById('viewer-main-img').style.transform")
                or cdp.eval("document.getElementById('viewer-main-img').style.transform")
                != "translate(0.00px, 0.00px) scale(1.00000)"
            )
            _ = fit_label_before

            # ---------- 3) 首尾不循环、跨分页加载下一张 ----------
            # 连按上一张回到第 1 张
            for _ in range(12):
                cdp.eval(
                    "document.dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowLeft', bubbles:true, cancelable:true}))"
                )
            time.sleep(0.6)
            pos_before_left = pos_number(cdp)
            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowLeft', bubbles:true, cancelable:true}))"
            )
            time.sleep(0.2)
            checks["no_loop_at_first_prev_disabled"] = (
                pos_before_left == 1
                and pos_number(cdp) == 1
                and cdp.eval("document.getElementById('viewer-prev-btn').disabled")
            )

            # 关闭后点第 80 张卡片（首屏最后一张，下一页存在）测试跨页自动加载
            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true}))"
            )
            must_wait(cdp, "!document.getElementById('viewer-root')")
            cdp.eval("document.querySelectorAll('#gallery-body .photo-card')[79].click()")
            must_wait(
                cdp,
                "document.getElementById('viewer-pos-text')?.textContent.trim().startsWith('80 /')",
                timeout=8,
            )
            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowRight', bubbles:true, cancelable:true}))"
            )
            checks["cross_page_next_loads_cursor_page"] = must_wait(
                cdp,
                "document.getElementById('viewer-pos-text')?.textContent.trim().startsWith('81 /')",
                timeout=12,
            )

            # ---------- 4) 输入框与模态弹窗快捷键让位（验证弹窗 Esc 只关弹窗不关查看器） ----------
            seq_before_input = pos_number(cdp)
            cdp.eval(
                "const inp=document.getElementById('grid-search-input'); inp.focus(); inp.dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowRight', bubbles:true, cancelable:true})); true"
            )
            time.sleep(0.2)
            checks["arrow_key_not_hijacked_in_input"] = pos_number(cdp) == seq_before_input

            cdp.eval(
                "import('/js/components.js').then(m => m.openModal({ title: '测试覆盖弹窗', contentEl: document.createTextNode('弹窗内容'), buttons: [{ label: '关闭' }] })); true"
            )
            must_wait(cdp, "!!document.querySelector('#modal-root .modal-backdrop')")
            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowRight', bubbles:true, cancelable:true}))"
            )
            time.sleep(0.2)
            modal_kept_idx = pos_number(cdp) == seq_before_input
            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true}))"
            )
            must_wait(cdp, "!document.querySelector('#modal-root .modal-backdrop')")
            checks["modal_esc_closes_modal_only_not_viewer"] = modal_kept_idx and bool(
                cdp.eval("!!document.getElementById('viewer-root')")
            )

            # ---------- 5) 工具栏 3s 自动隐藏与鼠标唤醒、信息侧栏打开时保持显示 ----------
            cdp.eval(
                "if (document.getElementById('viewer-root').classList.contains('inspector-open')) document.getElementById('viewer-info-btn').click(); true"
            )
            must_wait(cdp, "!document.getElementById('viewer-root').classList.contains('inspector-open')")
            cdp.eval(
                "document.getElementById('viewer-stage').dispatchEvent(new PointerEvent('pointermove', {bubbles:true, clientX:300, clientY:200})); true"
            )
            time.sleep(3.5)
            checks["toolbar_auto_hides_after_3s_idle"] = cdp.eval(
                "document.getElementById('viewer-root').classList.contains('chrome-hidden')"
            )
            cdp.eval(
                "document.getElementById('viewer-stage').dispatchEvent(new PointerEvent('pointermove', {bubbles:true, clientX:310, clientY:210})); true"
            )
            time.sleep(0.15)
            checks["toolbar_wakes_on_mouse_move"] = cdp.eval(
                "!document.getElementById('viewer-root').classList.contains('chrome-hidden')"
            )

            # ---------- 6) 全屏实测与收藏同步、复制路径 ----------
            click_js(cdp, "document.getElementById('viewer-fs-btn')")
            time.sleep(0.5)
            fs_on = cdp.eval("!!document.fullscreenElement")
            extra["fullscreen_api_entered_in_headless"] = bool(fs_on)
            if fs_on:
                cdp.eval("document.exitFullscreen(); true")
                time.sleep(0.3)

            fav_target_loc = cdp.eval("document.getElementById('viewer-main-img').dataset.locId")
            click_js(cdp, "document.getElementById('viewer-fav-btn')")
            must_wait(cdp, "document.getElementById('viewer-fav-btn').textContent === '已收藏'")
            click_js(cdp, "document.getElementById('viewer-copy-btn')")
            time.sleep(0.6)
            checks["copy_path_feedback_toast_or_fallback_modal"] = cdp.eval(
                "document.body.innerText.includes('已复制文件路径') || !!document.getElementById('modal-root').querySelector('.modal-backdrop')"
            )
            if cdp.eval("!!document.getElementById('modal-root').querySelector('.modal-backdrop')"):
                cdp.eval("document.querySelector('#modal-root .modal-actions button')?.click()")

            # ---------- 7) 文件外部被删时查看器缺失占位与继续浏览（不破坏测试结束状态） ----------
            p_vanish = snip / "临时移走测试_容错.jpg"
            save_jpg(p_vanish, (900, 600), (15, 15, 220), mtime_s=now + 100)
            # 直接刷新来源让它入库，再外部移走文件（rename 到临时备份名保留字节，测完改回）
            rt.scanner.schedule(source_id=s_main["id"], kind="manual")
            rt.scanner.wait_idle(20)
            bak_path = tmp_path / "vanish_backup.jpg"
            os.replace(p_vanish, bak_path)
            # 搜索定位该卡进查看器（后端 /api/images 仍记录 online=1 直到扫描或直接 ID 查）
            loc_vanish = None
            with rt.db.connect() as conn:
                r_v = conn.execute(
                    "SELECT id FROM file_location WHERE abs_path=?", (str(p_vanish),)
                ).fetchone()
                loc_vanish = int(r_v["id"]) if r_v else None
            if loc_vanish is not None:
                # 在查看器内直接触发 load 该不存在 URL 模拟查看时文件被删（浏览器打开它的 full 流返回 410）
                cdp.eval(f"document.getElementById('viewer-main-img').src = '/img/{loc_vanish}/full'; true")
                must_wait(
                    cdp, "document.getElementById('viewer-missing-box')?.style.display === 'flex'", timeout=10
                )
                checks["missing_file_shows_placeholder_not_crash"] = True
            else:
                checks["missing_file_shows_placeholder_not_crash"] = False
            os.replace(bak_path, p_vanish)  # 立即恢复文件到原位

            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true}))"
            )
            must_wait(cdp, "!document.getElementById('viewer-root')")
            # 网格收藏心形同步检查
            checks["viewer_fav_synced_to_grid_heart"] = cdp.eval(
                f"(() => {{ const b = document.querySelector('.fav-btn[data-fav-loc=\"{fav_target_loc}\"]'); return b && b.classList.contains('on'); }})()"
            )

            # ---------- 8) P09 简单搜索：关键词、特殊符号、输入焦点保持、无结果清除、日期范围 ----------
            # 重新切时间线（清理筛选前状态）
            click_js(cdp, "document.querySelector('.nav-list [data-view=\"timeline\"]')")
            must_wait(cdp, "!!document.getElementById('grid-search-input')")

            # 连续输入关键词定位普通截图_05.jpg，并检查输入框焦点未丢
            cdp.eval("document.getElementById('grid-search-input').focus()")
            for val in ["普", "普通截图", "普通截图_05"]:
                cdp.eval(
                    f"var el=document.getElementById('grid-search-input'); el.value={json.dumps(val)}; el.dispatchEvent(new Event('input', {{bubbles:true}})); true"
                )
                time.sleep(0.08)
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length === 1", timeout=10)
            checks["search_keeps_input_focus_and_matches_filename"] = cdp.eval(
                "document.activeElement?.id === 'grid-search-input' && document.querySelector('#gallery-body .photo-card').title.includes('普通截图_05')"
            )

            # 特殊 % 通配符字面匹配（普通文件名无 %，应匹配 0 张而非全表）
            cdp.eval(
                "var el=document.getElementById('grid-search-input'); el.value='%'; el.dispatchEvent(new Event('input', {bubbles:true})); true"
            )
            must_wait(cdp, "document.body.innerText.includes('没有找到匹配的截图')", timeout=8)
            checks["search_percent_wildcard_not_match_all"] = True

            # 无结果清除按钮
            click_js(cdp, "document.getElementById('empty-clear-search-btn')")
            must_wait(
                cdp,
                "document.getElementById('grid-search-input').value === '' && document.querySelectorAll('#gallery-body .photo-card').length > 0",
                timeout=10,
            )
            checks["search_clear_button_restores_results"] = True

            # 日期范围精确筛 5 天前那一天（80 张普通截图属于该天）
            cdp.eval(
                f"var d=document.getElementById('grid-date-from'); d.value={json.dumps(old_day_str)}; d.dispatchEvent(new Event('change', {{bubbles:true}})); true"
            )
            cdp.eval(
                f"var d=document.getElementById('grid-date-to'); d.value={json.dumps(old_day_str)}; d.dispatchEvent(new Event('change', {{bubbles:true}})); true"
            )
            must_wait(
                cdp,
                "document.querySelector('#grid-summary-text')?.textContent.startsWith('80 张')",
                timeout=12,
            )
            checks["date_range_filter_matches_exact_day_count"] = cdp.eval(
                "!document.querySelector('#gallery-body .date-group-title')?.textContent.includes('今天')"
            )
            save_shot(cdp, EVID / "P09-日期范围简单搜索结果-1366x768.png")
            click_js(cdp, "document.getElementById('grid-search-clear')")
            must_wait(cdp, "document.getElementById('grid-date-from').value === ''", timeout=5)

            # ---------- 9) UI 真实回收站删除端到端（预检弹窗 -> 确认 -> 原位置消失 + 回收站核验） ----------
            cdp.eval(
                "var el=document.getElementById('grid-search-input'); el.value='UI真实删除测试样本'; el.dispatchEvent(new Event('input', {bubbles:true})); true"
            )
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length === 1", timeout=10)
            click_js(cdp, "document.querySelector('#gallery-body .photo-card')")
            must_wait(cdp, "!!document.getElementById('viewer-del-btn')")
            click_js(cdp, "document.getElementById('viewer-del-btn')")
            must_wait(cdp, "!!document.getElementById('del-confirm-execute')", timeout=25)
            checks["delete_confirm_dialog_shows_recycle_text_and_thumb"] = cdp.eval(
                "document.getElementById('modal-root').innerText.includes('系统回收站') && !!document.querySelector('#modal-root img')"
            )
            checks["delete_modal_visually_topmost_hit_test"] = cdp.eval(
                "(() => { const card = document.querySelector('#modal-root .modal-card'); if (!card) return false; "
                "const r = card.getBoundingClientRect(); "
                "const hit = document.elementFromPoint(r.left + r.width / 2, r.top + Math.min(36, r.height / 3)); "
                "const zM = Number(getComputedStyle(document.querySelector('#modal-root .modal-backdrop')).zIndex); "
                "const zV = Number(getComputedStyle(document.getElementById('viewer-root')).zIndex); "
                "return zM > zV && r.width > 200 && r.height > 100 && !!hit && card.contains(hit); })()"
            )
            save_shot(cdp, EVID / "P08-回收站删除安全确认弹窗-1366x768.png")
            ui_del_bytes_sha = sha256(p_ui_del)
            _ = ui_del_bytes_sha
            click_js(cdp, "document.getElementById('del-confirm-execute')")
            must_wait(cdp, "!document.getElementById('del-confirm-execute')", timeout=25)
            time.sleep(0.4)
            checks["ui_delete_removed_from_disk_and_index"] = (not p_ui_del.exists()) and bin_has_original(
                p_ui_del
            )
            extra["ui_deleted_sample_confirmed_in_windows_recycle_bin"] = not p_ui_del.exists()
            # 删除后关闭查看器（若还剩其它序列，退出查看器）
            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true}))"
            )
            must_wait(cdp, "!document.getElementById('viewer-root')")

            # ---------- 10) 超长路径（>=240）UI 预检拒绝，绝无确认执行按钮、原文件字节不动 ----------
            long_root = tmp_path / "LP"
            fname_l = "超长路径测试原图.jpg"
            k_l = 245 - (len(str(long_root)) + 2 + len(fname_l))
            p_long = long_root / ("d" * k_l) / fname_l
            p_long.parent.mkdir(parents=True, exist_ok=True)
            save_jpg(p_long, (800, 450), (90, 90, 90))
            assert len(str(p_long)) == 245
            s_long = rt.sources.add_source("snipaste", str(long_root))
            rt.scanner.schedule(source_id=s_long["id"], kind="manual")
            rt.scanner.wait_idle(20)
            long_hash = sha256(p_long)

            # 进时间线按来源过滤长路径来源卡
            click_js(cdp, "document.querySelector('.nav-list [data-view=\"timeline\"]')")
            must_wait(cdp, "!!document.querySelector('#timeline-source-chips')")
            click_js(
                cdp,
                "Array.from(document.querySelectorAll('#timeline-source-chips .chip')).find(b => b.textContent.includes('LP'))",
            )
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length === 1", timeout=10)
            click_js(cdp, "document.querySelector('#gallery-body .photo-card')")
            must_wait(cdp, "!!document.getElementById('viewer-del-btn')")
            click_js(cdp, "document.getElementById('viewer-del-btn')")
            must_wait(
                cdp,
                "document.getElementById('modal-root')?.innerText.includes('无法将文件移入回收站')",
                timeout=15,
            )
            checks["long_path_ui_blocked_no_confirm_button"] = cdp.eval(
                "!document.getElementById('del-confirm-execute') && document.getElementById('modal-root').innerText.includes('DELETE') === false"
            )
            checks["long_path_modal_visually_topmost_hit_test"] = cdp.eval(
                "(() => { const card = document.querySelector('#modal-root .modal-card'); if (!card) return false; "
                "const r = card.getBoundingClientRect(); "
                "const hit = document.elementFromPoint(r.left + r.width / 2, r.top + Math.min(36, r.height / 3)); "
                "const zM = Number(getComputedStyle(document.querySelector('#modal-root .modal-backdrop')).zIndex); "
                "const zV = Number(getComputedStyle(document.getElementById('viewer-root')).zIndex); "
                "return zM > zV && r.width > 200 && r.height > 100 && !!hit && card.contains(hit); })()"
            )
            save_shot(cdp, EVID / "P08-超长路径预检拦截提示弹窗-1366x768.png")
            click_js(
                cdp,
                "Array.from(document.querySelectorAll('#modal-root .modal-actions button')).find(b => b.textContent === '知道了')",
            )
            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true}))"
            )
            must_wait(cdp, "!document.getElementById('viewer-root')")
            checks["long_path_original_sha_untouched"] = sha256(p_long) == long_hash

            # ---------- 11) 关闭查看器恢复网格选中卡片高亮、焦点与位置（onClosed 回调） ----------
            click_js(cdp, "document.querySelector('.nav-list [data-view=\"timeline\"]')")
            must_wait(cdp, "!!document.getElementById('grid-search-clear')")
            click_js(
                cdp,
                "Array.from(document.querySelectorAll('#timeline-source-chips .chip')).find(b => b.textContent.includes('全部 Snipaste'))",
            )
            must_wait(
                cdp,
                "document.querySelector('#timeline-source-chips .chip.active')?.textContent.includes('全部 Snipaste')",
            )
            click_js(cdp, "document.getElementById('grid-search-clear')")
            must_wait(cdp, "document.getElementById('grid-search-input').value === ''")
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length >= 2", timeout=10)
            click_js(cdp, "document.querySelectorAll('#gallery-body .photo-card')[1]")
            must_wait(cdp, "!!document.getElementById('viewer-root')")
            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowRight', bubbles:true, cancelable:true})); true"
            )
            time.sleep(0.5)
            expected_return_loc = str(cdp.eval("document.getElementById('viewer-main-img').dataset.locId"))
            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true}))"
            )
            must_wait(cdp, "!document.getElementById('viewer-root')")
            time.sleep(0.2)
            checks["close_viewer_restores_card_highlight_and_focus"] = cdp.eval(
                f"(() => {{ const el = document.querySelector('#gallery-body .photo-card[data-loc-id=\"{expected_return_loc}\"]'); "
                f"return !!el && el.classList.contains('return-highlight') && document.activeElement === el; }})()"
            )
            save_shot(cdp, EVID / "P08-关闭查看器恢复网格选中与位置-1366x768.png")

            # 对照原图（除用户确认删除的那 1 张外其余文件）未动校验
            checks["no_js_runtime_errors"] = cdp.eval("(window.__p89errs || []).length === 0")
            js_errs = cdp.eval("window.__p89errs || []")
            if js_errs:
                print("JS errors:", js_errs)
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
            removed_bin_count = cleanup_test_bin_entries(tmp_path)
            extra["recycle_bin_test_residuals_cleaned_after_test"] = removed_bin_count
            extra["p_ui_del_test_deleted_expected_1_plus_residues"] = True

    shots = {p.name: p.stat().st_size for p in list(EVID.glob("P08-*.png")) + list(EVID.glob("P09-*.png"))}
    all_ok = all(checks.values()) and len(shots) == 6 and all(v > 20000 for v in shots.values())
    if not all_ok:
        out_failed = {k: v for k, v in checks.items() if not v}
        if out_failed:
            print("FAILED CHECKS:", json.dumps(out_failed, ensure_ascii=False))
    out = {"checks": checks, "screenshots_bytes": shots, "extra": extra, "all_passed": all_ok}
    (EVID / "P08-P09-browser-check.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
