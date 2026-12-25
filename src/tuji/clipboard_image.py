"""复制截图图像像素到 Windows 系统剪贴板（CF_DIB 位图，DEC-041）。

设计要点：
- 复制的是图像内容（位图），可直接在微信/QQ/办公软件的聊天输入框 Ctrl+V 粘贴为图片（不是复制路径文字）。
- 应用 EXIF 方向校正，使复制出的图像方向与图库查看器一致；RGBA/P 透明图白底合成，避免粘贴到聊天里变黑底。
- 全程只读原图（Pillow rb 解码），绝不修改/移动/删除磁盘文件；路径必须在授权来源根内（防任意路径读取）。
- 自动化测试通过注入 `setter` 或桩模块避免覆盖开发者当前真实剪贴板；默认写入器对剪贴板临时占用做短重试。
"""

import io
import struct
import time
from collections.abc import Callable
from typing import Any

from PIL import Image, ImageOps

from .db import Database
from .errors import AppError, NotFoundError
from .sources import is_within, real_path
from .trash_guard import get_location_context

MAX_COPY_BYTES_ON_DISK = 120 * 1024 * 1024  # 与 /full 原图流一致的单文件保护上限 120MB
MAX_COPY_PIXELS = 120_000_000  # 原始像素数上限（防超大图解码内存峰值过高）


def _image_to_dib_bytes(pil_img: Image.Image) -> tuple[bytes, int, int]:
    """把 PIL 图像转为可直接传给 SetClipboardData(CF_DIB, ...) 的字节（不含 14 字节 BITMAPFILEHEADER）。"""
    if "A" in pil_img.getbands() or (pil_img.mode == "P" and "transparency" in pil_img.info):
        rgba = pil_img.convert("RGBA")
        white_bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        rgb_img = Image.alpha_composite(white_bg, rgba).convert("RGB")
    else:
        rgb_img = pil_img.convert("RGB")

    buf = io.BytesIO()
    rgb_img.save(buf, format="BMP")
    bmp = buf.getvalue()
    if len(bmp) < 54 or bmp[:2] != b"BM":
        raise RuntimeError("BMP 编码输出异常")
    off_bits = struct.unpack_from("<I", bmp, 10)[0]
    hdr_size = struct.unpack_from("<I", bmp, 14)[0]
    # Pillow 24 位 RGB 无调色板位图标准头为 40 字节，像素紧跟其后
    if hdr_size != 40 or off_bits != 14 + hdr_size:
        raise RuntimeError("非预期的 BMP 头布局")
    dib = bmp[14:]
    return dib, int(rgb_img.width), int(rgb_img.height)


def _default_set_dib(dib_bytes: bytes) -> None:
    """用 pywin32 将 CF_DIB 位图写入系统剪贴板（带 OpenClipboard 占用短重试）。"""
    import win32clipboard

    opened = False
    last_err: Exception | None = None
    for _attempt in range(12):
        try:
            win32clipboard.OpenClipboard()
            opened = True
            break
        except Exception as e:  # win32clipboard.error / pywintypes.error
            last_err = e
            time.sleep(0.04)
    if not opened:
        raise AppError(
            "CLIPBOARD_BUSY",
            "系统剪贴板正被其它程序占用，暂时无法写入，请稍后重试（微信或输入法占用时可重试一次）",
            status=503,
            retryable=True,
        ) from last_err
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(win32clipboard.CF_DIB, dib_bytes)
    except Exception as e:
        raise AppError(
            "CLIPBOARD_WRITE_FAILED",
            f"写入系统剪贴板失败（{type(e).__name__}），磁盘原图未受任何影响",
            status=500,
            retryable=True,
        ) from e
    finally:
        if opened:
            try:
                win32clipboard.CloseClipboard()
            except Exception:
                pass


def copy_image_to_clipboard(
    db: Database,
    location_id: int,
    setter: Callable[[bytes], Any] | None = None,
) -> dict[str, Any]:
    row = get_location_context(db, int(location_id))
    if row is None or str(row["image_status"]) != "active":
        raise NotFoundError("该图片索引不存在或已移除")
    abs_path = str(row["abs_path"])
    root_real = real_path(str(row["root_path"]))
    if not is_within(abs_path, root_real):
        raise AppError("PATH_OUT_OF_SOURCE", "文件路径超出已授权来源目录范围，已拒绝复制", status=403)
    if abs_path.startswith("\\\\"):
        raise AppError(
            "COPY_PATH_UNSUPPORTED", "网络共享路径不支持应用内复制图片，请在资源管理器中操作", status=400
        )
    import os

    if not os.path.isfile(abs_path):
        raise AppError("FILE_MISSING", "磁盘原文件已被移动或删除，无法复制图片", status=410)
    try:
        st = os.stat(abs_path)
    except OSError as e:
        raise AppError("FILE_UNREADABLE", "无法读取原图文件属性，复制已取消", status=400) from e
    if st.st_size <= 0 or st.st_size > MAX_COPY_BYTES_ON_DISK:
        raise AppError("IMAGE_TOO_LARGE_FOR_COPY", "原图体积超过 120MB 复制保护上限，未执行复制", status=413)

    try:
        with Image.open(abs_path) as im:
            oriented = ImageOps.exif_transpose(im)
            w, h = int(oriented.width), int(oriented.height)
            if w <= 0 or h <= 0 or w * h > MAX_COPY_PIXELS:
                raise AppError("IMAGE_PIXELS_TOO_LARGE", "图像分辨率过大超出复制保护上限", status=413)
            oriented.load()
            dib, cw, ch = _image_to_dib_bytes(oriented)
    except AppError:
        raise
    except Exception as e:
        raise AppError(
            "IMAGE_COPY_DECODE_FAILED",
            f"原图解码失败，未能复制图片（{type(e).__name__}），原文件未做任何改动",
            status=422,
        ) from e

    (setter or _default_set_dib)(dib)
    return {
        "ok": True,
        "action": "copy-image",
        "location_id": int(location_id),
        "width": cw,
        "height": ch,
        "clipboard_format": "CF_DIB",
        "dib_bytes": len(dib),
        "message": f"已复制图片（{cw}×{ch}）到系统剪贴板，可直接粘贴到微信等聊天框",
    }
