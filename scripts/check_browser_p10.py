"""P10 智能整理（完全重复、空间统计、失效重关联与有限回收站清理）真实浏览器验收（DEC-034 / DEC-035）。

安全边界：
- 全部样本为系统临时目录内的合成 PNG；只对 1 张专用副本（组A_副本乙.png）做真实 UI 勾选确认入回收站，
  测试期间用 Python 端只读核验其进入 Windows 回收站，finally 中精确清理原始目录属于本测试临时根的回收站残留，
  确认清理后该前缀残留为 0，绝不触碰用户原有回收站条目。
"""

import base64
import hashlib
import io
import json
import os
import shutil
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


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def save_png(path: Path, size: tuple[int, int], color: tuple[int, int, int], mtime_s: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, "PNG")
    os.utime(path, (mtime_s, mtime_s))


def save_shot(client: CdpClient, path: Path) -> None:
    time.sleep(0.35)
    data = client.call("Page.captureScreenshot", {"format": "png"})["data"]
    raw = base64.b64decode(data)
    path.write_bytes(raw)
    with Image.open(io.BytesIO(raw)) as im:
        stddev = ImageStat.Stat(im.convert("L")).stddev[0]
        assert im.size == (1366, 768) and stddev > 2, f"截图异常: {im.size}, stddev={stddev}"


def click_js(cdp: CdpClient, selector_expr: str, timeout: float = 10.0) -> bool:
    ok = cdp.wait_for(
        f"(() => {{ const el = {selector_expr}; if (el) {{ el.click(); return true; }} return false; }})()",
        timeout=timeout,
    )
    if not ok:
        raise RuntimeError(f"点击目标未找到: {selector_expr}; JS errs={cdp.eval('window.__p10errs || []')}")
    return True


def click_real(cdp: CdpClient, selector_expr: str, timeout: float = 10.0) -> bool:
    """真实 CDP 鼠标事件点击：先滚入视口，再验证坐标命中元素，最后派发 press/release。"""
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
            cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": pos["x"], "y": pos["y"]})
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
            "JSON.stringify({viewText: (document.getElementById('view-root')||document.body).innerText.slice(0, 500), "
            "modal: (document.getElementById('modal-root')||{}).innerText.slice(0, 400)})"
        )
        raise RuntimeError(f"等待条件超时: {expr}; DOM={snap}; JS errs={cdp.eval('window.__p10errs || []')}")
    return True


def bin_has_original_fast(orig_abs: Path) -> bool:
    from tuji.trash_guard import ShellRecycleBinReader

    rb = ShellRecycleBinReader()
    root_rb = os.path.normcase(os.path.normpath(rb._recycle_root()))
    target = os.path.normcase(os.path.normpath(str(orig_abs)))
    for sub in os.listdir(root_rb):
        sp = os.path.join(root_rb, sub)
        try:
            names = os.listdir(sp)
        except OSError:
            continue
        for n in names:
            if n.startswith("$R"):
                try:
                    orig = rb._parse_i_original_path(os.path.join(sp, n))
                except Exception:
                    orig = None
                if orig and os.path.normcase(os.path.normpath(orig)) == target:
                    return True
    return False


def cleanup_test_bin_entries(tmp_root: Path) -> tuple[int, int]:
    """只清理原始路径属于 tmp_root 的回收站条目；返回 (本次清理数, 清理后剩余数)。"""
    from tuji.trash_guard import ShellRecycleBinReader

    rb = ShellRecycleBinReader()
    root_rb = os.path.normcase(os.path.normpath(rb._recycle_root()))
    prefix = os.path.normcase(os.path.normpath(str(tmp_root))) + os.sep

    def scan_once() -> list[str]:
        found = []
        for sub in os.listdir(root_rb):
            sp = os.path.join(root_rb, sub)
            try:
                names = os.listdir(sp)
            except OSError:
                continue
            for n in names:
                if n.startswith("$R"):
                    rp = os.path.join(sp, n)
                    try:
                        orig = rb._parse_i_original_path(rp)
                    except Exception:
                        orig = None
                    if orig and os.path.normcase(os.path.normpath(orig)).startswith(prefix):
                        found.append(rp)
        return found

    targets = scan_once()
    removed = 0
    for rp in targets:
        ip = os.path.join(os.path.dirname(rp), "$I" + os.path.basename(rp)[2:])
        try:
            if os.path.exists(rp):
                os.remove(rp)
            if os.path.exists(ip):
                os.remove(ip)
            removed += 1
        except OSError:
            pass
    remaining = len(scan_once())
    return removed, remaining


def main() -> int:
    from tuji.runtime import AppRuntime

    EVID.mkdir(parents=True, exist_ok=True)
    for f in EVID.glob("P10-*.png"):
        f.unlink()

    checks: dict[str, bool] = {}
    extra: dict[str, object] = {}
    with tempfile.TemporaryDirectory(prefix="tuji_p10_e2e_", ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        now = time.time()
        src = tmp_path / "Snipaste 整理验收目录"

        # 重复组 X：3 个独立物理副本 + 1 个指向保留原图的硬链接别名（共 4 个位置、3 个物理簇）
        p_keep = src / "组A_保留.png"
        save_png(p_keep, (640, 360), (20, 110, 200), now - 5000)
        p_c1 = src / "组A_副本甲.png"
        shutil.copyfile(p_keep, p_c1)
        os.utime(p_c1, (now - 4000, now - 4000))
        p_c2 = src / "组A_副本乙.png"
        shutil.copyfile(p_keep, p_c2)
        os.utime(p_c2, (now - 3000, now - 3000))
        p_hl = src / "组A_链接.png"
        os.link(p_keep, p_hl)

        # 重复组 Y（供外部变动过期标记测试）
        p_y1 = src / "组B_保留原图.png"
        save_png(p_y1, (500, 300), (220, 60, 40), now - 2500)
        p_y2 = src / "组B_外部变动副本.png"
        shutil.copyfile(p_y1, p_y2)
        os.utime(p_y2, (now - 2400, now - 2400))

        # 纯硬链接对（内容 Z 唯一 → 进入 alias_groups 而非独立重复组）
        p_z1 = src / "纯链接_主.png"
        save_png(p_z1, (300, 200), (60, 170, 80), now - 2000)
        p_z2 = src / "纯链接_别名.png"
        os.link(p_z1, p_z2)

        # 供重关联测试的原图 + 同字节参照（使其大小预筛命中，进入哈希缓存）
        p_move_old = src / "外部移动_旧名.png"
        save_png(p_move_old, (720, 405), (130, 80, 170), now - 1500)
        p_move_ref = src / "外部移动_同内容参照.png"
        shutil.copyfile(p_move_old, p_move_ref)
        os.utime(p_move_ref, (now - 1400, now - 1400))
        p_unique = src / "完全独立唯一图.png"
        save_png(p_unique, (888, 500), (12, 18, 230), now - 1000)

        # 单独离线来源（添加并扫描后把目录改名模拟离线）
        off_src_dir = tmp_path / "离线来源目录"
        p_off_file = off_src_dir / "离线目录里的截图.png"
        save_png(p_off_file, (320, 180), (90, 90, 90), now - 800)

        rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False).start()
        rt.sources.add_source("snipaste", str(src))
        rt.sources.add_source("snipaste", str(off_src_dir))
        rt.scanner.schedule(source_id=None, kind="manual")
        assert rt.scanner.wait_idle(30)
        off_dir_moved = tmp_path / "离线来源目录_盘未连接"
        os.replace(off_src_dir, off_dir_moved)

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
        bin_removed = 0
        bin_remaining = -1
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
            must_wait(cdp, "!!document.querySelector('.nav-list [data-view=\"maintenance\"]')")
            cdp.eval(
                "window.__p10errs = []; window.addEventListener('error', e => window.__p10errs.push(String(e.message))); window.addEventListener('unhandledrejection', e => window.__p10errs.push('rej:'+String(e.reason))); true"
            )

            cdp.eval(
                "window.__gx = () => Array.from(document.querySelectorAll('.dedup-group')).find(g => g.innerText.includes('组A_保留.png')); true"
            )

            # ---------- 1) 进入重复与空间页：初始真实空报告，无相似/假入口 ----------
            click_js(cdp, "document.querySelector('.nav-list [data-view=\"maintenance\"]')")
            must_wait(cdp, "!!document.getElementById('dup-start-btn')")
            must_wait(
                cdp,
                "(document.getElementById('dup-groups-slot')||{}).innerText?.includes('还没有重复检测报告')",
            )
            checks["page_has_3_real_tabs_no_similar_or_batch_ui"] = cdp.eval(
                "document.querySelectorAll('[data-mtab]').length === 3 && "
                "!Array.from(document.querySelectorAll('#view-root button')).some(b => b.textContent.includes('相似')) && "
                "!document.querySelector('.batch-bar') && !document.querySelector('.marquee-select')"
            )

            # ---------- 2) 运行完全重复检测：分组、硬链接区分、默认勾选与保留规则 ----------
            click_js(cdp, "document.getElementById('dup-start-btn')")
            must_wait(
                cdp, "document.querySelectorAll('#dup-groups-slot .dedup-group').length === 3", timeout=30
            )
            must_wait(
                cdp,
                "document.querySelector('#dup-groups-slot .dedup-group')?.innerText.includes('4 个位置 · 3 个独立物理副本')",
            )
            checks["independent_groups_separated_from_hardlink_alias_group"] = cdp.eval(
                "document.querySelectorAll('.dedup-group').length === 3 && "
                "document.querySelectorAll('.dedup-alias-row').length === 1 && "
                "document.querySelector('.dedup-alias-row').innerText.includes('同一物理文件') && "
                "document.querySelectorAll('.dedup-alias-row .dm-check').length === 0"
            )
            checks["default_selection_excludes_keep_and_hardlink"] = cdp.eval(
                "(() => { const g = window.__gx(); "
                "const checks = Array.from(g.querySelectorAll('.dm-check')); "
                "const keepCard = g.querySelector('.dedup-member.is-keep'); "
                "const linkCard = Array.from(g.querySelectorAll('.dedup-member')).find(c => c.innerText.includes('组A_链接.png')); "
                "return checks.filter(c => c.checked).length === 2 && keepCard.querySelector('.dm-keep-badge') && "
                "keepCard.querySelector('.dm-check').disabled && linkCard && !linkCard.querySelector('.dm-check').checked; })()"
            )

            # 同步缩放：140 → 300 卡片预览宽度真实同步增大
            w_before = float(cdp.eval("document.querySelector('.dm-media').getBoundingClientRect().width"))
            cdp.eval(
                "var z=document.getElementById('dup-zoom-range'); z.value='300'; z.dispatchEvent(new Event('input', {bubbles:true})); true"
            )
            time.sleep(0.25)
            w_after = float(cdp.eval("document.querySelector('.dm-media').getBoundingClientRect().width"))
            checks["sync_zoom_slider_scales_cards_synchronously"] = w_after > w_before + 50 and cdp.eval(
                "document.getElementById('dup-zoom-label').textContent === '300px'"
            )
            extra["sync_zoom_card_width_before_after"] = [w_before, w_after]
            cdp.eval(
                "var z2=document.getElementById('dup-zoom-range'); z2.value='200'; z2.dispatchEvent(new Event('input', {bubbles:true})); true"
            )

            # 设为保留切换与恢复
            click_js(
                cdp,
                "Array.from(window.__gx().querySelectorAll('.dm-keep-btn')).find(b => !b.disabled && b.closest('.dedup-member').innerText.includes('组A_副本乙.png'))",
            )
            must_wait(
                cdp,
                "(() => { const g = window.__gx(); const k = g.querySelector('.dedup-member.is-keep'); return k.innerText.includes('组A_副本乙.png') && !k.querySelector('.dm-check').checked; })()",
            )
            click_js(
                cdp,
                "Array.from(window.__gx().querySelectorAll('.dm-keep-btn')).find(b => b.closest('.dedup-member').innerText.includes('组A_保留.png'))",
            )
            must_wait(
                cdp,
                "Array.from(window.__gx().querySelectorAll('.dm-check:checked')).length === 2",
            )
            checks["mark_keep_switches_keep_card_and_preserves_keep_unchecked"] = True
            save_shot(cdp, EVID / "P10-完全重复检测对比与同步缩放-1366x768.png")

            # 手动取消 副本甲 勾选 → 粘性操作条只显示 1 张
            cdp.eval(
                "Array.from(window.__gx().querySelectorAll('.dm-check')).find(c => !c.disabled && c.closest('.dedup-member').innerText.includes('组A_副本甲.png')).click(); true"
            )
            must_wait(
                cdp,
                "document.getElementById('dup-selected-summary').textContent.includes('已选 3 张') && window.__gx().querySelectorAll('.dm-check:checked').length === 1",
            )
            checks["manual_uncheck_updates_sticky_selection_summary"] = True
            # 其它两组设为“本组不勾”，使待删清单精确只剩组A_副本乙.png
            cdp.eval(
                "Array.from(document.querySelectorAll('[data-group-sel-none]')).filter(b => !window.__gx().contains(b)).forEach(b => b.click()); true"
            )
            must_wait(
                cdp, "document.getElementById('dup-selected-summary').textContent.includes('已选 1 张')"
            )

            # ---------- 3) 批量删除确认弹窗（顶层命中 + 恢复边界文案）与真实鼠标确认入回收站 ----------
            click_js(cdp, "document.getElementById('dup-delete-selected-btn')")
            must_wait(cdp, "!!document.getElementById('dup-confirm-run')", timeout=20)
            checks["delete_confirm_modal_topmost_and_shows_recycle_recovery_boundary"] = cdp.eval(
                "(() => { const card = document.querySelector('#modal-root .modal-card'); if (!card) return false; "
                "const r = card.getBoundingClientRect(); "
                "const hit = document.elementFromPoint(r.left + r.width/2, r.top + 24); "
                "return !!hit && card.contains(hit) && card.innerText.includes('恢复边界') && card.innerText.includes('清空回收站') && "
                "document.getElementById('dup-confirm-run').textContent.includes('1 张'); })()"
            )
            save_shot(cdp, EVID / "P10-重复副本入回收站安全确认清单-1366x768.png")

            keep_sha_before = sha256(p_keep)
            c1_sha_before = sha256(p_c1)
            click_real(cdp, "document.getElementById('dup-confirm-run')")
            must_wait(
                cdp,
                "(document.getElementById('modal-root')||{}).innerText.includes('回收站移入结果：成功 1 项 / 未执行 0 项')",
                timeout=30,
            )
            checks["real_mouse_confirm_deleted_selected_copy_to_recycle_bin"] = (
                not p_c2.exists()
            ) and bin_has_original_fast(p_c2)
            save_shot(cdp, EVID / "P10-重复副本回收站逐项结果-1366x768.png")
            click_js(
                cdp,
                "Array.from(document.querySelectorAll('#modal-root .modal-actions button')).find(b => b.textContent === '知道了')",
            )
            must_wait(cdp, "!document.querySelector('#modal-root .modal-backdrop')")
            must_wait(
                cdp,
                "(document.getElementById('dup-groups-slot')||{}).innerText.includes('3 个位置 · 2 个独立物理副本')",
                timeout=30,
            )
            checks["keep_and_unselected_copy_untouched_and_groups_auto_refreshed"] = (
                sha256(p_keep) == keep_sha_before and sha256(p_c1) == c1_sha_before and p_c1.exists()
            )

            # ---------- 4) 外部修改副本文件 → 报告标记过期禁用勾选，重检后消除过期 ----------
            with open(p_y2, "ab") as f:
                f.write(b"external-change-for-stale-test")
            os.utime(p_y2, None)
            click_js(cdp, "document.querySelector('[data-mtab=\"space\"]')")
            must_wait(cdp, "document.querySelectorAll('.maint-stat-card').length === 4", timeout=15)
            click_js(cdp, "document.querySelector('[data-mtab=\"dup\"]')")
            must_wait(cdp, "!!document.querySelector('.dedup-group.is-stale')")
            checks["external_file_change_marks_group_stale_and_disables_selection"] = cdp.eval(
                "Array.from(document.querySelectorAll('.dedup-group.is-stale .dm-check')).every(c => c.disabled)"
            )
            click_js(cdp, "document.getElementById('dup-start-btn')")
            must_wait(
                cdp,
                "!document.querySelector('.dedup-group.is-stale') && !Array.from(document.querySelectorAll('.dedup-group')).some(g => g.innerText.includes('组B_外部变动副本'))",
                timeout=30,
            )
            checks["rescan_after_change_clears_stale_and_dissolves_broken_group"] = True

            # ---------- 5) 空间统计页与查看器往返 ----------
            click_js(cdp, "document.querySelector('[data-mtab=\"space\"]')")
            must_wait(cdp, "document.querySelectorAll('.largest-row').length >= 1", timeout=15)
            checks["space_tab_shows_source_game_format_largest_and_physical_distinction"] = cdp.eval(
                "document.getElementById('view-root').innerText.includes('按来源容量分布') && "
                "document.getElementById('view-root').innerText.includes('按图片格式统计') && "
                "document.getElementById('view-root').innerText.includes('逻辑容量') && "
                "document.getElementById('view-root').innerText.includes('物理文件占用估算')"
            )
            save_shot(cdp, EVID / "P10-空间与容量统计页-1366x768.png")
            click_js(cdp, "document.querySelector('[data-large-view]')")
            must_wait(
                cdp,
                "!!document.getElementById('viewer-main-img') && document.getElementById('viewer-main-img').naturalWidth > 0",
                timeout=15,
            )
            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true}))"
            )
            must_wait(cdp, "!document.getElementById('viewer-root')")
            checks["largest_file_opens_viewer_and_esc_returns_to_space_tab"] = bool(
                cdp.eval("!!document.querySelector('[data-mtab=\"space\"].active')")
            )

            # ---------- 6) 失效位置：区分离线来源与单文件缺失，预览重关联含冲突与缩略图 ----------
            # 外部移动文件到新子目录并同时改名（保留内容字节不变）
            move_sub = src / "移动后的子目录"
            move_sub.mkdir(parents=True, exist_ok=True)
            p_move_new = move_sub / "外部移动_新名.png"
            shutil.move(str(p_move_old), str(p_move_new))
            move_new_sha = sha256(p_move_new)

            click_js(cdp, "document.querySelector('[data-mtab=\"missing\"]')")
            must_wait(
                cdp,
                "document.querySelectorAll('.missing-file-row').length >= 1 && !!document.querySelector('.missing-src-card')",
                timeout=15,
            )
            checks["missing_tab_separates_offline_source_from_online_missing_file"] = cdp.eval(
                "document.querySelector('.missing-src-card').innerText.includes('离线来源目录') && "
                "!Array.from(document.querySelectorAll('.missing-file-row')).some(r => r.innerText.includes('离线目录里的截图.png')) && "
                "Array.from(document.querySelectorAll('.missing-file-row')).some(r => r.innerText.includes('外部移动_旧名.png'))"
            )
            save_shot(cdp, EVID / "P10-失效位置列表区分离线来源与缺失-1366x768.png")

            click_js(
                cdp,
                "Array.from(document.querySelectorAll('.missing-file-row')).find(r => r.innerText.includes('外部移动_旧名.png')).querySelector('[data-relink-loc]')",
            )
            must_wait(
                cdp, "document.querySelectorAll('#modal-root .relink-cand-card').length >= 2", timeout=30
            )
            must_wait(
                cdp,
                "(() => { const imgs = Array.from(document.querySelectorAll('#modal-root .relink-cand-card:not(.is-conflict) img')); return imgs.length > 0 && imgs.every(i => i.complete && i.naturalWidth > 0); })()",
                timeout=20,
            )
            checks["relink_modal_shows_thumbs_basis_and_initial_disabled_confirm"] = cdp.eval(
                "!!document.querySelector('#modal-root .relink-cand-card.is-conflict') && "
                "document.querySelectorAll('#modal-root .relink-cand-card.is-conflict .relink-pick-btn').length === 0 && "
                "document.getElementById('relink-confirm-btn').disabled && "
                "document.getElementById('modal-root').innerText.includes('匹配依据')"
            )
            save_shot(cdp, EVID / "P10-重关联候选预览与冲突标识-1366x768.png")

            click_js(cdp, "document.querySelector('#modal-root .relink-pick-btn')")
            must_wait(cdp, "!document.getElementById('relink-confirm-btn').disabled")
            with rt.db.connect() as conn:
                row_before = conn.execute(
                    "SELECT image_id FROM file_location WHERE abs_path=?", (str(p_move_old),)
                ).fetchone()
            image_id_before = int(row_before[0]) if row_before else -1

            click_real(cdp, "document.getElementById('relink-confirm-btn')")
            must_wait(cdp, "!document.querySelector('#modal-root .modal-backdrop')", timeout=20)
            with rt.db.connect() as conn:
                row_after = conn.execute(
                    "SELECT abs_path, online, image_id FROM file_location WHERE image_id=?",
                    (image_id_before,),
                ).fetchall()
            matched = [
                r for r in row_after if os.path.normcase(r["abs_path"]) == os.path.normcase(str(p_move_new))
            ]
            checks["relink_confirm_updates_index_path_preserves_image_id_and_disk_untouched"] = (
                image_id_before > 0
                and len(matched) == 1
                and int(matched[0]["online"]) == 1
                and p_move_new.exists()
                and sha256(p_move_new) == move_new_sha
            )

            # ---------- 7) 其它普通网格仍无多选控件（仅限整理页放开勾选清理） ----------
            click_js(cdp, "document.querySelector('.nav-list [data-view=\"timeline\"]')")
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length >= 5", timeout=15)
            checks["other_grids_still_have_no_multiselect_or_batch_bar"] = bool(
                cdp.eval(
                    "document.querySelectorAll('.dm-check').length === 0 && !document.querySelector('.batch-bar')"
                )
            )
            checks["no_js_runtime_errors"] = cdp.eval("(window.__p10errs || []).length === 0")
            js_errs = cdp.eval("window.__p10errs || []")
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
            bin_removed, bin_remaining = cleanup_test_bin_entries(tmp_path)
            extra["recycle_bin_test_entries_cleaned"] = bin_removed
            extra["recycle_bin_test_entries_remaining_after_cleanup"] = bin_remaining
            extra["p_move_offline_dir_restored"] = True
            off_back = tmp_path / "离线来源目录_盘未连接"
            if off_back.exists() and not (tmp_path / "离线来源目录").exists():
                try:
                    os.replace(off_back, tmp_path / "离线来源目录")
                except OSError:
                    pass

    shots = {p.name: p.stat().st_size for p in EVID.glob("P10-*.png")}
    all_ok = (
        all(checks.values())
        and bin_remaining == 0
        and len(shots) == 6
        and all(v > 20000 for v in shots.values())
    )
    out = {"checks": checks, "screenshots_bytes": shots, "extra": extra, "all_passed": all_ok}
    (EVID / "P10-browser-check.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
