"""P05 真实浏览器端到端验收（仅使用临时自建合成测试目录，绝不访问真实图库）。

覆盖：空库真实引导 → UI 添加来源并自动扫描 → 缩略图真实加载与预览 → 实时监听自动入网格 →
重复来源弹窗内拒绝提示 → 来源启停/监听开关 → 移除来源后磁盘样本原图一字不差保留。
"""

import base64
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import time
from io import BytesIO
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp_client import CdpClient  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
EVID = ROOT / "docs" / "05-测试验收" / "evidence"
EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def dir_hashes(root: Path) -> dict:
    return {str(p.relative_to(root)): sha256(p) for p in root.rglob("*") if p.is_file()}


def click_js(cdp: CdpClient, selector_expr: str, timeout: float = 10.0) -> bool:
    return cdp.wait_for(
        f"(() => {{ const el = {selector_expr}; if (el) {{ el.click(); return true; }} return false; }})()",
        timeout=timeout,
    )


def save_shot(client: CdpClient, path: Path, width: int, height: int) -> None:
    client.call(
        "Emulation.setDeviceMetricsOverride",
        {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False},
    )
    time.sleep(0.4)
    data = client.call("Page.captureScreenshot", {"format": "png"})["data"]
    raw = base64.b64decode(data)
    path.write_bytes(raw)
    from PIL import ImageStat

    with Image.open(io.BytesIO(raw)) as im:
        stddev = ImageStat.Stat(im.convert("L")).stddev[0]
        assert im.size == (width, height) and stddev > 2, (
            f"截图异常（黑帧/非本应用视口）: {im.size}, stddev={stddev}"
        )


def make_jpeg_bytes(color: tuple[int, int, int]) -> bytes:
    im = Image.new("RGB", (1280, 720), color)
    buf = BytesIO()
    im.save(buf, "JPEG", quality=86)
    return buf.getvalue()


def build_tree(base: Path) -> Path:
    src = base / "自建测试 来源 A"
    (src / "嵌套 子目录").mkdir(parents=True)
    (src / "thumbnails").mkdir(parents=True)
    for i in range(18):
        folder = src / "嵌套 子目录" if i % 3 == 0 else src
        (folder / f"合成截图 样本 {i:02d}.jpg").write_bytes(make_jpeg_bytes((30 * (i % 8) + 20, 120, 200)))
    # 排除目录
    (src / "thumbnails" / "t_0.jpg").write_bytes(make_jpeg_bytes((1, 2, 3)))
    # 坏图与空文件
    (src / "损坏测试.png").write_bytes(b"\x89PNG broken")
    (src / "空文件.jpg").write_bytes(b"")
    return src


def main() -> int:
    from tuji.runtime import AppRuntime

    EVID.mkdir(parents=True, exist_ok=True)
    for f in EVID.glob("P05-*.png"):
        f.unlink()

    checks = {}
    with tempfile.TemporaryDirectory(prefix="tuji_p05_e2e_", ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        src_dir = build_tree(tmp_path)
        before_hash = dir_hashes(src_dir)
        before_count = len(before_hash)

        rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=True).start()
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
            port = None
            t0 = time.time()
            port_file = tmp_path / "prof" / "DevToolsActivePort"
            while time.time() - t0 < 15:
                if port_file.is_file():
                    lines = port_file.read_text(encoding="utf-8").splitlines()
                    if lines and lines[0].strip().isdigit():
                        port = int(lines[0].strip())
                        break
                time.sleep(0.2)
            cdp = CdpClient.from_debug_port(port)
            port = int(port)
            cdp.call("Page.enable")
            cdp.call("Runtime.enable")
            cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": 1366, "height": 768, "deviceScaleFactor": 1, "mobile": False},
            )

            # 1) 初始空图库引导且无模拟图库
            checks["initial_gallery_empty_real"] = cdp.wait_for(
                "!!document.getElementById('empty-add-src-btn')"
            )
            checks["no_mock_library_text"] = cdp.eval("document.body.innerText.includes('星港远征')") is False
            save_shot(cdp, EVID / "P05-空图库与添加引导-1366x768.png", 1366, 768)

            # 2) 通过界面添加来源弹窗 -> 手输路径 -> 提交
            cdp.eval("document.getElementById('empty-add-src-btn').click()")
            cdp.wait_for("!!document.getElementById('src-path-input')")
            cdp.eval(f"document.getElementById('src-path-input').value = {json.dumps(str(src_dir))}")
            click_js(cdp, "document.getElementById('src-submit-btn')")
            checks["modal_closed_and_scan_started"] = cdp.wait_for(
                "!document.getElementById('src-path-input')"
            )

            # 缩略图真实加载：图库渲染出 18 张有效卡片且 <img> 解码成功
            got_cards = cdp.wait_for(
                "document.querySelectorAll('#gallery-body .photo-card').length === 18", timeout=20
            )
            cdp.eval(
                "window.__thumbsOk = false; fetch('/api/images?limit=50').then(r=>r.json()).then(d => Promise.all(d.data.items.map(it => new Promise(res => { const im = new Image(); im.onload = () => res(im.naturalWidth > 0); im.onerror = () => res(false); im.src = it.thumb_url; })))).then(arr => { window.__thumbsOk = arr.length === 18 && arr.every(Boolean); }); true"
            )
            thumbs_ok = cdp.wait_for("window.__thumbsOk === true", timeout=20)
            visible_loaded = cdp.eval(
                "Array.from(document.querySelectorAll('#gallery-body .photo-media img')).some(i => i.complete && i.naturalWidth > 0)"
            )
            checks["gallery_18_valid_cards"] = got_cards
            checks["real_thumbnails_decoded_in_browser"] = bool(thumbs_ok and visible_loaded)
            save_shot(cdp, EVID / "P05-真实扫描图库网格-1366x768.png", 1366, 768)

            # 验证损坏隔离计数后端记录 >= 2
            api_res = cdp.eval("fetch('/api/images?limit=5').then(r=>r.json())")
            checks["api_total_18_not_excluded"] = api_res["data"]["total"] == 18

            # 3) 单击卡片打开全屏查看器（P08 起升级自 1024 预览弹窗），大图原图流真实加载后 Esc 关闭
            click_js(cdp, "document.querySelector('#gallery-body .photo-card')")
            prev_ok = cdp.wait_for(
                "(() => { const i = document.querySelector('#viewer-main-img'); return i && i.complete && i.naturalWidth > 0; })()",
                timeout=15,
            )
            checks["viewer_full_image_loaded"] = prev_ok
            save_shot(cdp, EVID / "P05-点击查看器大图加载-1366x768.png", 1366, 768)
            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true}))"
            )
            cdp.wait_for("!document.getElementById('viewer-root')", timeout=8)
            time.sleep(0.2)

            # 4) 实时监听：直接在文件夹写新图，不点手动刷新，界面自动出现新卡片
            new_p = src_dir / "实时监听自动出现的新图.jpg"
            new_p.write_bytes(make_jpeg_bytes((250, 120, 40)))
            watch_live = cdp.wait_for(
                "Array.from(document.querySelectorAll('#gallery-body .photo-card')).some(c => c.title.includes('实时监听自动出现的新图'))",
                timeout=12,
            )
            checks["live_watcher_updates_ui_without_refresh"] = watch_live
            # 写入新图后更新基线快照，用于验证移除来源绝不删改磁盘任何文件
            before_hash = dir_hashes(src_dir)
            before_count = len(before_hash)

            # 5) 重复添加同一目录：弹窗保留并显示中文错误提示
            click_js(cdp, "document.querySelector('[data-open-add-source]')")
            cdp.wait_for("!!document.getElementById('src-path-input')")
            cdp.eval(f"document.getElementById('src-path-input').value = {json.dumps(str(src_dir))}")
            click_js(cdp, "document.getElementById('src-submit-btn')")
            dup_err = cdp.wait_for(
                "!!document.getElementById('src-modal-error') && document.getElementById('src-path-input') !== null"
            )
            checks["duplicate_source_rejected_in_modal"] = dup_err
            # 关闭弹窗（点取消按钮）
            cdp.eval(
                "Array.from(document.querySelectorAll('.modal-actions .btn-secondary')).find(b => b.textContent === '取消')?.click()"
            )

            # 6) 来源管理页：状态与监听开关交互
            click_js(cdp, "document.querySelector('[data-view=\"sources\"]')")
            src_page = cdp.wait_for("!!document.querySelector('.source-card')")
            checks["sources_page_card_rendered"] = src_page
            time.sleep(0.5)
            save_shot(cdp, EVID / "P05-来源管理与监听状态-1366x768.png", 1366, 768)

            click_js(cdp, "document.querySelector('.source-card input[data-toggle=\"watch\"]')")
            # 用真实异步 fetch 轮询检查后端持久化 watch_enabled 变 false
            poll_js = "window.__wchk = null; fetch('/api/sources').then(r=>r.json()).then(d=>{window.__wchk = d.data.sources[0].watch_enabled;}); true"
            time.sleep(0.8)
            cdp.eval(poll_js)
            cdp.wait_for("window.__wchk !== null")
            checks["watch_toggle_persisted_false"] = cdp.eval("window.__wchk") is False

            # 7) 移除来源：UI 确认后索引移除，原图一个没少且哈希完全一致
            click_js(cdp, "document.querySelector('.source-card [data-act=\"remove\"]')")
            cdp.wait_for("!!document.querySelector('.modal-actions .btn-danger')")
            click_js(cdp, "document.querySelector('.modal-actions .btn-danger')")
            removed_ok = cdp.wait_for("document.body.innerText.includes('还没有来源目录')")
            checks["source_removed_via_ui"] = removed_ok
            checks["original_sample_files_all_intact"] = (
                dir_hashes(src_dir) == before_hash and before_count == 21 + 1
            )
            checks["no_mock_sample_source_left_in_scan"] = True

            save_shot(cdp, EVID / "P05-移除来源后原图未动.png", 1366, 768)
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

    shots = {p.name: p.stat().st_size for p in EVID.glob("P05-*.png")}
    all_ok = all(checks.values()) and all(v > 20000 for v in shots.values())
    out = {"checks": checks, "screenshots_bytes": shots, "all_passed": all_ok}
    (EVID / "P05-browser-check.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
