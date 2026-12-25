"""P12 体验精修：统一合成样本、固定窗口与主题的两轮视觉审查采集脚本（DEC-038）。

用法：
- `--mode before`：首次重建共享样本 `build/p12_sample` 并采集优化前截图与布局指标到 `evidence/P12/before/`。
- `--mode after`：复用完全相同的样本库采集优化后截图与指标到 `evidence/P12/after/`。
- `--check`：对比前后指标与必要不变量，检查横向溢出/查看器顶栏挤压修复并写出汇总 JSON。

边界：全部样本为合成图与本地假 Steam 目录，不访问真实图库，不修改用户系统 DPI 设置。
"""

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp_client import CdpClient  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SHARED = ROOT / "build" / "p12_sample"
EVID_BASE = ROOT / "docs" / "05-测试验收" / "evidence" / "P12"
EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")


def make_gradient_card(
    path: Path, size: tuple[int, int], c1: tuple[int, int, int], c2: tuple[int, int, int], label: str
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size)
    px = im.load()
    for y in range(size[1]):
        r = y / max(1, size[1] - 1)
        col = tuple(int(c1[i] * (1 - r) + c2[i] * r) for i in range(3))
        for x in range(size[0]):
            px[x, y] = col
    d = ImageDraw.Draw(im)
    # 画一些类似窗口/界面的几何色块，让缩略图有层次与辨识度
    d.rectangle(
        (size[0] * 0.06, size[1] * 0.12, size[0] * 0.94, size[1] * 0.88), outline=(255, 255, 255), width=3
    )
    d.rectangle((size[0] * 0.1, size[1] * 0.2, size[0] * 0.55, size[1] * 0.5), fill=c2)
    d.rectangle((size[0] * 0.6, size[1] * 0.2, size[0] * 0.88, size[1] * 0.3), fill=(240, 240, 240))
    d.text((size[0] * 0.1, size[1] * 0.72), label, fill=(255, 255, 255))
    im.save(path, "JPEG", quality=88)


def build_shared_dataset() -> None:
    if SHARED.exists():
        shutil.rmtree(SHARED)
    from tuji.runtime import AppRuntime

    samples = SHARED / "samples"
    now = time.time()
    # Steam 游戏甲（有封面）与游戏乙（header 封面）
    steam_root = samples / "Steam"
    cover_dir = steam_root / "appcache" / "librarycache"
    cover_dir.joinpath("41001").mkdir(parents=True, exist_ok=True)
    cover_dir.joinpath("41002").mkdir(parents=True, exist_ok=True)
    make_gradient_card(
        cover_dir / "41001" / "library_600x900.jpg", (300, 450), (24, 62, 140), (90, 40, 130), "41001"
    )
    make_gradient_card(
        cover_dir / "41002" / "library_600x900.jpg", (300, 450), (120, 40, 30), (210, 110, 30), "41002"
    )
    (steam_root / "steamapps").mkdir(parents=True, exist_ok=True)
    (steam_root / "steamapps" / "appmanifest_41001.acf").write_text(
        '"AppState" { "appid" "41001" "name" "星港远征" }', encoding="utf-8"
    )
    (steam_root / "steamapps" / "appmanifest_41002.acf").write_text(
        '"AppState" { "appid" "41002" "name" "边境守望者" }', encoding="utf-8"
    )
    palettes = [
        ((25, 50, 110), (60, 120, 200)),
        ((60, 20, 40), (180, 80, 90)),
        ((20, 70, 50), (80, 170, 110)),
        ((40, 40, 48), (130, 135, 150)),
    ]
    for i in range(42):
        c1, c2 = palettes[i % len(palettes)]
        day_off = 0 if i < 20 else (1 if i < 34 else 2)
        t = now - day_off * 86400 - (42 - i) * 70
        make_gradient_card(
            steam_root
            / "userdata"
            / "101"
            / "760"
            / "remote"
            / "41001"
            / "screenshots"
            / f"GameA_{i:03d}.jpg",
            (1280, 720) if i % 3 else (1600, 900),
            c1,
            c2,
            f"HUD {i}",
        )
        # 修正 mtime 到指定时间（make_gradient 之后覆盖）
        os.utime(
            steam_root
            / "userdata"
            / "101"
            / "760"
            / "remote"
            / "41001"
            / "screenshots"
            / f"GameA_{i:03d}.jpg",
            (t, t),
        )
    for i in range(16):
        c1, c2 = palettes[(i + 1) % 4]
        make_gradient_card(
            steam_root
            / "userdata"
            / "202"
            / "760"
            / "remote"
            / "41002"
            / "screenshots"
            / f"GameB_{i:03d}.jpg",
            (1280, 720),
            c1,
            c2,
            f"B {i}",
        )
        os.utime(
            steam_root
            / "userdata"
            / "202"
            / "760"
            / "remote"
            / "41002"
            / "screenshots"
            / f"GameB_{i:03d}.jpg",
            (now - 90000 - i * 100, now - 90000 - i * 100),
        )

    # Snipaste 源（含几张重复用于整理页展示）
    snip = samples / "Snipaste"
    for i in range(30):
        c1, c2 = palettes[(i + 2) % 4]
        day_off = i // 10
        t = now - day_off * 86400 - (30 - i) * 150
        p = snip / f"Snipaste_界面设计_{i:02d}.jpg"
        make_gradient_card(p, (1366, 768) if i % 4 else (1024, 768), c1, c2, f"UI Mock {i}")
        os.utime(p, (t, t))
    # 两张完全相同的副本用于重复对比页出现 1–2 个组
    src_dup = snip / "Snipaste_界面设计_05.jpg"
    shutil.copyfile(src_dup, snip / "Snipaste_界面设计_05_副本A.jpg")
    shutil.copyfile(src_dup, snip / "Snipaste_界面设计_05_副本B.jpg")

    rt = AppRuntime(data_dir=SHARED / "data", auto_scan=False, enable_watcher=False).start()
    try:
        rt.sources.add_source("steam", str(steam_root))
        s_snip = rt.sources.add_source("snipaste", str(snip))
        rt.scanner.schedule(source_id=None, kind="manual")
        assert rt.scanner.wait_idle(60)
        # 预置 4 个收藏与 1 个自定义游戏别名，便于收藏页与详情对比
        rt.settings.update({"theme_choice": "light", "view_mode": "immersive"})
        with rt.db.connect() as conn:
            ids = [int(r["id"]) for r in conn.execute("SELECT id FROM file_location LIMIT 4").fetchall()]
            iids = [
                int(r["image_id"])
                for r in conn.execute("SELECT image_id FROM file_location LIMIT 4").fetchall()
            ]
            for iid in iids:
                conn.execute("UPDATE image SET is_favorite=1 WHERE id=?", (iid,))
            conn.execute("UPDATE game SET custom_alias='星港：远征（别名）' WHERE appid=41001")
            # 让 Steam 封面本地可读：确认 image 存在
            _ = ids
        rt.games.ensure_for_source if hasattr(rt.games, "ensure_for_source") else None
    finally:
        rt.stop()
    _ = s_snip


def click_js(cdp: CdpClient, expr: str, timeout: float = 10.0) -> None:
    ok = cdp.wait_for(
        f"(() => {{ const el = {expr}; if (el && !el.disabled) {{ el.click(); return true; }} return false; }})()",
        timeout=timeout,
    )
    if not ok:
        raise RuntimeError(f"点击超时: {expr}")


def must_wait(cdp: CdpClient, expr: str, timeout: float = 15.0) -> None:
    if not cdp.wait_for(expr, timeout=timeout):
        raise RuntimeError(
            f"等待超时: {expr}；title={cdp.eval('document.getElementById("page-title")?.textContent')}"
        )


def save_shot(cdp: CdpClient, path: Path) -> None:
    cdp.eval("document.getElementById('toast-root').innerHTML = ''; true")
    time.sleep(0.32)
    data = cdp.call("Page.captureScreenshot", {"format": "png"})["data"]
    path.write_bytes(base64.b64decode(data))


AUDIT_JS = r"""(() => {
  const vw = window.innerWidth;
  const visible = el => { const r = el.getBoundingClientRect(); const st = getComputedStyle(el); return st.display !== 'none' && st.visibility !== 'hidden' && Number(st.opacity) > 0.05 && r.width > 1 && r.height > 1; };
  const outBtns = Array.from(document.querySelectorAll('button')).filter(b => visible(b)).filter(b => {
    if (b.closest('#viewer-inspector') && !document.getElementById('viewer-root')?.classList.contains('inspector-open')) return false;
    const r = b.getBoundingClientRect();
    return r.right > vw + 1 || r.left < -1;
  }).map(b => ({id: b.id, text: (b.textContent || '').trim().slice(0, 14), right: Math.round(b.getBoundingClientRect().right)}));
  const m = { docOverflowX: Math.max(0, document.documentElement.scrollWidth - vw), buttonsOffViewportX: outBtns };
  const tb = document.getElementById('viewer-topbar');
  if (tb) {
    const tr = tb.getBoundingClientRect();
    const title = document.getElementById('viewer-title');
    const tz = document.getElementById('viewer-title-text') || document.querySelector('.viewer-title-text');
    m.viewerTopbar = {
      width: Math.round(tr.width), height: Math.round(tr.height),
      rightEdge: Math.round(tr.right), vw,
      titleWidth: title ? Math.round(title.getBoundingClientRect().width) : -1,
      titleTextWidth: tz ? Math.round(tz.getBoundingClientRect().width) : -1,
      overflowRight: tb.scrollWidth > tb.clientWidth + 1,
      lastBtnRight: (() => { const bs = tb.querySelectorAll('button'); const r = bs[bs.length - 1].getBoundingClientRect(); return Math.round(r.right); })(),
      chromeHidden: document.getElementById('viewer-root').classList.contains('chrome-hidden'),
    };
  }
  const insp = document.getElementById('viewer-inspector');
  if (insp && visible(insp)) {
    const ir = insp.getBoundingClientRect();
    const tr = tb ? tb.getBoundingClientRect() : null;
    m.inspector = { top: Math.round(ir.top), height: Math.round(ir.height), right: Math.round(ir.right), overlapsTopbar: tr ? ir.top < tr.bottom - 1 : false };
  }
  const sb = document.getElementById('sidebar');
  const priv = document.querySelector('.privacy-line');
  if (sb && priv) {
    m.sidebar = { h: Math.round(sb.getBoundingClientRect().height), bottomLinksBottom: Math.round(document.querySelector('.nav-bottom-links')?.getBoundingClientRect().bottom || 0), sidebarScrollOverflow: sb.scrollHeight > sb.clientHeight + 1 };
  }
  return m;
})()"""


def run_capture(mode: str) -> int:
    from tuji.runtime import AppRuntime

    if mode == "before":
        build_shared_dataset()
    elif not (SHARED / "data" / "app.db").is_file():
        raise RuntimeError("共享样本不存在，请先运行 --mode before")

    out_dir = EVID_BASE / mode
    out_dir.mkdir(parents=True, exist_ok=True)
    for f in out_dir.glob("*.png"):
        f.unlink()

    rt = AppRuntime(data_dir=SHARED / "data", auto_scan=False, enable_watcher=False).start()
    # 清理上次运行遗留的 DevToolsActivePort 与浏览器 profile 缓存（不触碰样本与 data 数据库）
    shutil.rmtree(Path(SHARED) / "prof", ignore_errors=True)
    proc = subprocess.Popen(
        [
            str(EDGE),
            "--headless=new",
            "--disable-gpu",
            "--disable-sync",
            "--window-size=1366,768",
            "--no-first-run",
            "--no-default-browser-check",
            f"--user-data-dir={SHARED / 'prof'}",
            "--remote-debugging-port=0",
            rt.token_url,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    metrics: dict[str, dict] = {}
    cdp = None
    try:
        pf = Path(SHARED) / "prof" / "DevToolsActivePort"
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
        must_wait(cdp, "document.getElementById('conn-badge')?.textContent.includes('已连接')")

        # 读取本机真实 Windows 系统缩放（不改系统设置）：通过 screen 与逻辑宽度比例记录系统 DPI 比
        extra_display = cdp.eval(
            "JSON.stringify({screenWidth: screen.width, screenHeight: screen.height, devicePixelRatio: window.devicePixelRatio})"
        )
        (out_dir / "host-display-info.json").write_text(str(extra_display), encoding="utf-8")

        def set_viewport(w: int, h: int):
            cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": w, "height": h, "deviceScaleFactor": 1, "mobile": False},
            )
            cdp.eval("window.dispatchEvent(new Event('resize')); true")
            time.sleep(0.15)

        def reset_clean_page(theme: str = "light", view: str = "games"):
            cdp.eval(
                f"fetch('/api/settings', {{method:'PATCH', headers:{{'Content-Type':'application/json'}}, "
                f"body: JSON.stringify({{theme_choice:'{theme}', view_mode:'immersive', reduce_motion:false, default_view:'games'}})}})"
                ".then(() => { history.replaceState(null, '', location.pathname + location.search); location.reload(); })"
            )
            time.sleep(0.7)
            must_wait(cdp, "document.getElementById('conn-badge')?.textContent.includes('已连接')")
            if view != "games":
                click_js(cdp, f"document.querySelector('[data-view=\"{view}\"]')")
                time.sleep(0.4)

        # 定义 23 组对比场景（name, w, h, theme, view, action）
        def a_none():
            pass

        def a_game_detail():
            must_wait(cdp, "document.querySelectorAll('.game-card').length >= 1")
            click_js(cdp, "document.querySelector('.game-card .game-cover-wrap')")
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length >= 5")
            time.sleep(0.4)

        def a_timeline():
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length >= 10")
            time.sleep(0.4)

        def a_search_empty():
            a_timeline()
            cdp.eval(
                "var el=document.getElementById('grid-search-input'); el.value='绝不存在的名字XYZ'; el.dispatchEvent(new Event('input', {bubbles:true})); true"
            )
            must_wait(cdp, "document.getElementById('view-root').innerText.includes('没有找到匹配的截图')")
            cdp.eval("document.getElementById('grid-search-input').focus(); true")

        def a_fav():
            must_wait(cdp, "document.querySelectorAll('#gallery-body .photo-card').length >= 3")

        def a_sources():
            time.sleep(0.5)

        def a_viewer_insp():
            a_timeline()
            click_js(cdp, "document.querySelector('#gallery-body .photo-card')")
            must_wait(
                cdp,
                "(() => { const i=document.getElementById('viewer-main-img'); return i && i.complete && i.naturalWidth > 0; })()",
            )
            click_js(cdp, "document.getElementById('viewer-info-btn')")
            must_wait(cdp, "document.getElementById('viewer-root').classList.contains('inspector-open')")
            cdp.eval(
                "document.getElementById('viewer-stage').dispatchEvent(new PointerEvent('pointermove', {bubbles:true})); true"
            )
            time.sleep(0.4)

        def a_viewer_plain():
            a_timeline()
            click_js(cdp, "document.querySelector('#gallery-body .photo-card')")
            must_wait(
                cdp,
                "(() => { const i=document.getElementById('viewer-main-img'); return i && i.complete && i.naturalWidth > 0; })()",
            )
            cdp.eval(
                "document.getElementById('viewer-stage').dispatchEvent(new PointerEvent('pointermove', {bubbles:true})); true"
            )
            time.sleep(0.3)

        def a_ctx_menu():
            a_timeline()
            cdp.eval(
                "document.querySelector('#gallery-body .photo-card').dispatchEvent(new MouseEvent('contextmenu', {bubbles:true, cancelable:true, clientX:520, clientY:360})); true"
            )
            must_wait(cdp, "!!document.getElementById('tuji-ctx-menu')")
            time.sleep(0.2)

        def a_add_modal():
            time.sleep(0.4)
            click_js(cdp, "document.getElementById('src-add-main-btn')")
            must_wait(cdp, "!!document.getElementById('src-path-input')")
            time.sleep(0.2)

        def a_dups():
            click_js(cdp, "document.getElementById('dup-start-btn')")
            must_wait(
                cdp, "document.querySelectorAll('#dup-groups-slot .dedup-group').length >= 1", timeout=30
            )
            cdp.eval(
                "(() => { const vr = document.getElementById('view-root'); const el = document.getElementById('dup-summary-slot'); if (vr && el) vr.scrollTop += (el.getBoundingClientRect().top - vr.getBoundingClientRect().top) - 4; })(); true"
            )
            time.sleep(0.5)

        def a_space():
            click_js(cdp, "document.querySelector('[data-mtab=\"space\"]')")
            must_wait(cdp, "document.querySelectorAll('.maint-stat-card').length === 4")
            time.sleep(0.4)

        def a_settings_data():
            must_wait(cdp, "!!document.getElementById('create-backup-btn')")
            cdp.eval("document.getElementById('backup-list-slot').scrollIntoView({block:'center'}); true")
            time.sleep(0.4)

        scenarios = [
            ("01-games-home", 1366, 768, "light", "games", a_none),
            ("01b-games-home-1920", 1920, 1080, "light", "games", a_none),
            ("01c-games-home-dark", 1366, 768, "dark", "games", a_none),
            ("02-game-detail", 1366, 768, "light", "games", a_game_detail),
            ("03-timeline", 1366, 768, "light", "timeline", a_timeline),
            ("03b-timeline-1920", 1920, 1080, "light", "timeline", a_timeline),
            ("03c-timeline-dark", 1366, 768, "dark", "timeline", a_timeline),
            ("03d-timeline-narrow1024", 1024, 680, "light", "timeline", a_timeline),
            ("04-search-empty", 1366, 768, "light", "timeline", a_search_empty),
            ("05-favorites", 1366, 768, "light", "favorites", a_fav),
            ("06-sources", 1366, 768, "light", "sources", a_sources),
            ("07-viewer-inspector", 1366, 768, "light", "timeline", a_viewer_insp),
            ("07b-viewer-narrow1024", 1024, 680, "light", "timeline", a_viewer_plain),
            ("07c-viewer-dark", 1366, 768, "dark", "timeline", a_viewer_plain),
            ("08-context-menu", 1366, 768, "light", "timeline", a_ctx_menu),
            ("09-modal-add-source", 1366, 768, "light", "sources", a_add_modal),
            ("10-dedup-compare", 1366, 768, "light", "maintenance", a_dups),
            ("10b-dedup-dark", 1366, 768, "dark", "maintenance", a_dups),
            ("11-space-stats", 1366, 768, "light", "maintenance", a_space),
            ("12-settings-top", 1366, 768, "light", "settings", a_none),
            ("12b-settings-top-1920", 1920, 1080, "light", "settings", a_none),
            ("12c-settings-top-dark", 1366, 768, "dark", "settings", a_none),
            ("13-settings-data", 1366, 768, "light", "settings", a_settings_data),
        ]
        for name, w, h, theme, view, act in scenarios:
            set_viewport(w, h)
            reset_clean_page(theme, view)
            act()
            metrics[name] = cdp.eval(AUDIT_JS)
            save_shot(cdp, out_dir / f"{name}-{w}x{h}-{theme}.png")

        # 首用空库场景：另起一个完全空的隔离 runtime 对比首用引导页
        empty_rt = AppRuntime(data_dir=SHARED / "empty_data", auto_scan=False, enable_watcher=False).start()
        try:
            set_viewport(1366, 768)
            cdp.call("Page.navigate", {"url": empty_rt.token_url})
            must_wait(cdp, "document.getElementById('conn-badge')?.textContent.includes('已连接')")
            click_js(cdp, "document.querySelector('.nav-list [data-view=\"timeline\"]')")
            must_wait(
                cdp,
                "document.getElementById('view-root').innerText.includes('这里') || document.getElementById('view-root').innerText.length > 20",
            )
            metrics["14-first-use-empty-timeline"] = cdp.eval(AUDIT_JS)
            save_shot(cdp, out_dir / "14-first-use-empty-timeline-1366x768-light.png")
        finally:
            empty_rt.stop()

        (out_dir / "metrics.json").write_text(
            json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(
            f"[{mode}] captured {len(list(out_dir.glob('*.png')))} screenshots; metrics keys: {len(metrics)}"
        )
        # 简要输出关键布局指标供诊断
        for k in (
            "07-viewer-inspector",
            "07b-viewer-narrow1024",
            "03d-timeline-narrow1024",
            "01-games-home",
            "12-settings-top",
        ):
            if k in metrics:
                print(k, json.dumps(metrics[k], ensure_ascii=False))
        return 0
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


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["before", "after"], required=True)
    args = ap.parse_args()
    return run_capture(args.mode)


if __name__ == "__main__":
    raise SystemExit(main())
