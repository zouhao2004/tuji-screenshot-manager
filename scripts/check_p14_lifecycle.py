"""P14 隔离环境全生命周期验收（跨真实子进程停机/重启、UI 交互、移动重连、备份恢复与原图保护）。

不触碰真实图库与用户默认数据库：所有来源图与 data_dir 均在系统临时目录合成。
"""

import base64
import http.cookiejar
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageStat

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp_client import CdpClient  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
EVID = ROOT / "docs" / "05-测试验收" / "evidence"
EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")


def save_jpg(p: Path, color: tuple[int, int, int], mtime: float, size: tuple[int, int] = (640, 360)) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(p, "JPEG", quality=86)
    os.utime(p, (mtime, mtime))


def sha(p: Path) -> str:
    import hashlib

    return hashlib.sha256(p.read_bytes()).hexdigest()


def start_server_subproc(data_dir: Path) -> tuple[subprocess.Popen, dict]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.Popen(
        [sys.executable, "-m", "tuji", "--no-window", "--port", "0", "--data-dir", str(data_dir)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    sf_file = data_dir / "run" / "server.json"
    t0 = time.time()
    while time.time() - t0 < 25:
        if sf_file.is_file():
            try:
                sf = json.loads(sf_file.read_text(encoding="utf-8"))
                if sf.get("port"):
                    return proc, sf
            except Exception:
                pass
        time.sleep(0.2)
    proc.kill()
    raise RuntimeError("子进程 server.json 未就绪")


def stop_server_subproc(proc: subprocess.Popen, sf: dict, data_dir: Path) -> int:
    try:
        req = urllib.request.Request(
            sf["url"].rstrip("/") + "/api/shutdown",
            data=b"{}",
            headers={"Content-Type": "application/json", "X-Tuji-Token": sf["startup_token"]},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=10).read()
    except Exception:
        pass
    try:
        rc = proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        proc.terminate()
        rc = proc.wait(timeout=10)
    return int(rc)


def http_caller(sf: dict):
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar))
    op.open(sf["token_url"], timeout=10).read()
    base = sf["url"].rstrip("/")

    def call(method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            base + path,
            data=data,
            headers={"Content-Type": "application/json"} if data else {},
            method=method,
        )
        try:
            with op.open(req, timeout=40) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    return call


def launch_browser(tmp: Path, tag: str, url: str) -> tuple[subprocess.Popen, CdpClient]:
    prof = tmp / f"prof_{tag}"
    proc = subprocess.Popen(
        [
            str(EDGE),
            "--headless=new",
            "--disable-gpu",
            "--disable-sync",
            "--window-size=1366,768",
            "--no-first-run",
            "--no-default-browser-check",
            f"--user-data-dir={prof}",
            "--remote-debugging-port=0",
            url,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pf = prof / "DevToolsActivePort"
    port = None
    t0 = time.time()
    while time.time() - t0 < 15:
        if pf.is_file():
            ls = pf.read_text().splitlines()
            if ls and ls[0].strip().isdigit():
                port = int(ls[0].strip())
                break
        time.sleep(0.15)
    assert port
    cdp = CdpClient.from_debug_port(port, url_prefix="http://127.0.0.1:")
    cdp.call("Page.enable")
    cdp.call("Runtime.enable")
    cdp.call(
        "Emulation.setDeviceMetricsOverride",
        {"width": 1366, "height": 768, "deviceScaleFactor": 1, "mobile": False},
    )
    must_wait(cdp, "document.getElementById('conn-badge')?.textContent.includes('已连接')", 20)
    cdp.eval(
        "window.__p14errs = []; window.addEventListener('error', e => window.__p14errs.push(String(e.message))); true"
    )
    return proc, cdp


def click_js(cdp: CdpClient, expr: str, timeout: float = 12.0) -> None:
    ok = cdp.wait_for(
        f"(() => {{ const el = {expr}; if (el && !el.disabled) {{ el.click(); return true; }} return false; }})()",
        timeout=timeout,
    )
    if not ok:
        raise RuntimeError(f"点击超时: {expr}")


def click_real(cdp: CdpClient, expr: str, timeout: float = 10.0) -> None:
    t0 = time.time()
    while time.time() - t0 < timeout:
        pos = cdp.eval(
            f"(() => {{ const el = {expr}; if (!el || el.disabled) return null; el.scrollIntoView({{block:'center'}}); "
            f"const r = el.getBoundingClientRect(); const hit = document.elementFromPoint(r.left+r.width/2, r.top+r.height/2); "
            f"if (!hit || !(el === hit || el.contains(hit))) return null; return JSON.stringify({{x:r.left+r.width/2, y:r.top+r.height/2}}); }})()"
        )
        if pos:
            d = json.loads(pos)
            for et in ("mousePressed", "mouseReleased"):
                cdp.call(
                    "Input.dispatchMouseEvent",
                    {"type": et, "x": d["x"], "y": d["y"], "button": "left", "clickCount": 1},
                )
            return
        time.sleep(0.2)
    raise RuntimeError(f"真实点击失败: {expr}")


def must_wait(cdp: CdpClient, expr: str, timeout: float = 20.0) -> None:
    if not cdp.wait_for(expr, timeout=timeout):
        raise RuntimeError(
            f"条件超时: {expr}；title={cdp.eval('document.getElementById("page-title")?.textContent')}"
        )


def close_proc(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=8)
    except Exception:
        proc.kill()
        proc.wait(timeout=5)


def add_source_ui(cdp: CdpClient, kind: str, root_path: str) -> None:
    click_js(cdp, "document.querySelector('[data-view=\"sources\"]')")
    must_wait(cdp, "!!document.getElementById('src-add-main-btn')")
    click_js(cdp, "document.getElementById('src-add-main-btn')")
    must_wait(cdp, "!!document.getElementById('src-path-input')")
    cdp.eval(
        f"document.getElementById('src-kind-select').value={json.dumps(kind)}; "
        f"document.getElementById('src-path-input').value={json.dumps(root_path)}; true"
    )
    click_js(cdp, "document.getElementById('src-submit-btn')")
    must_wait(cdp, "!document.getElementById('src-path-input')", 25)


def main() -> int:
    EVID.mkdir(parents=True, exist_ok=True)
    for f in EVID.glob("P14-*.png"):
        f.unlink()
    checks: dict[str, bool] = {}
    timing: dict[str, float] = {}
    extra: dict[str, object] = {}

    with tempfile.TemporaryDirectory(prefix="tuji_p14_life_", ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        data_dir = tmp_path / "data"
        day1 = datetime.now().replace(hour=8, minute=0, second=0).timestamp() - 2 * 86400
        day1_str = datetime.fromtimestamp(day1).strftime("%Y-%m-%d")

        snip_dir = tmp_path / "Snipaste 多目录A"
        orig_hashes: dict[Path, str] = {}
        for i in range(10):
            p = snip_dir / f"Snip日常_{i:02d}.jpg"
            save_jpg(p, (20 + i * 15, 100, 190), day1 + i * 100 if i < 6 else day1 + 86400 + i * 100)
            orig_hashes[p] = sha(p)
        # 2 张完全重复副本供 P10 整理检测出组
        shutil.copyfile(snip_dir / "Snip日常_00.jpg", snip_dir / "Snip日常_00_副本.jpg")
        orig_hashes[snip_dir / "Snip日常_00_副本.jpg"] = sha(snip_dir / "Snip日常_00_副本.jpg")

        steam_root = tmp_path / "Steam 客户端根"
        (steam_root / "steamapps").mkdir(parents=True)
        (steam_root / "steamapps" / "appmanifest_41001.acf").write_text(
            '"AppState" { "appid" "41001" "name" "星港远征" }', encoding="utf-8"
        )
        for i in range(8):
            p = steam_root / f"userdata/1/760/remote/41001/screenshots/S_{i}.jpg"
            save_jpg(p, (200 - i * 10, 50, 60), day1 + i * 150)
            orig_hashes[p] = sha(p)

        # ---------------- 阶段 A：全新首次启动子进程 ----------------
        p1, sf1 = start_server_subproc(data_dir)
        pid1 = int(sf1["pid"])
        b1_proc, cdp1 = launch_browser(tmp_path, "p1", sf1["token_url"])
        try:
            add_source_ui(cdp1, "snipaste", str(snip_dir))
            add_source_ui(cdp1, "steam", str(steam_root))
            call1 = http_caller(sf1)
            # 等扫描全部入库（Snipaste 11 + Steam 8 = 19 个位置）
            t0 = time.time()
            while time.time() - t0 < 30:
                _, lst = call1("GET", "/api/images?limit=1")
                if lst["data"]["total"] == 19:
                    break
                time.sleep(0.3)
            _, lst_all = call1("GET", "/api/images?limit=1")
            checks["p14_two_sources_scanned_19_positions"] = lst_all["data"]["total"] == 19

            # 按游戏浏览（进星港远征详情 8 张）与按日期范围过滤（day1 当天 Steam 8 张）
            click_js(cdp1, "document.querySelector('.nav-list [data-view=\"games\"]')")
            must_wait(cdp1, "document.querySelectorAll('.game-card').length === 1")
            click_js(cdp1, "document.querySelector('.game-card .game-cover-wrap')")
            must_wait(cdp1, "document.querySelectorAll('#gallery-body .photo-card').length === 8")
            cdp1.eval(
                f"var df=document.getElementById('grid-date-from'); df.value='{day1_str}'; df.dispatchEvent(new Event('change', {{bubbles:true}})); true"
            )
            must_wait(cdp1, "document.querySelectorAll('#gallery-body .photo-card').length === 8")
            checks["p14_browse_by_game_and_date_range"] = True
            click_js(cdp1, "document.getElementById('grid-search-clear')")
            must_wait(cdp1, "document.querySelectorAll('#gallery-body .photo-card').length === 8")

            # 收藏第 2 张（通过查看器内收藏按钮）并全屏缩放浏览
            cards = cdp1.eval(
                "Array.from(document.querySelectorAll('#gallery-body .photo-card')).map(c => c.getAttribute('data-loc-id'))"
            )
            # 切到 Snipaste 时间线后重新取第 2 张，保证后续在同来源根内移动重连
            click_js(cdp1, "document.querySelector('.nav-list [data-view=\"timeline\"]')")
            must_wait(cdp1, "document.querySelectorAll('#gallery-body .photo-card').length === 11")
            cards = cdp1.eval(
                "Array.from(document.querySelectorAll('#gallery-body .photo-card')).map(c => c.getAttribute('data-loc-id'))"
            )
            loc_fav = int(cards[1])
            click_js(cdp1, f"document.querySelector('#gallery-body .photo-card[data-loc-id=\"{loc_fav}\"]')")
            must_wait(cdp1, "!!document.getElementById('viewer-fav-btn')")
            click_js(cdp1, "document.getElementById('viewer-fav-btn')")
            must_wait(cdp1, "document.getElementById('viewer-fav-btn').textContent === '已收藏'")
            z0 = cdp1.eval("document.getElementById('viewer-zoom-label').textContent")
            cdp1.eval(
                "document.getElementById('viewer-stage').dispatchEvent(new WheelEvent('wheel', {bubbles:true, cancelable:true, deltaY:-250, clientX:650, clientY:360})); true"
            )
            time.sleep(0.2)
            checks["p14_viewer_favorite_and_zoom"] = z0 != cdp1.eval(
                "document.getElementById('viewer-zoom-label').textContent"
            )
            cdp1.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true}))"
            )
            must_wait(cdp1, "!document.getElementById('viewer-root')")

            # 简单搜索关键词过滤（Snip日常_03）
            click_js(cdp1, "document.querySelector('.nav-list [data-view=\"timeline\"]')")
            must_wait(cdp1, "!!document.getElementById('grid-search-input')")
            cdp1.eval(
                "var el=document.getElementById('grid-search-input'); el.value='Snip日常_03'; el.dispatchEvent(new Event('input', {bubbles:true})); true"
            )
            must_wait(cdp1, "document.querySelectorAll('#gallery-body .photo-card').length === 1")
            checks["p14_simple_keyword_search_matches_exact_1"] = True
            click_js(cdp1, "document.getElementById('grid-search-clear')")
            must_wait(cdp1, "document.querySelectorAll('#gallery-body .photo-card').length === 11")

            # 重复整理检测出组
            click_js(cdp1, "document.querySelector('.nav-list [data-view=\"maintenance\"]')")
            must_wait(cdp1, "!!document.getElementById('dup-start-btn')")
            click_js(cdp1, "document.getElementById('dup-start-btn')")
            must_wait(cdp1, "document.querySelectorAll('#dup-groups-slot .dedup-group').length >= 1", 30)
            checks["p14_dedup_find_duplicate_groups"] = True

            # 设置深色 + 默认启动页时间线
            click_js(cdp1, "document.querySelector('[data-view=\"settings\"]')")
            must_wait(cdp1, "!!document.getElementById('reset-appearance-btn')")
            click_js(cdp1, "document.querySelector('#theme-seg [data-theme-choice=\"dark\"]')")
            must_wait(
                cdp1, "document.getElementById('save-status-text')?.textContent.includes('已保存到本地')"
            )
            click_js(
                cdp1, 'document.querySelector(\'[data-set-key="default_view"][data-set-val="timeline"]\')'
            )
            must_wait(
                cdp1, "document.getElementById('save-status-text')?.textContent.includes('已保存到本地')"
            )

            # 保存一张阶段 A 截图（深色设置页）
            b1 = cdp1.call("Page.captureScreenshot", {"format": "png"})["data"]
            (EVID / "P14-阶段A重启前深色设置页.png").write_bytes(base64.b64decode(b1))
            checks["p14_phase_a_no_js_errors"] = cdp1.eval("(window.__p14errs || []).length === 0")
        finally:
            cdp1.close()
            close_proc(b1_proc)

        # 优雅停机阶段 A 子进程
        rc1 = stop_server_subproc(p1, sf1, data_dir)
        checks["p14_phase_a_clean_exit_code_0_and_server_json_removed"] = (
            rc1 == 0 and not (data_dir / "run" / "server.json").exists()
        )

        # ---------------- 阶段 B：全新子进程重启验证持久化、移动重连、备份与恢复 ----------------
        t_start_b = time.time()
        p2, sf2 = start_server_subproc(data_dir)
        timing["phase_b_restart_ready_seconds"] = round(time.time() - t_start_b, 2)
        pid2 = int(sf2["pid"])
        extra["process_restart_pids_differ"] = pid1 != pid2 and pid2 > 0
        b2_proc, cdp2 = launch_browser(tmp_path, "p2", sf2["url"] + "?token=" + sf2["startup_token"])
        try:
            # 无 hash 访问默认启动页 → 应为时间线，且为深色（设置持久化）
            must_wait(cdp2, "document.getElementById('page-title')?.textContent === 'Snipaste 时间线'")
            checks["p14_after_restart_default_view_and_theme_persisted"] = cdp2.eval(
                "document.documentElement.dataset.theme === 'dark'"
            )
            call2 = http_caller(sf2)
            _, fav_list = call2("GET", "/api/images?favorite=1")
            checks["p14_after_restart_favorites_persisted"] = fav_list["data"]["total"] == 1

            # 外部移动收藏的那张原图到新子目录并改名（应用外移动，软件只改索引）
            detail_before = call2("GET", f"/api/images/{loc_fav}/detail")[1]["data"]
            old_abs = Path(detail_before["abs_path"])
            assert str(old_abs).startswith(str(snip_dir)), f"test picked cross-source file {old_abs}"
            move_sub = snip_dir / "外部整理后子目录"
            move_sub.mkdir(parents=True, exist_ok=True)
            moved_new = move_sub / "重命名后的收藏截图.jpg"
            shutil.move(str(old_abs), str(moved_new))
            moved_sha = sha(moved_new)

            # UI 到失效位置页 → 重扫刷新列表（注意先触发扫描让 DB online 标记或直接实时缺失可见） → 预览重关联并确认
            click_js(cdp2, "document.querySelector('.nav-list [data-view=\"maintenance\"]')")
            must_wait(cdp2, "!!document.querySelector('[data-mtab=\"missing\"]')")
            click_js(cdp2, "document.querySelector('[data-mtab=\"missing\"]')")
            must_wait(cdp2, "document.getElementById('view-root').innerText.includes('文件缺失')")
            click_js(cdp2, "document.getElementById('missing-refresh-btn')")
            must_wait(
                cdp2,
                f"Array.from(document.querySelectorAll('.missing-file-row')).some(r => r.innerText.includes('{old_abs.name}'))",
                15,
            )
            click_js(
                cdp2,
                f"Array.from(document.querySelectorAll('.missing-file-row')).find(r => r.innerText.includes('{old_abs.name}')).querySelector('[data-relink-loc]')",
            )
            must_wait(cdp2, "document.querySelectorAll('#modal-root .relink-cand-card').length >= 1", 30)
            must_wait(cdp2, "!!document.querySelector('#modal-root .relink-pick-btn')")
            click_js(cdp2, "document.querySelector('#modal-root .relink-pick-btn')")
            must_wait(cdp2, "!document.getElementById('relink-confirm-btn').disabled")
            click_real(cdp2, "document.getElementById('relink-confirm-btn')")
            must_wait(cdp2, "!document.querySelector('#modal-root .modal-backdrop')", 20)
            det_after = call2("GET", f"/api/images/{loc_fav}/detail")[1]["data"]
            checks["p14_relink_updated_index_path_kept_favorite_and_disk"] = (
                os.path.normcase(det_after["abs_path"]) == os.path.normcase(str(moved_new))
                and bool(det_after["is_favorite"]) is True
                and moved_new.exists()
                and sha(moved_new) == moved_sha
            )

            # 在重连后的状态点创建 UI 备份（之后主题改浅色，再恢复备份验证重连索引也被保留）
            click_js(cdp2, "document.querySelector('[data-mtab=\"dup\"]')")
            click_js(cdp2, "document.querySelector('[data-view=\"settings\"]')")
            must_wait(cdp2, "!!document.getElementById('create-backup-btn')")
            click_js(cdp2, "document.getElementById('create-backup-btn')")
            must_wait(
                cdp2, "document.querySelectorAll('#backup-list-slot [data-preview-restore]').length >= 1", 25
            )
            bk_name = cdp2.eval(
                "document.querySelector('#backup-list-slot [data-preview-restore]').getAttribute('data-preview-restore')"
            )

            click_js(cdp2, "document.querySelector('#theme-seg [data-theme-choice=\"light\"]')")
            must_wait(
                cdp2,
                "document.documentElement.dataset.theme === 'light' && document.getElementById('save-status-text')?.textContent.includes('已保存到本地')",
            )
            click_js(cdp2, f"document.querySelector('[data-preview-restore=\"{bk_name}\"]')")
            must_wait(cdp2, "!!document.getElementById('restore-confirm-btn')")
            click_real(cdp2, "document.getElementById('restore-confirm-btn')")
            must_wait(
                cdp2, "(document.getElementById('modal-root')||{}).innerText.includes('数据库恢复成功')", 30
            )
            click_js(
                cdp2,
                "Array.from(document.querySelectorAll('#modal-root .modal-actions button')).find(b => b.textContent === '重新加载界面')",
            )
            time.sleep(1.2)
            must_wait(
                cdp2,
                "document.getElementById('conn-badge')?.textContent.includes('已连接') && document.getElementById('theme-seg') !== null",
            )
            det_restored = call2("GET", f"/api/images/{loc_fav}/detail")[1]["data"]
            checks["p14_restore_backup_recovers_dark_theme_and_relinked_path"] = cdp2.eval(
                "document.documentElement.dataset.theme === 'dark'"
            ) and os.path.normcase(det_restored["abs_path"]) == os.path.normcase(str(moved_new))
            b2 = cdp2.call("Page.captureScreenshot", {"format": "png"})["data"]
            out_png = EVID / "P14-重启恢复后设置页与原图保护证据.png"
            out_png.write_bytes(base64.b64decode(b2))
            with Image.open(out_png) as im:
                extra["phase_b_screenshot_stddev"] = round(ImageStat.Stat(im.convert("L")).stddev[0], 2)
            checks["p14_phase_b_no_js_errors"] = cdp2.eval("(window.__p14errs || []).length === 0")
        finally:
            cdp2.close()
            close_proc(b2_proc)

        rc2 = stop_server_subproc(p2, sf2, data_dir)
        checks["p14_phase_b_clean_exit_code_0_and_server_json_removed"] = (
            rc2 == 0 and not (data_dir / "run" / "server.json").exists()
        )

        # 原图与软件移动保护核验：除被测试主动 shutil.move 的那 1 个旧路径外，其余原路径文件 SHA 全未变；重连文件在新位置字节未变
        untouched_ok = True
        for orig_p, h in orig_hashes.items():
            if orig_p == old_abs:
                continue
            if not orig_p.exists() or sha(orig_p) != h:
                untouched_ok = False
        checks["p14_all_original_images_bytes_untouched_and_relink_no_move"] = (
            untouched_ok and sha(moved_new) == moved_sha
        )

    all_ok = all(checks.values())
    out = {"checks": checks, "timing": timing, "extra": extra, "all_passed": all_ok}
    (EVID / "P14-lifecycle-check.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
