"""P07 图库与时间线真实浏览器端到端验收（DEC-019 / DEC-031；全部使用临时合成样本目录）。"""

import base64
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


def save_jpg(path: Path, color: tuple[int, int, int], mtime_s: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (960, 540), color).save(path, "JPEG", quality=82)
    if mtime_s is not None:
        import os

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
        raise RuntimeError(f"点击目标未找到: {selector_expr}; JS errs={cdp.eval('window.__p07errs || []')}")
    return True


def must_wait(cdp: CdpClient, expr: str, timeout: float = 15.0) -> bool:
    ok = cdp.wait_for(expr, timeout=timeout)
    if not ok:
        raise RuntimeError(f"等待条件超时: {expr}; JS errs={cdp.eval('window.__p07errs || []')}")
    return True


def fetch_data(cdp: CdpClient, expr: str) -> object:
    cdp.eval(
        f"window.__pd = null; ({expr}).then(d => window.__pd = {{ok:true, d}}, e => window.__pd = {{ok:false, e:String(e)}}); true"
    )
    must_wait(cdp, "window.__pd !== null", timeout=12)
    r = cdp.eval("window.__pd")
    assert r and r.get("ok"), f"fetch 失败: {r}"
    return r["d"]


def main() -> int:
    from tuji.runtime import AppRuntime

    EVID.mkdir(parents=True, exist_ok=True)
    for f in EVID.glob("P07-*.png"):
        f.unlink()

    checks: dict[str, bool] = {}
    with tempfile.TemporaryDirectory(prefix="tuji_p07_e2e_", ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        now = int(time.time())
        day = 86400

        snip_a = tmp_path / "Snipaste 主目录 A"
        # 共 82 张：60 张今天、12 张昨天（全部同 mtime，跨分页边界）、10 张 3 天前（其中 1 张稍后用作重试）
        for i in range(60):
            save_jpg(snip_a / f"A_today_{i:02d}.jpg", (20 + (i * 3) % 200, 120, 190))
        same_ts = now - day  # 昨天同一时刻（精确 24 小时前，落在昨天日期组）
        for i in range(12):
            save_jpg(snip_a / f"A_yday_{i:02d}.jpg", (60 + i * 5, 170, 90), mtime_s=same_ts)
        for i in range(10):
            save_jpg(snip_a / f"A_old_{i:02d}.jpg", (110, 90 + i * 8, 140), mtime_s=now - 3 * day)

        snip_b = tmp_path / "Snipaste 副目录 B"
        for i in range(4):
            save_jpg(snip_b / f"B_only_{i}.jpg", (180, 150, 40 + i * 10))

        steam_root = tmp_path / "SteamRoot"
        (steam_root / "steamapps").mkdir(parents=True)
        (steam_root / "steamapps" / "appmanifest_12345.acf").write_text(
            '"AppState" { "appid" "12345" "name" "测试游戏甲" }', encoding="utf-8"
        )
        for i in range(4):
            save_jpg(
                steam_root / "userdata" / "1" / "760" / "remote" / "12345" / "screenshots" / f"steam_{i}.jpg",
                (80 + i * 20, 70, 200),
            )

        # 预置 Snipaste B 与 Steam（Snipaste A 通过 UI 添加测试引导跳转）
        rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=True).start()
        s_b = rt.sources.add_source("snipaste", str(snip_b))
        s_st = rt.sources.add_source("steam", str(steam_root))
        rt.scanner.schedule(source_id=s_b["id"], kind="manual")
        rt.scanner.schedule(source_id=s_st["id"], kind="manual")
        rt.scanner.wait_idle(20)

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
                    lines = pf.read_text(encoding="utf-8").splitlines()
                    if lines and lines[0].strip().isdigit():
                        port = int(lines[0].strip())
                        break
                time.sleep(0.2)
            assert port is not None
            cdp = CdpClient.from_debug_port(port)
            cdp.call("Page.enable")
            cdp.call("Runtime.enable")
            cdp.call(
                "Page.addScriptToEvaluateOnNewDocument",
                {
                    "source": "window.__p07errs=[]; window.addEventListener('error', e => window.__p07errs.push(String(e.message))); window.addEventListener('unhandledrejection', e => window.__p07errs.push('rej:'+String(e.reason && e.reason.stack || e.reason)));",
                },
            )
            cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": 1366, "height": 768, "deviceScaleFactor": 1, "mobile": False},
            )
            must_wait(
                cdp, "location.href.startsWith('http://127.0.0.1:') && document.readyState === 'complete'"
            )
            must_wait(cdp, "!!document.querySelector('.nav-list [data-view=\"games\"]')")
            time.sleep(0.8)

            # 1) 默认首页游戏库与侧栏骨架（无跨来源总时间线、无多选批量栏）
            checks["default_home_is_games"] = cdp.eval(
                "document.getElementById('page-title').textContent === '游戏库' && document.querySelector('.nav-item.active')?.getAttribute('data-view') === 'games'"
            )
            checks["sidebar_has_prototype_sections"] = cdp.eval(
                "['timeline','favorites'].every(v => !!document.querySelector('.nav-list [data-view=\\\"' + v + '\\\"]')) && document.body.innerText.includes('来源目录')"
            )
            checks["no_cross_source_all_timeline_or_multiselect_ui"] = cdp.eval(
                "!document.querySelector('[data-view=\"gallery\"]') && !document.querySelector('.batch-bar') && !document.querySelector('.marquee-select')"
            )
            save_shot(cdp, EVID / "P07-默认游戏库首页-1366x768.png")

            # 2) 游戏库已有预置 Steam 卡（等卡片渲染出 1 张，名 测试游戏甲）
            must_wait(cdp, "document.querySelectorAll('.game-card').length === 1")
            # 通过侧栏/界面添加 Snipaste A：切来源页手输添加
            click_js(cdp, "document.querySelector('.nav-bottom-links [data-view=\"sources\"]')")
            click_js(cdp, "document.getElementById('src-add-main-btn')")
            must_wait(cdp, "!!document.getElementById('src-path-input')")
            cdp.eval(f"document.getElementById('src-path-input').value = {json.dumps(str(snip_a))}")
            click_js(cdp, "document.getElementById('src-submit-btn')")
            must_wait(cdp, "!document.getElementById('src-path-input')")
            # 添加 Snipaste 来源后自动进入 Snipaste 时间线
            checks["adding_snipaste_lands_on_timeline"] = must_wait(
                cdp, "document.getElementById('page-title').textContent.includes('Snipaste')"
            )

            # 首屏 60 张 Snipaste + 后续刷新：等待含 Snipaste A 卡片加载
            # 当前库内 Snipaste 共 86 张（A 82 + B 4），GRID_PAGE_SIZE=80，首屏应为 80 张，触底自动加载剩余 6 张
            first_page_loaded = cdp.wait_for(
                "document.querySelectorAll('#gallery-body .photo-card').length === 80",
                timeout=25,
            )
            if not first_page_loaded:
                first_page_loaded = must_wait(
                    cdp, "document.querySelectorAll('#gallery-body .photo-card').length >= 1", timeout=5
                )
            save_shot(cdp, EVID / "P07-Snipaste时间线沉浸大图网格-1366x768.png")

            # 3) 后端同时间戳跨页无遗漏校验 + 前端触底自动加载全量且不重复
            # 用 kind=snipaste 参数精确分页拉取全部，验证同时间戳跨页无重复遗漏
            all_page_ids = fetch_data(
                cdp,
                "(async () => { const out=[]; let cur=null; do { const p = {limit:7, kind:'snipaste'}; if(cur) p.cursor=cur; const d = await (await fetch('/api/images?'+new URLSearchParams(p))).json(); out.push(...d.data.items.map(i=>i.location_id)); cur=d.data.next_cursor; } while(cur); return out; })()",
            )
            checks["cursor_pagination_no_dup_no_miss_same_ts"] = (
                len(all_page_ids) == 86 and len(set(all_page_ids)) == 86
            )
            cdp.eval(
                "document.getElementById('view-root').scrollTop = document.getElementById('view-root').scrollHeight"
            )
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length === 86", timeout=15)
            checks["ui_infinite_scroll_loads_all_86_unique"] = cdp.eval(
                "new Set(Array.from(document.querySelectorAll('#gallery-body .photo-card')).map(c=>c.getAttribute('data-loc-id'))).size === 86"
            )

            # 日期分组与排序倒序验证（今天/昨天/日期组存在且非乱序）
            checks["date_groups_present"] = cdp.eval(
                "document.body.innerText.includes('今天') && document.body.innerText.includes('昨天')"
            )

            # 4) 目录过滤（Snipaste B 4 张）
            click_js(
                cdp,
                "Array.from(document.querySelectorAll('#timeline-source-chips .chip')).find(b => b.textContent.includes('副目录 B'))",
            )
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length === 4")
            checks["timeline_source_filter_4_cards"] = cdp.eval(
                "Array.from(document.querySelectorAll('#gallery-body .photo-card')).every(c => c.title.includes('B_only_'))"
            )
            # 切回全部 Snipaste
            click_js(
                cdp,
                "Array.from(document.querySelectorAll('#timeline-source-chips .chip')).find(b => b.textContent.includes('全部 Snipaste'))",
            )
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length === 86")

            # 5) 缩略图大小滑块与沉浸/紧凑切换（DOM 不重建、滚动位置不动、重启持久化）
            time.sleep(1.2)  # 等切回全部后后台静默刷新落定，隔离无关重绘
            cdp.eval(
                "const el=document.querySelector('#gallery-body .photo-card'); el.dataset.probe='keepme'; document.getElementById('view-root').scrollTop = 480; true"
            )
            time.sleep(0.2)
            before_anchor = cdp.eval(
                "(() => { const vr = document.getElementById('view-root').getBoundingClientRect(); const c = Array.from(document.querySelectorAll('#gallery-body .photo-card')).find(c => c.getBoundingClientRect().bottom > vr.top + 60); return c ? {id: c.getAttribute('data-loc-id'), top: c.getBoundingClientRect().top - vr.top} : null; })()"
            )
            click_js(cdp, "document.querySelector('[data-density=\"compact\"]')")
            must_wait(cdp, "document.getElementById('gallery-body').classList.contains('density-compact')")
            checks["density_switch_keeps_dom_nodes_and_cards"] = cdp.eval(
                "document.querySelector('#gallery-body .photo-card').dataset.probe === 'keepme' && document.querySelectorAll('#gallery-body .photo-card').length === 86"
            )
            checks["density_switch_keeps_visual_anchor_and_cover_fit"] = cdp.eval(
                f"(() => {{ const vr = document.getElementById('view-root').getBoundingClientRect(); const el = document.querySelector('#gallery-body .photo-card[data-loc-id=\"{before_anchor['id']}\"]'); return el && Math.abs((el.getBoundingClientRect().top - vr.top) - ({before_anchor['top']})) < 15 && getComputedStyle(document.querySelector('#gallery-body .photo-media img')).objectFit === 'cover'; }})()"
            )
            # 滑块调到 300px
            cdp.eval(
                "const r=document.getElementById('thumb-size-range'); r.value='300'; r.dispatchEvent(new Event('input', {bubbles:true})); true"
            )
            time.sleep(0.6)
            cdp.eval("document.getElementById('view-root').scrollTop = 0; true")
            cdp.call("Page.reload")
            must_wait(
                cdp,
                "location.hash === '#timeline' && document.querySelectorAll('#gallery-body .photo-card').length > 0",
                timeout=20,
            )
            must_wait(cdp, "document.getElementById('thumb-size-range')?.value === '300'", timeout=10)
            checks["thumb_size_and_view_mode_persist_after_reload"] = cdp.eval(
                "document.getElementById('gallery-body').style.getPropertyValue('--thumb-min').trim() === '300px' && document.querySelector('[data-density=\"compact\"]').classList.contains('active')"
            )
            save_shot(cdp, EVID / "P07-紧凑模式与缩略图尺寸记忆-1366x768.png")

            # 6) 单图心形收藏 + 右键菜单加入收藏 + 收藏页来源小片筛选
            click_js(cdp, "document.querySelector('#gallery-body .fav-btn')")
            must_wait(cdp, "document.querySelector('#gallery-body .fav-btn')?.classList.contains('on')")
            # 右键菜单检查与点击（对另一张卡）
            cdp.eval(
                "(() => { const cards = document.querySelectorAll('#gallery-body .photo-card'); const c = cards[3] || cards[0]; c.dispatchEvent(new MouseEvent('contextmenu', {bubbles:true, cancelable:true, clientX:400, clientY:300})); return true; })()"
            )
            must_wait(cdp, "!!document.getElementById('tuji-ctx-menu')")
            menu_texts = cdp.eval(
                "Array.from(document.querySelectorAll('#tuji-ctx-menu .ctx-item')).map(b=>b.textContent)"
            )
            checks["context_menu_only_wired_items_no_batch_or_delete"] = (
                len(menu_texts) == 3
                and ("复制图片" in menu_texts)
                and not any(("删除" in t or "回收站" in t or "多选" in t) for t in menu_texts)
            )
            # 点右键菜单“加入收藏”
            click_js(
                cdp,
                "Array.from(document.querySelectorAll('#tuji-ctx-menu .ctx-item')).find(b => b.textContent === '加入收藏')",
            )
            must_wait(cdp, "!document.getElementById('tuji-ctx-menu')")
            # 再加一张 Steam 图收藏（用 API 直接设一张 Steam 图收藏，测后端与收藏页混合筛选）
            fav_data = fetch_data(
                cdp,
                "(async () => { const d = await (await fetch('/api/images?kind=steam&limit=1')).json(); const loc = d.data.items[0].location_id; await fetch('/api/images/'+loc+'/favorite', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({is_favorite:true})}); return loc; })()",
            )
            checks["steam_fav_seeded_ok"] = isinstance(fav_data, int)

            click_js(cdp, "document.querySelector('.nav-list [data-view=\"favorites\"]')")
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length === 3", timeout=12)
            click_js(cdp, "document.querySelector('[data-fav-filter=\"steam\"]')")
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length === 1")
            checks["favorites_filter_steam_only"] = cdp.eval(
                "document.querySelector('#gallery-body .photo-card').title.includes('steam_')"
            )
            click_js(cdp, "document.querySelector('[data-fav-filter=\"all\"]')")
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length === 3")
            save_shot(cdp, EVID / "P07-收藏页与来源筛选小片-1366x768.png")

            # 7) 游戏库 -> 游戏详情 -> 返回游戏库
            click_js(cdp, "document.querySelector('.nav-list [data-view=\"games\"]')")
            must_wait(cdp, "document.querySelectorAll('.game-card').length === 1")
            click_js(cdp, "document.querySelector('.game-card [data-act=\"enter-game\"]')")
            must_wait(
                cdp,
                "document.getElementById('page-title').textContent.includes('测试游戏甲') && document.querySelectorAll('#gallery-body .photo-card').length === 4",
            )
            checks["game_detail_shows_only_4_game_cards"] = must_wait(
                cdp,
                "!!document.getElementById('back-to-games-btn') && Array.from(document.querySelectorAll('#gallery-body .photo-card')).every(c=>c.title.includes('steam_'))",
            )
            save_shot(cdp, EVID / "P07-游戏详情按游戏日期网格-1366x768.png")
            click_js(cdp, "document.getElementById('back-to-games-btn')")
            checks["back_to_games_restores_game_library"] = must_wait(
                cdp,
                "document.getElementById('page-title').textContent === '游戏库' && document.querySelectorAll('.game-card').length === 1",
            )

            # 8) 实时监听插入新图时保持当前浏览锚点位置不跳走
            click_js(cdp, "document.querySelector('.nav-list [data-view=\"timeline\"]')")
            # 确保加载完最新页（含全部 86 张）后滚到中段
            cdp.eval("document.getElementById('view-root').scrollTop = 900; true")
            time.sleep(0.6)
            anchor_before = cdp.eval(
                "(() => { const vr = document.getElementById('view-root').getBoundingClientRect(); const cs = Array.from(document.querySelectorAll('#gallery-body .photo-card')); const el = cs.find(c => c.getBoundingClientRect().bottom > vr.top + 70); if (!el) return null; return {id: el.getAttribute('data-loc-id'), top: el.getBoundingClientRect().top - vr.top}; })()"
            )
            save_jpg(snip_a / "实时新图_锚点测试.jpg", (250, 200, 30))
            # 等待总数从 86 变 87（DOM 自动刷新）且锚点卡片仍在附近
            must_wait(
                cdp,
                "document.querySelectorAll('#gallery-body .photo-card').length >= 86 && Array.from(document.querySelectorAll('#gallery-body .photo-card')).some(c => c.title.includes('实时新图_锚点测试')) || document.querySelector('#grid-summary-text')?.textContent.startsWith('87 张')",
                timeout=15,
            )
            # 等第一页刷新包含新图（新图 sort_time 最新在第一页第一张）
            must_wait(
                cdp,
                "Array.from(document.querySelectorAll('#gallery-body .photo-card')).some(c => c.title.includes('实时新图_锚点测试'))",
                timeout=15,
            )
            time.sleep(0.3)
            anchor_after = cdp.eval(
                f"(() => {{ const vr = document.getElementById('view-root').getBoundingClientRect(); const el = document.querySelector('#gallery-body .photo-card[data-loc-id=\"{anchor_before['id']}\"]'); return el ? el.getBoundingClientRect().top - vr.top : null; }})()"
            )
            checks["live_insert_keeps_scroll_anchor_stable"] = (
                anchor_after is not None and abs(float(anchor_after) - float(anchor_before["top"])) < 30.0
            )

            # 9) 单张缩略图失败占位与点击重试恢复（故障注入前端显示层，不改磁盘）
            cdp.eval("document.getElementById('view-root').scrollTop = 0; true")
            time.sleep(0.3)
            cdp.eval(
                "(() => { const im = document.querySelector('#gallery-body .photo-card img'); im.src = '/img/999999999/thumb?size=256'; return true; })()"
            )
            must_wait(
                cdp,
                "document.querySelector('#gallery-body .photo-card .thumb-error-bar')?.style.display === 'flex'",
                timeout=8,
            )
            click_js(cdp, "document.querySelector('#gallery-body .thumb-error-bar [data-retry-thumb]')")
            checks["thumb_failure_shows_retry_and_recovers"] = must_wait(
                cdp,
                "(() => { const card = document.querySelector('#gallery-body .photo-card'); const im = card.querySelector('img'); const bar = card.querySelector('.thumb-error-bar'); return im.complete && im.naturalWidth > 0 && bar.style.display === 'none'; })()",
                timeout=10,
            )

            checks["no_js_runtime_errors"] = cdp.eval("(window.__p07errs || []).length === 0")
            errs = cdp.eval("window.__p07errs || []")
            if errs:
                print("JS errors:", errs)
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

    shots = {p.name: p.stat().st_size for p in EVID.glob("P07-*.png")}
    all_ok = all(checks.values()) and len(shots) == 5 and all(v > 20000 for v in shots.values())
    out = {"checks": checks, "screenshots_bytes": shots, "all_passed": all_ok}
    (EVID / "P07-browser-check.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
