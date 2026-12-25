import time
from pathlib import Path

from PIL import Image

from tuji.runtime import AppRuntime


def wait_until(cond, timeout: float = 8.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.15)
    return bool(cond())


def test_thumbnail_cache_hit_stamp_invalidation_and_budget(tmp_path: Path) -> None:
    from PIL import Image as PILImage

    rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False)
    rt.start()
    try:
        src = tmp_path / "src_thumbs"
        src.mkdir()
        # 透明 PNG
        alpha_p = src / "透明图标.png"
        im = PILImage.new("RGBA", (600, 400), (255, 100, 80, 0))
        im.putpixel((300, 200), (0, 120, 255, 255))
        im.save(alpha_p, "PNG")

        s = rt.sources.add_source("snipaste", str(src))
        rt.scanner.schedule(s["id"])
        assert rt.scanner.wait_idle(20)

        with rt.db.connect() as conn:
            loc = conn.execute(
                "SELECT id, abs_path, mtime_ns FROM file_location WHERE source_id=?", (s["id"],)
            ).fetchone()
        loc_id = int(loc["id"])
        mtime_ns = int(loc["mtime_ns"])

        p1 = rt.thumbs.get_or_create(str(loc["abs_path"]), mtime_ns, 256)
        assert p1.suffix == ".png" and p1.exists()  # 透明图保留 PNG
        hits_before = rt.thumbs.hits
        p2 = rt.thumbs.get_or_create(str(loc["abs_path"]), mtime_ns, 256)
        assert p2 == p1 and rt.thumbs.hits > hits_before  # 缓存命中

        p1024 = rt.thumbs.get_or_create(str(loc["abs_path"]), mtime_ns, 1024)
        assert p1024.exists() and p1024 != p1

        # 原图修改后 stamp 变化，旧变体清理
        im2 = PILImage.new("RGBA", (600, 400), (0, 200, 100, 255))
        im2.save(alpha_p, "PNG")
        new_mtime_ns = p2.stat().st_mtime_ns  # 触发强制不同 mtime_ns 参数测试
        time.sleep(0.02)
        real_st = alpha_p.stat().st_mtime_ns
        p3 = rt.thumbs.get_or_create(str(alpha_p), real_st, 256)
        assert real_st != mtime_ns and new_mtime_ns > 0
        assert p3.name != p1.name and p3.exists()
        assert not p1.exists()  # 旧 stamp 变体被清理

        # 清理缓存只删缩略图文件，不动原图
        freed = rt.thumbs.clear_cache()
        assert freed > 0 and alpha_p.exists()
        _ = loc_id
    finally:
        rt.stop()


def test_watcher_add_move_keep_favorite_and_delete(tmp_path: Path) -> None:
    rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=True)
    rt.start()
    try:
        src = tmp_path / "watch_src"
        src.mkdir()
        rt.sources.add_source("snipaste", str(src))
        rt.sync_watches()

        p1 = src / "监听新增 图1.png"
        data = Image.new("RGB", (900, 600), (30, 140, 90))
        p1.write_bytes(b"")
        from io import BytesIO

        buf = BytesIO()
        data.save(buf, "PNG")
        raw = buf.getvalue()
        p1.write_bytes(raw[:300])
        time.sleep(0.06)
        p1.write_bytes(raw)

        with rt.db.connect() as conn:
            q = "SELECT fl.abs_path, im.id, im.is_favorite FROM file_location fl JOIN image im ON im.id=fl.image_id WHERE fl.abs_path=? AND fl.online=1"

        assert wait_until(lambda: _exists_online(rt, p1), timeout=10), "实时新增未在 10 秒内入库"
        with rt.db.connect() as conn:
            row = conn.execute(q, (str(p1),)).fetchone()
        iid = int(row["id"])
        with rt.db.connect() as conn:
            conn.execute("UPDATE image SET is_favorite=1 WHERE id=?", (iid,))

        # 改名：应保留同一个 image_id 与收藏状态
        p2 = src / "监听改名后_新名字.png"
        p1.rename(p2)
        assert wait_until(lambda: _row_exists(rt, str(p2), iid) and not _exists_online(rt, p1), timeout=10), (
            "移动改名未正确更新位置"
        )

        with rt.db.connect() as conn:
            fav = conn.execute("SELECT is_favorite FROM image WHERE id=?", (iid,)).fetchone()[0]
        assert fav == 1

        # 外部删除：索引标离线但逻辑收藏保留
        p2.unlink()
        assert wait_until(lambda: not _exists_online(rt, p2), timeout=10), "删除事件未及时反映"
        with rt.db.connect() as conn:
            fav2 = conn.execute("SELECT is_favorite FROM image WHERE id=?", (iid,)).fetchone()[0]
        assert fav2 == 1

        # 半成品坏 PNG 不应作为有效图入库
        bad = src / "写了一半的坏图.png"
        bad.write_bytes(raw[:200])
        time.sleep(2.0)
        assert not _exists_online(rt, bad)
    finally:
        rt.stop()


def _exists_online(rt: AppRuntime, path: Path) -> bool:
    with rt.db.connect() as conn:
        row = conn.execute(
            "SELECT online FROM file_location WHERE abs_path=? AND online=1",
            (str(path),),
        ).fetchone()
    return row is not None


def _row_exists(rt: AppRuntime, new_path: str, expected_image_id: int) -> bool:
    with rt.db.connect() as conn:
        row = conn.execute(
            "SELECT image_id, online FROM file_location WHERE abs_path=?",
            (new_path,),
        ).fetchone()
    return row is not None and int(row["image_id"]) == expected_image_id and int(row["online"]) == 1
