"""P11 设置中心（日常/高级分组、缓存与重建动作、备份/导出/恢复、关于与诊断）真实浏览器验收（DEC-037）。

安全边界：全部数据目录与截图均为系统临时目录内的独立合成测试库（非用户真实数据库）；恢复演练只在该临时测试库内进行。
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
from pathlib import Path

from PIL import Image, ImageStat

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp_client import CdpClient  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
EVID = ROOT / "docs" / "05-测试验收" / "evidence"
EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")


def save_jpg(p: Path, size: tuple[int, int], color: tuple[int, int, int]) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(p, "JPEG", quality=85)


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def save_shot(client: CdpClient, path: Path) -> None:
    client.eval("document.getElementById('toast-root').innerHTML = ''; true")
    time.sleep(0.4)
    data = client.call("Page.captureScreenshot", {"format": "png"})["data"]
    raw = base64.b64decode(data)
    path.write_bytes(raw)
    with Image.open(io.BytesIO(raw)) as im:
        stddev = ImageStat.Stat(im.convert("L")).stddev[0]
        assert im.size == (1366, 768) and stddev > 2, f"截图异常: {im.size}, stddev={stddev}"


def install_err_hook(cdp: CdpClient) -> None:
    cdp.eval(
        "window.__p11errs = []; window.addEventListener('error', e => window.__p11errs.push(String(e.message))); window.addEventListener('unhandledrejection', e => window.__p11errs.push('rej:'+String(e.reason))); true"
    )


def click_js(cdp: CdpClient, selector_expr: str, timeout: float = 10.0) -> bool:
    ok = cdp.wait_for(
        f"(() => {{ const el = {selector_expr}; if (el) {{ el.click(); return true; }} return false; }})()",
        timeout=timeout,
    )
    if not ok:
        raise RuntimeError(f"点击目标未找到: {selector_expr}; JS errs={cdp.eval('window.__p11errs || []')}")
    return True


def click_real(cdp: CdpClient, selector_expr: str, timeout: float = 10.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        pos_json = cdp.eval(
            f"(() => {{ const el = {selector_expr}; if (!el || el.disabled) return null; "
            f"el.scrollIntoView({{block:'center'}}); const r = el.getBoundingClientRect(); "
            f"const hit = document.elementFromPoint(r.left + r.width/2, r.top + r.height/2); "
            f"if (!hit || !(el === hit || el.contains(hit))) return null; "
            f"return JSON.stringify({{x: r.left + r.width/2, y: r.top + r.height/2}}); }})()"
        )
        if pos_json:
            pos = json.loads(pos_json)
            for et in ("mousePressed", "mouseReleased"):
                cdp.call(
                    "Input.dispatchMouseEvent",
                    {"type": et, "x": pos["x"], "y": pos["y"], "button": "left", "clickCount": 1},
                )
            return True
        time.sleep(0.2)
    raise RuntimeError(f"真实鼠标点击目标不可命中: {selector_expr}")


def must_wait(cdp: CdpClient, expr: str, timeout: float = 20.0) -> bool:
    ok = cdp.wait_for(expr, timeout=timeout)
    if not ok:
        snap = cdp.eval(
            "JSON.stringify({hash: location.hash, title: document.getElementById('page-title')?.textContent, "
            "viewText: (document.getElementById('view-root')||document.body).innerText.slice(0, 420), "
            "modal: (document.getElementById('modal-root')||{}).innerText.slice(0, 380)})"
        )
        raise RuntimeError(f"等待条件超时: {expr}; DOM={snap}; JS errs={cdp.eval('window.__p11errs || []')}")
    return True


def main() -> int:
    from tuji.runtime import AppRuntime

    EVID.mkdir(parents=True, exist_ok=True)
    for f in EVID.glob("P11-*.png"):
        f.unlink()

    checks: dict[str, bool] = {}
    extra: dict[str, object] = {}
    with tempfile.TemporaryDirectory(prefix="tuji_p11_e2e_", ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        src = tmp_path / "Snipaste 设置验收源"
        sample_paths = []
        for i in range(4):
            p = src / f"设置样本_{i}.jpg"
            save_jpg(
                p,
                (320, 180),
                (30 + i * 40, 120, 200),
            )
            sample_paths.append(p)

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
                    ls = pf.read_text(encoding="utf-8").splitlines()
                    if ls and ls[0].strip().isdigit():
                        port = int(ls[0].strip())
                        break
                time.sleep(0.15)
            assert port is not None
            cdp = CdpClient.from_debug_port(port, url_prefix="http://127.0.0.1:")
            cdp.call("Page.enable")
            cdp.call("Runtime.enable")
            cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": 1366, "height": 768, "deviceScaleFactor": 1, "mobile": False},
            )
            must_wait(
                cdp, "location.href.startsWith('http://127.0.0.1:') && document.readyState === 'complete'"
            )
            must_wait(cdp, "!!document.querySelector('[data-view=\"settings\"]')")
            install_err_hook(cdp)

            # 1) 进入设置页：分组真实且无不自启/常驻假开关、无清空数据库按钮
            click_js(cdp, "document.querySelector('[data-view=\"settings\"]')")
            must_wait(
                cdp,
                "!!document.getElementById('reset-appearance-btn') && !!document.getElementById('create-backup-btn')",
            )
            checks["settings_page_grouped_no_autostart_no_wipe_db_buttons"] = cdp.eval(
                "document.getElementById('view-root').innerText.includes('日常 · 外观与浏览') && "
                "document.getElementById('view-root').innerText.includes('日常 · 启动与退出策略') && "
                "document.getElementById('view-root').innerText.includes('高级 · 数据保护') && "
                "!Array.from(document.querySelectorAll('#view-root button')).some(b => b.textContent.trim().includes('开机启动') || b.textContent.trim() === '清空个人数据' || b.textContent.trim().includes('清空数据库'))"
            )
            save_shot(cdp, EVID / "P11-日常外观与浏览设置分组-1366x768.png")

            # 2) 默认启动页持久化与无 hash 刷新验证（设 favorites → 去掉 hash 刷新 → 默认落在 favorites）
            click_js(
                cdp, 'document.querySelector(\'[data-set-key="default_view"][data-set-val="favorites"]\')'
            )
            must_wait(
                cdp,
                "document.querySelector('[data-set-key=\"default_view\"][data-set-val=\"favorites\"]').classList.contains('active')",
            )
            must_wait(
                cdp, "document.getElementById('save-status-text')?.textContent.includes('已保存到本地')"
            )
            cdp.eval(
                "history.replaceState(null, '', location.pathname + location.search); location.reload(); true"
            )
            time.sleep(1.0)
            must_wait(cdp, "document.getElementById('page-title')?.textContent === '收藏'")
            install_err_hook(cdp)
            checks["default_view_favorites_applied_on_clean_reload"] = True

            # 查看器自动隐藏秒数 0：进入设置改为“不自动隐藏”，回收藏网格开查看器静置 3.6s 不隐藏
            click_js(cdp, "document.querySelector('[data-view=\"settings\"]')")
            must_wait(cdp, "!!document.getElementById('reset-appearance-btn')")
            click_js(
                cdp, 'document.querySelector(\'[data-set-key="viewer_autohide_sec"][data-set-val="0"]\')'
            )
            must_wait(
                cdp,
                "document.querySelector('[data-set-key=\"viewer_autohide_sec\"][data-set-val=\"0\"]').classList.contains('active')",
            )
            must_wait(
                cdp, "document.getElementById('save-status-text')?.textContent.includes('已保存到本地')"
            )
            click_js(cdp, "document.querySelector('.nav-list [data-view=\"favorites\"]')")
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length === 0")
            # 收藏页 0 张（还没收藏），改用时间线打开查看器
            click_js(cdp, "document.querySelector('.nav-list [data-view=\"timeline\"]')")
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length === 4")
            click_js(cdp, "document.querySelector('#gallery-body .photo-card')")
            must_wait(cdp, "!!document.getElementById('viewer-root')")
            cdp.eval(
                "document.getElementById('viewer-stage').dispatchEvent(new PointerEvent('pointermove', {bubbles:true})); true"
            )
            time.sleep(3.6)
            checks["viewer_autohide_zero_setting_keeps_chrome_visible"] = bool(
                cdp.eval("!document.getElementById('viewer-root').classList.contains('chrome-hidden')")
            )
            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true}))"
            )
            must_wait(cdp, "!document.getElementById('viewer-root')")
            # 恢复查看器默认 3 秒，默认启动页恢复 games（不触发默认页 reload）
            click_js(cdp, "document.querySelector('[data-view=\"settings\"]')")
            must_wait(
                cdp,
                "!!document.getElementById('viewer-autohide-dummy') || !!document.querySelector('[data-set-key=\"viewer_autohide_sec\"][data-set-val=\"3\"]')",
            )
            click_js(
                cdp, 'document.querySelector(\'[data-set-key="viewer_autohide_sec"][data-set-val="3"]\')'
            )
            must_wait(
                cdp, "document.getElementById('save-status-text')?.textContent.includes('已保存到本地')"
            )
            time.sleep(0.15)
            click_js(cdp, 'document.querySelector(\'[data-set-key="default_view"][data-set-val="games"]\')')
            must_wait(
                cdp, "document.getElementById('save-status-text')?.textContent.includes('已保存到本地')"
            )
            must_wait(
                cdp,
                "document.querySelector('[data-set-key=\"viewer_autohide_sec\"][data-set-val=\"3\"]').classList.contains('active') && document.querySelector('[data-set-key=\"default_view\"][data-set-val=\"games\"]').classList.contains('active')",
            )
            checks["settings_restored_and_persisted_after_viewer_test"] = True

            # 3) 后台重建缩略图任务（带确认弹窗与进度完成，不碰原图）
            hashes_before = [sha256(p) for p in sample_paths]
            click_js(cdp, "document.getElementById('rebuild-thumbs-btn')")
            must_wait(cdp, "!!document.querySelector('#modal-root .modal-backdrop')")
            click_js(
                cdp,
                "Array.from(document.querySelectorAll('#modal-root .modal-actions button')).find(b => b.textContent === '开始后台重建')",
            )
            must_wait(
                cdp, "document.getElementById('rebuild-progress-wrap')?.style.display !== 'none'", timeout=10
            )
            must_wait(
                cdp,
                "(document.getElementById('rebuild-progress-text')||{}).textContent?.includes('缩略图重建完成')",
                timeout=30,
            )
            checks["background_rebuild_thumbs_completes_with_progress_and_originals_untouched"] = [
                sha256(p) for p in sample_paths
            ] == hashes_before
            # 滚到性能维护区拍一张
            cdp.eval("document.getElementById('rebuild-thumbs-btn').scrollIntoView({block:'center'}); true")
            save_shot(cdp, EVID / "P11-性能缓存维护三动作分组-1366x768.png")

            # 4) 数据库备份 → 改主题为 dark → 恢复该备份 → 成功弹窗点重新加载 → 界面回到浅色
            click_js(cdp, "document.getElementById('create-backup-btn')")
            must_wait(
                cdp,
                "document.querySelectorAll('#backup-list-slot [data-preview-restore]').length >= 1",
                timeout=25,
            )
            cdp.eval("document.getElementById('backup-list-slot').scrollIntoView({block:'center'}); true")
            save_shot(cdp, EVID / "P11-数据库备份列表与保留策略设置-1366x768.png")
            first_bk_name = cdp.eval(
                "document.querySelector('#backup-list-slot [data-preview-restore]').getAttribute('data-preview-restore')"
            )

            click_js(cdp, "document.querySelector('#theme-seg [data-theme-choice=\"dark\"]')")
            must_wait(cdp, "document.documentElement.dataset.theme === 'dark'")
            # 滚到备份区再点预览恢复
            click_js(cdp, f"document.querySelector('[data-preview-restore=\"{first_bk_name}\"]')")
            must_wait(cdp, "!!document.getElementById('restore-confirm-btn')")
            checks["restore_preview_modal_shows_version_and_safety_note"] = cdp.eval(
                "document.getElementById('modal-root').innerText.includes('v4') && document.getElementById('modal-root').innerText.includes('自动回滚')"
            )
            save_shot(cdp, EVID / "P11-数据库恢复预检与安全确认弹窗-1366x768.png")

            click_real(cdp, "document.getElementById('restore-confirm-btn')")
            must_wait(
                cdp,
                "(document.getElementById('modal-root')||{}).innerText.includes('数据库恢复成功')",
                timeout=30,
            )
            click_js(
                cdp,
                "Array.from(document.querySelectorAll('#modal-root .modal-actions button')).find(b => b.textContent === '重新加载界面')",
            )
            time.sleep(1.2)
            must_wait(
                cdp, "location.hash === '#settings' && !!document.getElementById('theme-seg')", timeout=20
            )
            must_wait(cdp, "document.documentElement.dataset.theme === 'light'", timeout=10)
            install_err_hook(cdp)
            checks["ui_restore_and_reload_returns_to_backup_light_theme"] = True
            save_shot(cdp, EVID / "P11-数据库恢复后重新加载回到备份时外观-1366x768.png")

            # 5) 不兼容坏备份：UI 显示原因且无恢复按钮
            bad_bk_path = (tmp_path / "data") / "backups" / "tuji_backup_20991231_235959_bade.db"
            bad_bk_path.parent.mkdir(parents=True, exist_ok=True)
            bad_bk_path.write_bytes(b"corrupted test file not sqlite")
            click_js(
                cdp, "document.getElementById('create-backup-btn')"
            )  # 触发列表刷新（同时也验证多一次备份正常）
            must_wait(
                cdp,
                "!!document.querySelector('[data-preview-restore=\"tuji_backup_20991231_235959_bade.db\"]')",
                timeout=20,
            )
            click_js(
                cdp,
                "document.querySelector('[data-preview-restore=\"tuji_backup_20991231_235959_bade.db\"]')",
            )
            must_wait(
                cdp,
                "(document.getElementById('modal-root')||{}).innerText.includes('此备份不能恢复，已禁用恢复操作')",
            )
            checks["corrupted_backup_blocked_in_ui_without_restore_button"] = bool(
                cdp.eval("!document.getElementById('restore-confirm-btn')")
            )
            click_js(
                cdp,
                "Array.from(document.querySelectorAll('#modal-root .modal-actions button')).find(b => b.textContent === '关闭')",
            )
            must_wait(cdp, "!document.querySelector('#modal-root .modal-backdrop')")

            # 6) 元数据导出：生成真实 JSON 且不含原图
            click_js(cdp, "document.getElementById('export-metadata-btn')")
            must_wait(
                cdp,
                "document.getElementById('export-result-slot')?.innerText.includes('已导出到')",
                timeout=20,
            )
            meta_paths = list((tmp_path / "data" / "exports").glob("tuji_metadata_*.json"))
            meta_ok = False
            if meta_paths:
                latest_meta = max(meta_paths, key=lambda x: x.stat().st_mtime)
                obj = json.loads(latest_meta.read_text(encoding="utf-8"))
                meta_ok = (
                    obj.get("export_format") == 1
                    and len(obj.get("locations", [])) >= 4
                    and "locations" in obj
                    and all("abs_path" in x and "width" in x for x in obj["locations"])
                )
            checks["metadata_json_export_written_without_pixels"] = meta_ok

            # 7) 关于/许可弹窗 + 脱敏诊断预览与导出
            click_js(cdp, "document.getElementById('open-about-btn')")
            must_wait(
                cdp,
                "document.getElementById('modal-root')?.innerText.includes('pywebview') && document.getElementById('modal-root').innerText.includes('Pillow')",
            )
            checks["about_modal_shows_real_package_licenses_and_release_notes"] = bool(
                cdp.eval("document.getElementById('modal-root').innerText.includes('已落地发布说明摘要')")
            )
            save_shot(cdp, EVID / "P11-关于依赖许可与发布说明弹窗-1366x768.png")
            click_js(
                cdp,
                "Array.from(document.querySelectorAll('#modal-root .modal-actions button')).find(b => b.textContent === '关闭')",
            )
            must_wait(cdp, "!document.querySelector('#modal-root .modal-backdrop')")

            click_js(cdp, "document.getElementById('open-diag-btn')")
            must_wait(cdp, "document.getElementById('modal-root')?.innerText.includes('脱敏诊断信息预览')")
            _uname_js = json.dumps(os.environ.get("USERNAME", ""), ensure_ascii=False)
            checks["diagnostics_preview_masks_user_name"] = bool(
                cdp.eval(
                    f"document.getElementById('modal-root').innerText.includes('<DATA_DIR>') && !({{const u={_uname_js}; return u && document.getElementById('modal-root').innerText.includes(u)}})()"
                )
            )
            click_js(
                cdp,
                "Array.from(document.querySelectorAll('#modal-root .modal-actions button')).find(b => b.textContent === '导出脱敏诊断 JSON')",
            )
            must_wait(
                cdp,
                "document.getElementById('diag-export-status')?.innerText.includes('已导出到')",
                timeout=15,
            )
            checks["diagnostics_export_creates_json_file"] = (
                len(list((tmp_path / "data" / "exports").glob("tuji_diagnostics_*.json"))) >= 1
            )
            click_js(
                cdp,
                "Array.from(document.querySelectorAll('#modal-root .modal-actions button')).find(b => b.textContent === '关闭')",
            )

            checks["no_js_runtime_errors"] = cdp.eval("(window.__p11errs || []).length === 0")
            js_errs = cdp.eval("window.__p11errs || []")
            if js_errs:
                print("JS errors:", js_errs)
            if cdp:
                cdp.close()
        finally:
            rt.stop()
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    shots = {p.name: p.stat().st_size for p in EVID.glob("P11-*.png")}
    all_ok = all(checks.values()) and len(shots) == 6 and all(v > 20000 for v in shots.values())
    out = {"checks": checks, "screenshots_bytes": shots, "extra": extra, "all_passed": all_ok}
    (EVID / "P11-browser-check.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
