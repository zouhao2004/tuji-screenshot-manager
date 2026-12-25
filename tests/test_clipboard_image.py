"""复制图片像素到系统剪贴板测试（使用 spy/桩模块，绝不触碰开发者真实剪贴板）。"""

import http.cookiejar
import json
import struct
import sys
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from PIL import Image

import tuji.clipboard_image as cb_mod
from tuji.clipboard_image import _default_set_dib, _image_to_dib_bytes, copy_image_to_clipboard
from tuji.errors import AppError
from tuji.runtime import AppRuntime


def test_dib_encoding_header_stride_and_exif_rgba(tmp_path: Path) -> None:
    # 普通 RGB 图：BITMAPINFOHEADER=40、24bpp、行 4 字节对齐、总长度精确
    img = Image.new("RGB", (101, 37), (200, 50, 20))
    dib, w, h = _image_to_dib_bytes(img)
    assert (w, h) == (101, 37)
    hdr_size = struct.unpack_from("<I", dib, 0)[0]
    bi_w, bi_h = struct.unpack_from("<ii", dib, 4)
    planes, bpp = struct.unpack_from("<HH", dib, 12)
    stride = ((101 * 3 + 3) // 4) * 4
    assert hdr_size == 40 and (bi_w, bi_h) == (101, 37) and planes == 1 and bpp == 24
    assert len(dib) == 40 + stride * 37

    # RGBA 半透明红合成到白底：合成后 B/G 通道明显高于纯红背景（透明不会变黑）
    rgba = Image.new("RGBA", (4, 4), (255, 0, 0, 0))  # 全透明像素
    dib2, _, _ = _image_to_dib_bytes(rgba)
    first_b, first_g, first_r = dib2[40], dib2[41], dib2[42]
    assert first_r == 255 and first_g == 255 and first_b == 255  # 全透明白底合成后是白色 (255,255,255)


def test_service_exif_orientation_path_guard_and_original_untouched(tmp_path: Path) -> None:
    rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False).start()
    try:
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        # EXIF Orientation=6 物理 80x120 -> 逻辑旋转后 120x80
        p = src_dir / "旋转截图.jpg"
        im = Image.new("RGB", (80, 120), (30, 160, 90))
        ex = Image.Exif()
        ex[274] = 6
        im.save(p, "JPEG", exif=ex)
        import hashlib

        sha_before = hashlib.sha256(p.read_bytes()).hexdigest()
        s = rt.sources.add_source("snipaste", str(src_dir))
        rt.scanner.schedule(source_id=s["id"], kind="manual")
        assert rt.scanner.wait_idle(20)
        with rt.db.connect() as conn:
            lid = int(conn.execute("SELECT id FROM file_location").fetchone()[0])

        captured: list[bytes] = []
        res = copy_image_to_clipboard(rt.db, lid, setter=lambda b: captured.append(b))
        assert (
            res["ok"] and (res["width"], res["height"]) == (120, 80) and res["clipboard_format"] == "CF_DIB"
        )
        assert len(captured) == 1 and len(captured[0]) >= 40
        assert hashlib.sha256(p.read_bytes()).hexdigest() == sha_before  # 原图哈希未变

        # 越界路径伪造 file_location 拒绝且 setter 0 调用
        outside = tmp_path / "outside.png"
        Image.new("RGB", (10, 10), (1, 2, 3)).save(outside)
        with rt.db.connect() as conn:
            cur = conn.execute(
                "INSERT INTO file_location(image_id, source_id, abs_path, file_size, mtime_ns, online) VALUES(?,?,?,?,?,1)",
                (1, s["id"], str(outside), outside.stat().st_size, 1),
            )
            bad_lid = int(cur.lastrowid)
        before_len = len(captured)
        with pytest.raises(AppError) as ei:
            copy_image_to_clipboard(rt.db, bad_lid, setter=lambda b: captured.append(b))
        assert ei.value.code == "PATH_OUT_OF_SOURCE" and len(captured) == before_len

        # HTTP 路由实测（注入默认 setter spy，不写真实剪贴板）
        monkeypatch_setter = cb_mod._default_set_dib
        cb_mod._default_set_dib = lambda b: captured.append(b)
        try:
            jar = http.cookiejar.CookieJar()
            op = urllib.request.build_opener(
                urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar)
            )
            op.open(rt.token_url, timeout=5).read()

            def post(path: str, body: dict):
                req = urllib.request.Request(
                    rt.url.rstrip("/") + path,
                    data=json.dumps(body).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with op.open(req, timeout=15) as r:
                        return r.status, json.loads(r.read().decode())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode())

            n_before = len(captured)
            st_ok, ok_res = post("/api/actions/copy-image", {"location_id": lid})
            assert st_ok == 200 and ok_res["data"]["action"] == "copy-image" and len(captured) == n_before + 1
            assert (
                struct.unpack_from("<I", captured[-1], 4)[0] == 120
                and struct.unpack_from("<I", captured[-1], 8)[0] == 80
            )
            assert post("/api/actions/copy-image", {"location_id": "1"})[0] == 400
            assert post("/api/actions/copy-image", {"location_id": 999999})[0] == 404
            assert len(captured) == n_before + 1  # 失败请求绝不调用 setter
        finally:
            cb_mod._default_set_dib = monkeypatch_setter
    finally:
        rt.stop()


def test_default_set_dib_retry_and_error_cleanup_with_stub_module(monkeypatch) -> None:
    calls = {"open": 0, "empty": 0, "set": [], "close": 0}

    fake = types.ModuleType("win32clipboard")
    fake.CF_DIB = 8

    def fake_open():
        calls["open"] += 1
        if calls["open"] < 3:
            raise OSError("clipboard locked")

    fake.OpenClipboard = fake_open
    fake.EmptyClipboard = lambda: calls.__setitem__("empty", calls["empty"] + 1)
    fake.SetClipboardData = lambda fmt, data: calls["set"].append((fmt, len(data)))
    fake.CloseClipboard = lambda: calls.__setitem__("close", calls["close"] + 1)
    monkeypatch.setitem(sys.modules, "win32clipboard", fake)

    _default_set_dib(b"x" * 128)
    assert calls["open"] == 3 and calls["empty"] == 1 and calls["set"] == [(8, 128)] and calls["close"] == 1

    # OpenClipboard 一直失败 → CLIPBOARD_BUSY，绝不调用 SetClipboardData 或误关未打开的剪贴板
    calls2 = {"open": 0, "close": 0, "set": 0}

    def always_fail():
        calls2["open"] += 1
        raise OSError("locked forever")

    fake.OpenClipboard = always_fail
    fake.CloseClipboard = lambda: calls2.__setitem__("close", calls2["close"] + 1)
    fake.SetClipboardData = lambda fmt, data: calls2.__setitem__("set", calls2["set"] + 1)
    with pytest.raises(AppError) as ei:
        _default_set_dib(b"abc")
    assert ei.value.code == "CLIPBOARD_BUSY" and ei.value.retryable is True
    assert calls2["open"] == 12 and calls2["set"] == 0 and calls2["close"] == 0
