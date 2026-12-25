"""图像完整性解码、尺寸与 EXIF/mtime 时间提取、多尺寸缩略图缓存管理（DEC-027）。"""

import datetime as dt
import hashlib
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from .config import AppPaths

Image.MAX_IMAGE_PIXELS = 80_000_000  # 约 8000 万像素上限，防畸形解压炸弹

MAX_FILE_BYTES = 64 * 1024 * 1024  # 单张截图超过 64 MB 隔离跳过
THUMB_SIZES = (256, 1024)
CACHE_FILE_RE = re.compile(r"^[0-9a-f]{16}_\d+_(256|1024)\.(jpg|png)$")


class ImageRejectError(Exception):
    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(detail)
        self.reason_code = reason_code
        self.detail = detail


@dataclass
class ImageMeta:
    width: int
    height: int
    fmt: str  # PNG | JPEG
    sort_time: int
    time_source: str  # exif | mtime
    ctime: int
    has_alpha: bool
    mtime_ns: int
    file_size: int


def _parse_exif_time(raw: str | None) -> int | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip().replace("-", ":")[:19]
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            d = dt.datetime.strptime(text[:19], fmt)
            if 1990 <= d.year <= 2100:
                return int(d.timestamp())
        except ValueError:
            continue
    return None


def _extract_exif_time(im: Image.Image) -> int | None:
    try:
        exif = im.getexif()
        if not exif:
            return None
        sub = exif.get_ifd(0x8769) if exif.get(0x8769) is not None else {}
        for cand in (sub.get(0x9003), sub.get(0x9004), exif.get(0x0132)):
            ts = _parse_exif_time(cand if isinstance(cand, str) else None)
            if ts is not None:
                return ts
    except Exception:
        return None
    return None


def inspect_image(abs_path: str) -> ImageMeta:
    """只读完整解码校验（不写原图）；区分损坏、0 字节、超限与过大文件原因码。"""
    try:
        st = os.stat(abs_path)
    except FileNotFoundError as e:
        raise ImageRejectError("FILE_MISSING", "文件在读取时已不存在") from e
    except OSError as e:
        raise ImageRejectError("READ_DENIED", f"文件读取失败（{type(e).__name__}）") from e

    if st.st_size == 0:
        raise ImageRejectError("EMPTY_FILE", "文件大小为 0 字节")
    if st.st_size > MAX_FILE_BYTES:
        raise ImageRejectError("FILE_TOO_LARGE", "文件超过 64 MB 上限，已隔离跳过")

    try:
        with open(abs_path, "rb") as f:
            im = Image.open(f)
            fmt = (im.format or "").upper()
            if fmt not in {"PNG", "JPEG"}:
                raise ImageRejectError("UNSUPPORTED_FORMAT", f"图片编码格式 {fmt} 不在 PNG/JPEG 范围内")
            im.load()  # 强制完整解码，写入中的半成品/截断文件在此被拦截
            w, h = im.size
            has_alpha = False
            if im.mode in ("RGBA", "LA"):
                extrema = im.getextrema()
                alpha_band = extrema[-1]
                alpha_min = alpha_band[0] if isinstance(alpha_band, tuple) else float(alpha_band)
                has_alpha = alpha_min < 255
            elif im.mode == "P" and "transparency" in im.info:
                has_alpha = True
            exif_ts = _extract_exif_time(im)
    except ImageRejectError:
        raise
    except Image.DecompressionBombError as e:
        raise ImageRejectError("DIMENSION_LIMIT", "图片像素尺寸超过安全上限") from e
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as e:
        raise ImageRejectError("DECODE_FAILED", f"图片损坏或写入未完成（{type(e).__name__}）") from e

    sort_time = exif_ts if exif_ts is not None else int(st.st_mtime)
    time_source = "exif" if exif_ts is not None else "mtime"
    return ImageMeta(
        width=w,
        height=h,
        fmt=fmt,
        sort_time=sort_time,
        time_source=time_source,
        ctime=int(st.st_ctime),
        has_alpha=has_alpha,
        mtime_ns=st.st_mtime_ns,
        file_size=st.st_size,
    )


class ThumbManager:
    def __init__(self, paths: AppPaths, limit_mb_getter: Callable[[], int]) -> None:
        self.thumbs_dir = paths.cache_dir / "thumbs"
        self.thumbs_dir.mkdir(parents=True, exist_ok=True)
        self._limit_mb_getter = limit_mb_getter
        self._gate = threading.Lock()
        self._inflight: dict[str, threading.Event] = {}
        self._sem = threading.Semaphore(3)  # 最多 3 个并发解码生成任务，防内存峰值
        self.hits = 0
        self.generated = 0

    @staticmethod
    def _key_and_stamp(abs_path: str, mtime_ns: int) -> tuple[str, int]:
        key = hashlib.sha1(os.path.normcase(abs_path).encode("utf-8")).hexdigest()[:16]
        stamp = max(1, int(mtime_ns // 1_000_000))
        return key, stamp

    def find_thumb(self, abs_path: str, mtime_ns: int, size: int) -> Path | None:
        key, stamp = self._key_and_stamp(abs_path, mtime_ns)
        base = self.thumbs_dir / f"{key}_{stamp}_{size}"
        for ext in (".jpg", ".png"):
            p = base.with_suffix(ext)
            if p.is_file():
                self.hits += 1
                try:
                    os.utime(p, None)
                except OSError:
                    pass
                return p
        return None

    def get_or_create(self, abs_path: str, mtime_ns: int, size: int) -> Path:
        if size not in THUMB_SIZES:
            size = 256
        cached = self.find_thumb(abs_path, mtime_ns, size)
        if cached is not None:
            return cached

        flight_key = f"{os.path.normcase(abs_path)}|{mtime_ns}|{size}"
        with self._gate:
            event = self._inflight.get(flight_key)
            owner = event is None
            if owner:
                event = threading.Event()
                self._inflight[flight_key] = event
        assert event is not None
        if not owner:
            event.wait(timeout=20)
            found = self.find_thumb(abs_path, mtime_ns, size)
            if found:
                return found
            # 等待超时或生成失败，由当前线程再尝试一次生成

        try:
            # 双重检查缓存（其他线程可能刚写完）
            found = self.find_thumb(abs_path, mtime_ns, size)
            if found:
                return found
            with self._sem:
                path = self._render_thumb(abs_path, mtime_ns, size)
            self.generated += 1
            return path
        finally:
            if owner:
                with self._gate:
                    ev = self._inflight.pop(flight_key, None)
                if ev:
                    ev.set()

    def _render_thumb(self, abs_path: str, mtime_ns: int, size: int) -> Path:
        key, stamp = self._key_and_stamp(abs_path, mtime_ns)
        # 先校验文件未变且可读
        meta = inspect_image(abs_path)
        fmt_ext = ".png" if meta.has_alpha else ".jpg"
        final_path = self.thumbs_dir / f"{key}_{stamp}_{size}{fmt_ext}"
        tmp_path = self.thumbs_dir / f".tmp_{key}_{stamp}_{size}_{threading.get_ident()}{fmt_ext}"

        with Image.open(abs_path) as im:
            oriented = ImageOps.exif_transpose(im)  # 按 EXIF 方向修正显示方向（返回新对象）
            if oriented.mode in ("RGBA", "LA"):
                rgba = oriented.convert("RGBA")
                out = rgba if meta.has_alpha else rgba.convert("RGB")
            elif oriented.mode == "P" and meta.has_alpha:
                out = oriented.convert("RGBA")
            else:
                out = oriented.convert("RGB")
            out.thumbnail((size, size))
            if final_path.suffix == ".png":
                out.save(tmp_path, format="PNG", compress_level=4)
            else:
                out.convert("RGB").save(tmp_path, format="JPEG", quality=85, optimize=False)

        os.replace(tmp_path, final_path)
        # 原图变化产生新 stamp 后清理同键同尺寸旧缩略图，避免占用膨胀
        self._cleanup_old_variants(key, size, keep=final_path.name)
        return final_path

    def _cleanup_old_variants(self, key: str, size: int, keep: str) -> None:
        prefix = f"{key}_"
        suffix = f"_{size}"
        for p in self.thumbs_dir.iterdir():
            if not p.is_file():
                continue
            stem, _ = os.path.splitext(p.name)
            if p.name != keep and p.name.startswith(prefix) and stem.endswith(suffix):
                try:
                    p.unlink()
                except OSError:
                    pass

    def for_location_path(self, abs_path: str, mtime_ns: int, size: int) -> tuple[Path, str]:
        """读取已有缩略图或在缓存未命中时同步生成；返回 (文件路径, 媒体 MIME 类型)。"""
        found = self.find_thumb(abs_path, mtime_ns, size)
        if found is None:
            found = self.get_or_create(abs_path, mtime_ns, size)
        mime = "image/png" if found.suffix.lower() == ".png" else "image/jpeg"
        return found, mime

    def touch_or_none(self, path: Path) -> None:
        try:
            os.utime(path, None)
        except OSError:
            pass

    def cache_bytes(self) -> int:
        total = 0
        for p in self.thumbs_dir.iterdir():
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
        return total

    def enforce_budget(self) -> int:
        """超出缓存预算（MB）时按最近访问 LRU 淘汰旧缓存（跳过近 15 秒生成项）。"""
        limit_bytes = int(self._limit_mb_getter()) * 1024 * 1024
        entries: list[tuple[float, int, Path]] = []
        total = 0
        for p in self.thumbs_dir.iterdir():
            if p.is_file() and CACHE_FILE_RE.match(p.name):
                try:
                    st = p.stat()
                    entries.append((st.st_mtime, st.st_size, p))
                    total += st.st_size
                except OSError:
                    continue
        if total <= limit_bytes:
            return 0
        entries.sort(key=lambda x: x[0])
        now = time.time()
        freed = 0
        target = int(limit_bytes * 0.9)
        for mtime, sz, p in entries:
            if total <= target:
                break
            if now - mtime < 15:
                continue  # 不淘汰刚生成、可能正在被浏览的文件
            try:
                p.unlink()
                total -= sz
                freed += sz
            except OSError:
                pass
        return freed

    def clear_cache(self) -> int:
        """只清理符合命名规则的缩略图文件，其他文件一律不碰；返回释放字节数。"""
        freed = 0
        for p in self.thumbs_dir.iterdir():
            if p.is_file() and CACHE_FILE_RE.match(p.name):
                try:
                    sz = p.stat().st_size
                    p.unlink()
                    freed += sz
                except OSError:
                    pass
        return freed
