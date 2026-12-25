"""P06 真实浏览器端到端验收（仅用临时合成目录与注入的假 Steam 路径提供器，绝不触碰真实注册表/真实图库）。

覆盖：候选按钮只列候选不自动收录 → 确认添加候选（含库 manifest 目录）→ 重复候选标记已添加 →
游戏库封面/占位与双账号合并卡片 → 别名修改与刷新持久化 → 按游戏筛选网格 →
自定义 Steam 目录手输添加（不猜游戏）→ UI 归属绑定到备注名 → 移除来源磁盘文件哈希不变。
"""

import base64
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp_client import CdpClient  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
EVID = ROOT / "docs" / "05-测试验收" / "evidence"
EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")


def save_jpg(path: Path, color: tuple[int, int, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (1280, 720), color).save(path, "JPEG", quality=85)


def write_acf(path: Path, appid: int, name: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'"AppState"\n{{\n    "appid"  "{appid}"\n    "name"  "{name}"\n}}\n',
        encoding="utf-8",
    )


def dir_hashes(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in root.rglob("*")
        if p.is_file()
    }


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
        errs = cdp.eval("window.__p06errs || []")
        raise RuntimeError(
            f"点击目标未找到或超时: {selector_expr}；JS错误: {errs}；现场="
            + str(
                cdp.eval(
                    "JSON.stringify({title: document.getElementById('page-title')?.textContent, toast: document.getElementById('toast-root')?.innerText, view: (document.getElementById('view-root')||{}).innerText?.slice(0,300), modal: document.getElementById('modal-root')?.innerText?.slice(0,200)})"
                )
            )
        )
    return True


def must_wait(cdp: CdpClient, expr: str, timeout: float = 10.0) -> bool:
    ok = cdp.wait_for(expr, timeout=timeout)
    if not ok:
        errs = cdp.eval("window.__p06errs || []")
        raise RuntimeError(f"等待条件超时: {expr}；JS错误: {errs}")
    return True


def fetch_json_js(cdp: CdpClient, js_promise_expr: str, timeout: float = 10.0):
    """执行一段把结果写到 window.__p06res 的 Promise 链表达式。"""
    cdp.eval(
        f"window.__p06res = null; ({js_promise_expr}).then(d => {{ window.__p06res = d; }}).catch(e => {{ window.__p06res = {{__err: String(e)}}; }}); true"
    )
    cdp.wait_for("window.__p06res !== null", timeout=timeout)
    return cdp.eval("window.__p06res")


def main() -> int:
    from tuji.runtime import AppRuntime

    EVID.mkdir(parents=True, exist_ok=True)
    for f in EVID.glob("P06-*.png"):
        f.unlink()

    checks: dict[str, bool] = {}
    with tempfile.TemporaryDirectory(prefix="tuji_p06_e2e_", ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        steam_root = tmp_path / "合成 Steam 客户端"
        lib_b = tmp_path / "外部游戏库 B"
        write_acf(steam_root / "steamapps" / "appmanifest_12345.acf", 12345, "测试游戏甲")
        write_acf(lib_b / "steamapps" / "appmanifest_55555.acf", 55555, "外部库游戏乙")
        (steam_root / "steamapps" / "libraryfolders.vdf").write_text(
            '"libraryfolders"\n{\n  "1"\n  {\n    "path"  "'
            + str(lib_b).replace("\\", "\\\\")
            + '"\n  }\n}\n',
            encoding="utf-8",
        )
        save_jpg(
            steam_root / "userdata" / "111" / "760" / "remote" / "12345" / "screenshots" / "s1.jpg",
            (210, 90, 110),
        )
        save_jpg(
            steam_root / "userdata" / "111" / "760" / "remote" / "12345" / "screenshots" / "s2.jpg",
            (80, 160, 120),
        )
        save_jpg(
            steam_root / "userdata" / "222" / "760" / "remote" / "12345" / "screenshots" / "s3.jpg",
            (70, 120, 200),
        )
        save_jpg(
            steam_root
            / "userdata"
            / "111"
            / "760"
            / "remote"
            / "12345"
            / "screenshots"
            / "thumbnails"
            / "th1.jpg",
            (1, 2, 3),
        )
        save_jpg(
            steam_root / "userdata" / "111" / "760" / "remote" / "67890" / "screenshots" / "u1.jpg",
            (160, 140, 70),
        )
        # 游戏库素材图（不应被索引）
        save_jpg(steam_root / "steamapps" / "common" / "DemoGame" / "cover_art_material.jpg", (220, 30, 220))
        # 本地封面缓存 12345
        lc_dir = steam_root / "appcache" / "librarycache" / "12345"
        lc_dir.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (600, 900), (30, 70, 150)).save(lc_dir / "library_600x900.jpg", "JPEG")

        # 自定义 Steam 保存目录（路径无 AppID）
        custom_dir = tmp_path / "自定义 Steam 输出目录"
        save_jpg(custom_dir / "自定义命名截图 01.jpg", (120, 200, 150))
        save_jpg(custom_dir / "自定义命名截图 02.jpg", (180, 120, 60))

        before_disk = dir_hashes(steam_root) | {"custom:" + k: v for k, v in dir_hashes(custom_dir).items()}

        rt = AppRuntime(
            data_dir=tmp_path / "data",
            auto_scan=False,
            enable_watcher=True,
            steam_roots_provider=lambda: [str(steam_root)],
        ).start()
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
            port_file = tmp_path / "prof" / "DevToolsActivePort"
            port = None
            t0 = time.time()
            while time.time() - t0 < 15:
                if port_file.is_file():
                    lines = port_file.read_text(encoding="utf-8").splitlines()
                    if lines and lines[0].strip().isdigit():
                        port = int(lines[0].strip())
                        break
                time.sleep(0.2)
            assert port is not None, "未获取 Edge 调试端口"
            cdp = CdpClient.from_debug_port(port)
            cdp.call("Page.enable")
            cdp.call("Runtime.enable")
            cdp.call(
                "Page.addScriptToEvaluateOnNewDocument",
                {
                    "source": "window.__p06errs=[]; window.addEventListener('error', e => window.__p06errs.push(String(e.message))); window.addEventListener('unhandledrejection', e => window.__p06errs.push('rej:' + String(e.reason)));",
                },
            )
            cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": 1366, "height": 768, "deviceScaleFactor": 1, "mobile": False},
            )
            cdp.eval(
                "window.__p06errs = window.__p06errs || []; window.addEventListener('error', e => window.__p06errs.push(String(e.message))); window.addEventListener('unhandledrejection', e => window.__p06errs.push('rej:' + String(e.reason))); true"
            )

            must_wait(
                cdp,
                "!!document.querySelector('.nav-list') && document.getElementById('conn-badge')?.textContent.includes('已连接')",
                timeout=15,
            )
            # 1) 来源页点击候选查找：只列候选，不自动收录
            click_js(cdp, "document.querySelector('[data-view=\"sources\"]')")
            click_js(cdp, "document.getElementById('btn-discover-sources')")
            cand_shown = cdp.wait_for("document.querySelectorAll('.candidate-row').length === 1", timeout=12)
            checks["candidate_listed_on_click"] = cand_shown
            srcs_now = fetch_json_js(cdp, "fetch('/api/sources').then(r=>r.json()).then(d=>d.data.sources)")
            checks["candidate_not_autocollected"] = isinstance(srcs_now, list) and len(srcs_now) == 0
            save_shot(cdp, EVID / "P06-候选目录发现与待确认列表-1366x768.png")

            # 2) 点击「确认添加」收录候选并自动扫描
            click_js(cdp, "document.querySelector('[data-cand-add=\"0\"]')")
            checks["source_added_via_candidate_button"] = cdp.wait_for(
                "!!document.querySelector('.source-card')", timeout=10
            )
            cdp.wait_for(
                "document.querySelector('.source-card')?.innerText.includes('已索引：4 张')", timeout=20
            )
            srcs_added = fetch_json_js(cdp, "fetch('/api/sources').then(r=>r.json()).then(d=>d.data.sources)")
            checks["steam_root_scoped_and_thumbnails_excluded"] = (
                isinstance(srcs_added, list)
                and len(srcs_added) == 1
                and srcs_added[0]["image_count"] == 4
                and srcs_added[0]["steam_account_count"] == 2
            )
            save_shot(cdp, EVID / "P06-来源卡识别结果与容量账号-1366x768.png")

            # 再次查找候选 -> 显示已在来源列表不可重复添加
            click_js(cdp, "document.getElementById('btn-discover-sources')")
            checks["duplicate_candidate_marked_added"] = cdp.wait_for(
                "document.body.innerText.includes('已在来源列表')", timeout=10
            )

            # 3) 游戏库：两张卡（合并多账号的 12345 + 未知 67890），封面与占位正确
            click_js(cdp, "document.querySelector('[data-view=\"games\"]')")
            games_rendered = cdp.wait_for("document.querySelectorAll('.game-card').length === 2", timeout=12)
            checks["games_page_two_cards"] = games_rendered
            checks["dual_account_merged_card_text"] = cdp.eval(
                "document.body.innerText.includes('合并 2 个账号')"
            )
            cover_ok = cdp.wait_for(
                "Array.from(document.querySelectorAll('.game-card img')).some(i => i.complete && i.naturalWidth > 0)",
                timeout=10,
            )
            checks["local_librarycache_cover_loaded"] = cover_ok
            checks["uninstalled_game_fallback_name_and_placeholder"] = cdp.eval(
                "document.body.innerText.includes('未知游戏 (67890)')"
            )
            save_shot(cdp, EVID / "P06-游戏库封面与未知游戏占位-1366x768.png")

            # 4) 改别名并刷新页面持久化验证
            click_js(cdp, "document.querySelector('.game-card [data-act=\"rename-game\"]')")
            cdp.wait_for("!!document.getElementById('game-alias-input')")
            cdp.eval("document.getElementById('game-alias-input').value = '我的专属游戏甲'")
            click_js(cdp, "document.getElementById('game-alias-save')")
            checks["alias_saved_in_card"] = cdp.wait_for(
                "document.querySelector('.game-card .game-card-name')?.textContent.includes('我的专属游戏甲')",
                timeout=10,
            )
            cdp.call("Page.reload")
            # 刷新后 hash 为 #games，自动回到游戏库视图
            checks["alias_persists_after_reload"] = cdp.wait_for(
                "document.body.innerText.includes('我的专属游戏甲') && document.querySelectorAll('.game-card').length === 2",
                timeout=15,
            )

            # 5) 点查看截图 -> 图库只含该游戏 3 张
            click_js(cdp, "document.querySelector('.game-card [data-act=\"enter-game\"]')")
            checks["game_filter_gallery_3_cards"] = cdp.wait_for(
                "document.querySelectorAll('#gallery-body .photo-card').length === 3", timeout=12
            )
            checks["game_detail_banner_shown"] = cdp.eval(
                "!!document.getElementById('back-to-games-btn') && document.getElementById('page-title')?.textContent.includes('我的专属游戏甲') === true"
            )
            save_shot(cdp, EVID / "P06-按游戏筛选后的图库网格-1366x768.png")

            # 6) 自定义目录手输添加：未绑定前不猜游戏；随后 UI 归属绑定到备注名
            click_js(cdp, "document.querySelector('[data-view=\"sources\"]')")
            click_js(cdp, "document.getElementById('src-add-main-btn')")
            cdp.wait_for("!!document.getElementById('src-path-input')")
            cdp.eval("document.getElementById('src-kind-select').value = 'steam'")
            cdp.eval("document.getElementById('src-path-input').value = " + json.dumps(str(custom_dir)))
            click_js(cdp, "document.getElementById('src-submit-btn')")
            must_wait(cdp, "!document.getElementById('src-path-input')", timeout=12)
            click_js(cdp, "document.querySelector('[data-view=\"sources\"]')")
            checks["custom_dir_added_total_6_images"] = must_wait(
                cdp,
                "Array.from(document.querySelectorAll('.source-card')).some(c => c.textContent.includes('自定义 Steam 输出目录') && c.textContent.includes('已索引：2 张'))",
                timeout=25,
            )
            imgs_now = fetch_json_js(
                cdp, "fetch('/api/images?limit=50').then(r=>r.json()).then(d=>d.data.total)"
            )
            games_before_bind = fetch_json_js(
                cdp, "fetch('/api/games').then(r=>r.json()).then(d=>d.data.games)"
            )
            checks["custom_dir_not_guessed_as_game_before_binding"] = (
                imgs_now == 6 and sum(g["screenshot_count"] for g in games_before_bind) == 4
            )

            # 找到自定义目录那张卡（label 默认是目录名「自定义 Steam 输出目录」）
            click_js(
                cdp,
                "Array.from(document.querySelectorAll('.source-card')).find(c => c.textContent.includes('自定义 Steam 输出目录'))?.querySelector('[data-act=\"binding\"]')",
            )
            must_wait(cdp, "!!document.getElementById('bind-custom-name-input')", timeout=6)
            cdp.eval("document.getElementById('bind-custom-name-input').value = '自定义截图分组甲'")
            save_shot(cdp, EVID / "P06-自定义目录归属设置弹窗-1366x768.png")
            click_js(cdp, "document.getElementById('bind-save-btn')")
            checks["custom_binding_modal_closed"] = cdp.wait_for(
                "!document.getElementById('bind-custom-name-input')", timeout=12
            )
            cdp.eval(
                "window.__cb = null; const t0=Date.now(); (function poll(){ fetch('/api/games').then(r=>r.json()).then(d=>{ if(d.data.games.some(g=>g.name==='自定义截图分组甲' && g.screenshot_count===2 && g.appid===null)) window.__cb = true; else if(Date.now()-t0<10000) setTimeout(poll, 200); }); })(); true"
            )
            checks["custom_binding_group_created_with_2_images"] = cdp.wait_for(
                "window.__cb === true", timeout=12
            )

            # 7) 移除自定义来源：磁盘全部样本哈希与原快照完全一致
            before_custom_only = {k: v for k, v in dir_hashes(custom_dir).items()}
            click_js(
                cdp,
                "Array.from(document.querySelectorAll('.source-card')).find(c => c.textContent.includes('自定义 Steam 输出目录'))?.querySelector('[data-act=\"remove\"]')",
            )
            click_js(cdp, "document.querySelector('.modal-actions .btn-danger')", timeout=6)
            removed_ok = cdp.wait_for(
                "!Array.from(document.querySelectorAll('.source-card')).some(c => c.textContent.includes('自定义 Steam 输出目录'))",
                timeout=10,
            )
            after_all = dir_hashes(steam_root) | {"custom:" + k: v for k, v in dir_hashes(custom_dir).items()}
            checks["source_removed_and_all_disk_files_sha_unchanged"] = bool(
                removed_ok and after_all == before_disk and before_custom_only
            )

            checks["no_js_runtime_errors"] = cdp.eval("(window.__p06errs || []).length === 0")
            js_errs = cdp.eval("window.__p06errs || []")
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

    shots = {p.name: p.stat().st_size for p in EVID.glob("P06-*.png")}
    all_ok = all(checks.values()) and len(shots) == 5 and all(v > 20000 for v in shots.values())
    out = {"checks": checks, "screenshots_bytes": shots, "all_passed": all_ok}
    (EVID / "P06-browser-check.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
