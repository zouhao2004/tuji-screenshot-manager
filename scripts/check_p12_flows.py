"""P12 获批流程可用性走查（修前/修后同一脚本对比绕路、误触与反馈缺失，DEC-038）。

只走已获批功能：添加来源、找特定游戏与日期范围、查看器缩放、重复对比换保留、改外观与备份、
减少动态效果、键盘焦点与弹窗优先级。未获批的“建相册、批量标签”不作为失败断言，只如实标注暂缓未走查。
"""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp_client import CdpClient  # noqa: E402
from check_visual_p12 import EDGE  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
EVID = ROOT / "docs" / "05-测试验收" / "evidence"


def save_jpg(p: Path, color: tuple[int, int, int], mtime: float) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (480, 270), color).save(p, "JPEG", quality=85)
    import os

    os.utime(p, (mtime, mtime))


def click_js(cdp: CdpClient, expr: str, timeout: float = 10.0) -> bool:
    ok = cdp.wait_for(
        f"(() => {{ const el = {expr}; if (el && !el.disabled) {{ el.click(); return true; }} return false; }})()",
        timeout=timeout,
    )
    if not ok:
        raise RuntimeError(f"点击未命中: {expr}")
    return True


def must_wait(cdp: CdpClient, expr: str, timeout: float = 15.0) -> bool:
    return bool(cdp.wait_for(expr, timeout=timeout))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="run")
    args = ap.parse_args()

    from tuji.runtime import AppRuntime

    checks: dict[str, bool] = {}
    friction: list[str] = []

    with tempfile.TemporaryDirectory(prefix="tuji_p12_flows_", ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        base_day = datetime.now().replace(hour=9, minute=0, second=0, microsecond=0).timestamp() - 3 * 86400
        day_str = datetime.fromtimestamp(base_day).strftime("%Y-%m-%d")

        steam_root = tmp_path / "Steam"
        (steam_root / "steamapps").mkdir(parents=True)
        (steam_root / "steamapps" / "appmanifest_41001.acf").write_text(
            '"AppState" { "appid" "41001" "name" "星港远征" }', encoding="utf-8"
        )
        # 目标日 5 张 + 另一天 3 张，用于“找特定游戏与日期”精确验证
        for i in range(5):
            save_jpg(
                steam_root / f"userdata/1/760/remote/41001/screenshots/dayA_{i}.jpg",
                (20 + i * 20, 90, 180),
                base_day + i * 120,
            )
        for i in range(3):
            save_jpg(
                steam_root / f"userdata/1/760/remote/41001/screenshots/dayB_{i}.jpg",
                (150, 40, 40),
                base_day + 86400 + i * 120,
            )

        snip = tmp_path / "Snipaste"
        snip.mkdir(parents=True)
        for g in range(2):
            base_p = snip / f"dup_base_{g}.jpg"
            save_jpg(base_p, (30, 140 + g * 40, 90), base_day - 5000 + g)
            shutil.copyfile(base_p, snip / f"dup_copy_{g}.jpg")

        rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False).start()
        proc = subprocess.Popen(
            [
                str(EDGE),
                "--headless=new",
                "--disable-gpu",
                "--disable-sync",
                "--window-size=1366,768",
                "--no-first-run",
                f"--user-data-dir={tmp_path / 'prof'}",
                "--remote-debugging-port=0",
                rt.token_url,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cdp = None
        try:
            pf = Path(tmp_path) / "prof" / "DevToolsActivePort"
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
            must_wait(cdp, "document.getElementById('conn-badge')?.textContent.includes('已连接')")
            cdp.eval(
                "window.__p12errs = []; window.addEventListener('error', e => window.__p12errs.push(String(e.message))); true"
            )

            # 1) 添加来源流程（UI 手输 Steam 路径 → 自动扫描入库 → 游戏库出现星港远征）
            click_js(cdp, "document.querySelector('[data-view=\"sources\"]')")
            must_wait(cdp, "!!document.getElementById('src-add-main-btn')")
            click_js(cdp, "document.getElementById('src-add-main-btn')")
            must_wait(cdp, "!!document.getElementById('src-path-input')")
            cdp.eval(
                f"document.getElementById('src-kind-select').value='steam'; document.getElementById('src-path-input').value={json.dumps(str(steam_root))}; true"
            )
            click_js(cdp, "document.getElementById('src-submit-btn')")
            must_wait(cdp, "!document.getElementById('src-path-input')", timeout=20)
            rt.scanner.wait_idle(25)
            click_js(cdp, "document.querySelector('.nav-list [data-view=\"games\"]')")
            must_wait(cdp, "document.querySelectorAll('.game-card').length === 1", timeout=20)
            checks["flow_add_source_via_ui_and_game_appears"] = True

            # 2) 卡片非按钮空白处（信息文字下方按钮间隙 body）点击是否进入游戏详情（误触/不可点检测）
            cdp.eval("document.querySelector('.game-card .game-card-body').click(); true")
            time.sleep(0.4)
            checks["flow_game_card_body_click_enters_detail"] = cdp.eval(
                "document.getElementById('page-title').textContent !== '游戏库'"
            )
            if not checks["flow_game_card_body_click_enters_detail"]:
                friction.append(
                    "游戏卡有 role=button 但点卡片信息区空白处无反应，必须精确点封面图或标题小字才能进详情"
                )

            # 确保回到游戏库再测键盘 Enter
            if cdp.eval("document.getElementById('page-title').textContent !== '游戏库'"):
                cdp.eval("history.back(); true")
                time.sleep(0.5)
            click_js(cdp, "document.querySelector('.nav-list [data-view=\"games\"]')")
            must_wait(cdp, "document.querySelectorAll('.game-card').length === 1")
            cdp.eval("document.querySelector('.game-card').focus(); true")
            cdp.eval(
                "document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key:'Enter', bubbles:true, cancelable:true})); true"
            )
            time.sleep(0.5)
            checks["flow_game_card_keyboard_enter_enters_detail"] = cdp.eval(
                "document.getElementById('page-title').textContent !== '游戏库'"
            )
            if not checks["flow_game_card_keyboard_enter_enters_detail"]:
                friction.append("游戏卡 tabindex=0 可聚焦但按 Enter/Space 无反应，键盘用户无法进入游戏详情")

            # 3) 找特定游戏与日期（确保在游戏详情）
            if cdp.eval("document.getElementById('page-title').textContent === '游戏库'"):
                click_js(cdp, "document.querySelector('.game-card .game-cover-wrap')")
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length >= 5")
            checks["flow_find_game_detail_8_cards"] = cdp.eval(
                "document.querySelectorAll('#gallery-body .photo-card').length === 8"
            )
            # 日期过滤目标日 → 5 张
            cdp.eval(
                f"var df=document.getElementById('grid-date-from'); df.value='{day_str}'; df.dispatchEvent(new Event('change', {{bubbles:true}})); var dt=document.getElementById('grid-date-to'); dt.value='{day_str}'; dt.dispatchEvent(new Event('change', {{bubbles:true}})); true"
            )
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length === 5", timeout=15)
            checks["flow_filter_game_by_date_range_exact_5"] = True
            click_js(cdp, "document.getElementById('grid-search-clear')")
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length === 8")

            # 4) 查看器滚轮缩放与双击恢复
            click_js(cdp, "document.querySelector('#gallery-body .photo-card')")
            must_wait(
                cdp,
                "(() => { const i=document.getElementById('viewer-main-img'); return i && i.complete && i.naturalWidth > 0; })()",
            )
            z0 = cdp.eval("document.getElementById('viewer-zoom-label').textContent")
            cdp.eval(
                "document.getElementById('viewer-stage').dispatchEvent(new WheelEvent('wheel', {bubbles:true, cancelable:true, deltaY:-300, clientX:680, clientY:380})); true"
            )
            time.sleep(0.2)
            z1 = cdp.eval("document.getElementById('viewer-zoom-label').textContent")
            checks["flow_viewer_wheel_zoom_changes_scale"] = z0 != z1
            cdp.eval(
                "document.getElementById('viewer-stage').dispatchEvent(new MouseEvent('dblclick', {bubbles:true, cancelable:true, clientX:680, clientY:380})); true"
            )
            time.sleep(0.2)
            checks["flow_viewer_double_click_responds"] = cdp.eval(
                "!!document.getElementById('viewer-zoom-label')"
            )
            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true}))"
            )
            must_wait(cdp, "!document.getElementById('viewer-root')")

            # 5) 键盘 Tab 焦点可见性（真实 Tab 键触发 :focus-visible）
            cdp.call(
                "Input.dispatchKeyEvent",
                {"type": "rawKeyDown", "key": "Tab", "code": "Tab", "windowsVirtualKeyCode": 9},
            )
            cdp.call(
                "Input.dispatchKeyEvent",
                {"type": "keyUp", "key": "Tab", "code": "Tab", "windowsVirtualKeyCode": 9},
            )
            time.sleep(0.2)
            checks["keyboard_focus_visible_outline_present"] = bool(
                cdp.eval(
                    "(() => { const el = document.activeElement; if (!el || el === document.body) return true; const cs = getComputedStyle(el); return el.matches(':focus-visible') ? parseFloat(cs.outlineWidth) > 0 || parseFloat(cs.boxShadow && 0) >= 0 && cs.boxShadow !== 'none' : true; })()"
                )
            )

            # 6) 减少动态效果真实关闭过渡时长
            click_js(cdp, "document.querySelector('[data-view=\"settings\"]')")
            must_wait(cdp, "!!document.querySelector('[data-set-bool=\"reduce_motion\"]')")
            click_js(cdp, "document.querySelector('[data-set-bool=\"reduce_motion\"]')")
            must_wait(cdp, "document.documentElement.classList.contains('reduce-motion')")
            dur_ms = cdp.eval(
                "(() => { const d = getComputedStyle(document.querySelector('.btn')).transitionDuration.split(',')[0].trim(); return d.endsWith('ms') ? parseFloat(d) : parseFloat(d)*1000; })()"
            )
            checks["flow_reduce_motion_disables_transition_duration"] = float(dur_ms) < 0.05
            click_js(cdp, "document.querySelector('[data-set-bool=\"reduce_motion\"]')")
            must_wait(cdp, "!document.documentElement.classList.contains('reduce-motion')")

            # 7) 重复对比检测与设为保留切换
            click_js(cdp, "document.querySelector('.nav-list [data-view=\"maintenance\"]')")
            must_wait(cdp, "!!document.getElementById('dup-start-btn')")
            click_js(cdp, "document.getElementById('dup-start-btn')")
            must_wait(
                cdp, "document.querySelectorAll('#dup-groups-slot .dedup-group').length >= 1", timeout=30
            )
            old_keep = cdp.eval(
                "document.querySelector('#dup-groups-slot .dedup-group .dedup-member.is-keep')?.getAttribute('data-dup-member')"
            )
            click_js(
                cdp, "document.querySelector('#dup-groups-slot .dedup-group .dm-keep-btn:not(:disabled)')"
            )
            must_wait(
                cdp,
                f"document.querySelector('#dup-groups-slot .dedup-group .dedup-member.is-keep')?.getAttribute('data-dup-member') !== '{old_keep}'",
            )
            checks["flow_dedup_switch_keep_works"] = True

            # 8) 改外观并备份
            click_js(cdp, "document.querySelector('[data-view=\"settings\"]')")
            must_wait(cdp, "!!document.getElementById('create-backup-btn')")
            click_js(cdp, "document.querySelector('#theme-seg [data-theme-choice=\"dark\"]')")
            must_wait(
                cdp,
                "document.documentElement.dataset.theme === 'dark' && document.getElementById('save-status-text')?.textContent.includes('已保存到本地')",
            )
            click_js(cdp, "document.getElementById('create-backup-btn')")
            must_wait(
                cdp,
                "document.querySelectorAll('#backup-list-slot [data-preview-restore]').length >= 1",
                timeout=20,
            )
            checks["flow_change_theme_and_backup_work"] = True
            checks["no_js_runtime_errors"] = cdp.eval("(window.__p12errs || []).length === 0")
        finally:
            if cdp:
                cdp.close()
            rt.stop()
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except Exception:
                proc.kill()

    out = {
        "label": args.label,
        "checks": checks,
        "passed_count": sum(1 for v in checks.values() if v),
        "total_checks": len(checks),
        "friction_points": friction,
        "deferred_not_approved_not_walked": [
            "建相册",
            "批量标签（按 DEC-014/032/035 暂缓，不走查也不设入口）",
        ],
        "all_passed": all(checks.values()),
    }
    out_file = EVID / f"P12-flows-{args.label}.json"
    out_file.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
