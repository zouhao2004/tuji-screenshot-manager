"""生成 README / GitHub 展示用的预览图与 Banner（100% 合成样本，零用户隐私）。

- 界面截图来自本地临时合成样本库 build/p12_sample（若不存在则报错提示），截图前将页面可见绝对路径
  文本前缀替换为演示路径 D:\\Screenshots\\...，并仅展示纯合成游戏与截图，绝不包含真实用户名或私人目录。
- Banner 用 PIL 基于上述合成界面截图排版合成。
"""

import base64
import io
import shutil
import subprocess
import sys
import time
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "docs" / "assets"
EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")

sys.path.insert(0, str(ROOT / "scripts"))
from cdp_client import CdpClient  # noqa: E402


def make_round_card(img: Image.Image, w: int, h: int, radius: int = 16) -> Image.Image:
    resized = img.copy()
    resized.thumbnail((w, h), Image.LANCZOS)
    canvas = Image.new("RGBA", (w, h), (255, 255, 255, 255))
    ox, oy = (w - resized.width) // 2, (h - resized.height) // 2
    canvas.paste(resized, (ox, oy))
    mask = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(mask)
    d.rounded_rectangle((0, 0, w - 1, h - 1), radius=radius, fill=255)
    out = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    out.paste(canvas, (0, 0), mask)
    # 白色细边框
    bd = ImageDraw.Draw(out)
    bd.rounded_rectangle((1, 1, w - 2, h - 2), radius=radius, outline=(255, 255, 255, 230), width=3)
    return out


def main() -> int:
    from tuji.runtime import AppRuntime

    shared = ROOT / "build" / "p12_sample"
    if not (shared / "data" / "app.db").is_file():
        raise RuntimeError(
            "未找到合成样本库 build/p12_sample，请先运行 scripts/check_visual_p12.py --mode before"
        )

    ASSETS.mkdir(parents=True, exist_ok=True)
    # 使用独立的截图专用数据副本，避免改写原样本数据库
    shot_data = shared / "readme_shot_data"
    if shot_data.exists():
        shutil.rmtree(shot_data)
    shutil.copytree(
        shared / "data", shot_data, ignore=shutil.ignore_patterns("run", "server.json", "*.bak_v*")
    )

    rt = AppRuntime(data_dir=shot_data, auto_scan=False, enable_watcher=False).start()
    # 确保来源 label 是干净的短名（无个人路径）
    with rt.db.connect() as conn:
        conn.execute("UPDATE source SET label='Steam 游戏截图' WHERE kind='steam'")
        conn.execute("UPDATE source SET label='Snipaste 日常截图' WHERE kind='snipaste'")

    prof = shared / "readme_prof"
    shutil.rmtree(prof, ignore_errors=True)
    proc = subprocess.Popen(
        [
            str(EDGE),
            "--headless=new",
            "--disable-gpu",
            "--disable-sync",
            "--no-first-run",
            "--no-default-browser-check",
            f"--user-data-dir={prof}",
            "--remote-debugging-port=0",
            rt.token_url,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    cdp = None
    shots: dict[str, Image.Image] = {}
    try:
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
        cdp = CdpClient.from_debug_port(port, url_prefix="http://127.0.0.1:")
        cdp.call("Page.enable")
        cdp.call("Runtime.enable")
        cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False},
        )
        cdp.wait_for("document.getElementById('conn-badge')?.textContent.includes('已连接')", timeout=20)

        def clean_and_shot(name: str):
            # 把可见文本节点中的本机绝对根路径替换为干净演示路径，绝不泄露用户名
            cdp.eval(
                f"(() => {{ const prefix = {json_escape(str(shared / 'samples'))}; "
                "const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT); let n; "
                "while ((n = walker.nextNode())) { if (n.nodeValue && n.nodeValue.includes(prefix)) n.nodeValue = n.nodeValue.split(prefix).join('D:\\\\Screenshots'); } })()"
                if False
                else f"(() => {{ const prefix = {json_escape(str(shared / 'samples'))}; const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT); let n; while ((n = walker.nextNode())) {{ if (n.nodeValue && n.nodeValue.includes(prefix)) n.nodeValue = n.nodeValue.split(prefix).join('D:/Screenshots'); }} }})()"
            )
            cdp.eval("document.getElementById('toast-root').innerHTML = ''; true")
            time.sleep(0.35)
            raw = base64.b64decode(cdp.call("Page.captureScreenshot", {"format": "png"})["data"])
            im = Image.open(io.BytesIO(raw)).convert("RGB")
            im.save(ASSETS / f"{name}.png", "PNG", optimize=True)
            shots[name] = im

        import json as _j

        def json_escape(s: str) -> str:
            return _j.dumps(s, ensure_ascii=False)

        # 1) 游戏库首页（浅色，含封面与合成游戏名）
        cdp.eval(
            "fetch('/api/settings', {method:'PATCH', headers:{'Content-Type':'application/json'}, body: JSON.stringify({theme_choice:'light'})}).then(() => location.reload())"
        )
        cdp.wait_for("document.getElementById('conn-badge')?.textContent.includes('已连接')", timeout=15)
        cdp.eval("document.querySelector('[data-view=\"games\"]').click(); true")
        cdp.wait_for("document.querySelectorAll('.game-card').length >= 2", timeout=15)
        time.sleep(0.5)
        clean_and_shot("screenshot-games")

        # 2) Snipaste 时间线网格（浅色）
        cdp.eval("document.querySelector('.nav-list [data-view=\"timeline\"]').click(); true")
        cdp.wait_for("document.querySelectorAll('#gallery-body .photo-card').length >= 10", timeout=15)
        time.sleep(0.5)
        clean_and_shot("screenshot-timeline")

        # 3) 沉浸式查看器大图（纯享舞台 + 顶栏，不开信息栏避免路径文字）
        cdp.eval("document.querySelector('#gallery-body .photo-card').click(); true")
        cdp.wait_for(
            "(() => { const i=document.getElementById('viewer-main-img'); return i && i.complete && i.naturalWidth > 0; })()",
            timeout=15,
        )
        cdp.eval(
            "document.getElementById('viewer-stage').dispatchEvent(new PointerEvent('pointermove', {bubbles:true})); true"
        )
        time.sleep(0.3)
        clean_and_shot("screenshot-viewer")
        cdp.eval(
            "document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true})); true"
        )
        cdp.wait_for("!document.getElementById('viewer-root')", timeout=10)

        # 4) 重复与空间对比页（浅色，先检测重复渲染对比卡）
        cdp.eval("document.querySelector('.nav-list [data-view=\"maintenance\"]').click(); true")
        cdp.wait_for("!!document.getElementById('dup-start-btn')", timeout=15)
        cdp.eval("document.getElementById('dup-start-btn').click(); true")
        cdp.wait_for("document.querySelectorAll('#dup-groups-slot .dedup-group').length >= 1", timeout=30)
        time.sleep(0.5)
        cdp.eval("document.getElementById('view-root').scrollTop = 0; true")
        clean_and_shot("screenshot-dedup")
        cdp.close()

        # 5) PIL 制作 README 顶部 Banner（1280×400）：干净渐变 + 深字浅底胶囊 + 单张完整大图卡
        import os

        from PIL import ImageFilter, ImageFont

        W, H = 1280, 400
        base = Image.new("RGBA", (W, H))
        bp = base.load()
        c1, c2 = (13, 34, 72), (0, 104, 210)
        for y in range(H):
            for x in range(W):
                t = (x / W) * 0.7 + (y / H) * 0.3
                bp[x, y] = tuple(int(c1[i] * (1 - t) + c2[i] * t) for i in range(3)) + (255,)
        # 柔光叠层（在独立透明层绘制再 alpha_composite，不会覆盖底层 alpha）
        glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        gd = ImageDraw.Draw(glow)
        gd.ellipse((980, -220, 1500, 300), fill=(120, 190, 255, 26))
        gd.ellipse((520, 220, 860, 560), fill=(90, 170, 255, 20))
        glow = glow.filter(ImageFilter.GaussianBlur(18))
        base = Image.alpha_composite(base, glow)

        font_dir = Path(os.environ.get("WINDIR", r"C://Windows")) / "Fonts"

        def load_font(size: int, bold: bool = True):
            for fname in (("msyhbd.ttc" if bold else "msyh.ttc"), "msyh.ttc", "simhei.ttf"):
                fp = font_dir / fname
                if fp.is_file():
                    return ImageFont.truetype(str(fp), size)
            return ImageFont.load_default()

        d = ImageDraw.Draw(base)
        d.text((52, 44), "图迹 Tuji", font=load_font(62), fill=(255, 255, 255, 255))
        d.text(
            (55, 128),
            "Steam 与 Snipaste 截图，在一个干净的地方相聚",
            font=load_font(24, False),
            fill=(226, 240, 255, 255),
        )
        d.text(
            (55, 172),
            "Windows 桌面工具 · 无需 Python / Node · 解压即用",
            font=load_font(17, False),
            fill=(190, 220, 255, 255),
        )

        # 深字亮胶囊（独立 overlay alpha_composite）
        pills_overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        pd = ImageDraw.Draw(pills_overlay)
        px = 55
        f_pill = load_font(16, True)
        for ptxt in ["完全离线 · 零上传", "原图只读 · 安全回收站", "一键复制图片到微信"]:
            tw = int(pd.textlength(ptxt, font=f_pill))
            pw = tw + 32
            pd.rounded_rectangle((px, 238, px + pw, 282), radius=22, fill=(255, 255, 255, 238))
            pd.text((px + 16, 249), ptxt, font=f_pill, fill=(10, 62, 130, 255))
            px += pw + 14
        base = Image.alpha_composite(base, pills_overlay)
        d = ImageDraw.Draw(base)
        d.text(
            (55, 316),
            "支持 MIT 开源 · 完全重复对比与空间分析",
            font=load_font(14, False),
            fill=(175, 210, 250, 255),
        )

        # 右侧单张完整大图展示卡（时间线 1440x900 等比缩到 560×350），带柔和投影和白框
        card_w, card_h = 556, 348
        src_card = shots["screenshot-timeline"].resize((card_w, card_h), Image.LANCZOS).convert("RGBA")
        mask = Image.new("L", (card_w, card_h), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, card_w - 1, card_h - 1), radius=14, fill=255)
        card_rgba = Image.new("RGBA", (card_w, card_h), (0, 0, 0, 0))
        card_rgba.paste(src_card, (0, 0), mask)
        shadow_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        sd = ImageDraw.Draw(shadow_layer)
        cx, cy = 688, 26
        sd.rounded_rectangle(
            (cx + 6, cy + 10, cx + card_w + 6, cy + card_h + 10), radius=16, fill=(0, 0, 0, 95)
        )
        shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(10))
        base = Image.alpha_composite(base, shadow_layer)
        base.alpha_composite(card_rgba, (cx, cy))
        bd = ImageDraw.Draw(base)
        bd.rounded_rectangle(
            (cx - 1, cy - 1, cx + card_w, cy + card_h), radius=15, outline=(255, 255, 255, 235), width=3
        )
        base.convert("RGB").save(ASSETS / "banner.png", "PNG", optimize=True)
        print("Generated README assets in", ASSETS)
        return 0
    finally:
        if cdp:
            try:
                cdp.close()
            except Exception:
                pass
        rt.stop()
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()
        shutil.rmtree(prof, ignore_errors=True)
        shutil.rmtree(shot_data, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
