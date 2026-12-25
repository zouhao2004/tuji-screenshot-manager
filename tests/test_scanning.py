import hashlib
import os
import sqlite3
from pathlib import Path

import pytest

from tuji.db import _MIGRATION_V1, SCHEMA_VERSION, Database
from tuji.errors import ValidationError
from tuji.runtime import AppRuntime
from tuji.settings import SettingsService


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def build_sample_tree(base: Path) -> tuple[Path, dict[str, Path]]:
    from PIL import Image

    root = base / "Snipaste 合成根目录"
    (root / "子 目录 A").mkdir(parents=True)
    (root / "thumbnails").mkdir(parents=True)
    (root / ".hidden_folder").mkdir(parents=True)
    mapping: dict[str, Path] = {}

    for i in range(12):
        sub = root / "子 目录 A" if i % 3 == 0 else root
        p = sub / f"截图 样本 ({i:02d}).jpg"
        Image.new("RGB", (800, 500), (30 * (i % 8) + 20, 120, 200)).save(p, "JPEG", quality=85)
        mapping[f"normal_{i}"] = p

    # EXIF 时间优先测试图（IFD0 DateTime 标签 306）
    ex_p = root / "带EXIF拍摄时间.jpg"
    im = Image.new("RGB", (640, 480), (200, 80, 50))
    exif = Image.Exif()
    exif[306] = "2025:06:15 10:20:30"
    im.save(ex_p, "JPEG", exif=exif)
    mapping["exif"] = ex_p

    # 坏 EXIF 回退 mtime
    bad_ex_p = root / "坏EXIF回退.jpg"
    im2 = Image.new("RGB", (640, 480), (50, 180, 90))
    ex2 = Image.Exif()
    ex2[306] = "not-a-valid-date"
    im2.save(bad_ex_p, "JPEG", exif=ex2)
    mapping["bad_exif"] = bad_ex_p

    # 同内容不同路径
    dup_p = root / "子 目录 A" / "复制副本_另一路径.jpg"
    dup_p.write_bytes(mapping["normal_0"].read_bytes())
    mapping["dup"] = dup_p

    # 损坏、0 字节、非白名单扩展名
    (root / "损坏图.png").write_bytes(b"\x89PNG\r\n\x1a\nBROKEN!")
    (root / "空文件.jpg").write_bytes(b"")
    Image.new("RGB", (50, 50)).save(root / "不支持的WebP.webp", "WEBP")

    # 排除目录内的图片
    Image.new("RGB", (200, 100)).save(root / "thumbnails" / "官方缩略图_不应入库.jpg")
    Image.new("RGB", (200, 100)).save(root / ".hidden_folder" / "隐藏目录图_不应入库.jpg")
    return root, mapping


def snapshot_hashes(root: Path) -> dict[str, str]:
    out = {}
    for p in root.rglob("*"):
        if p.is_file():
            out[str(p)] = sha256(p)
    return out


def make_rt(tmp_path: Path) -> AppRuntime:
    rt = AppRuntime(data_dir=tmp_path / "app_data", auto_scan=False, enable_watcher=False)
    rt.scanner.batch_size = 10
    rt.start()
    return rt


def test_full_incremental_isolation_exif_and_source_protection(tmp_path: Path) -> None:
    rt = make_rt(tmp_path)
    try:
        src_root, files = build_sample_tree(tmp_path)
        before = snapshot_hashes(src_root)

        s = rt.sources.add_source("snipaste", str(src_root), "测试 Snipaste")
        # 重复与父子重叠拒绝
        with pytest.raises(ValidationError):
            rt.sources.add_source("snipaste", str(src_root))
        with pytest.raises(ValidationError):
            rt.sources.add_source("snipaste", str(src_root.parent))
        with pytest.raises(ValidationError):
            rt.sources.add_source("snipaste", str(src_root / "子 目录 A"))

        tid1 = rt.scanner.schedule(s["id"])
        assert rt.scanner.wait_idle(30)
        t1 = rt.tasks.get(tid1)
        # 有效图：12 普通 + 1 EXIF + 1 坏EXIF + 1 同内容副本 = 15 张；thumbnails/隐藏/WebP 不入库；2 损坏隔离
        assert t1["state"] == "done", t1
        assert t1["counters"]["indexed"] == 15
        assert t1["counters"]["failed"] == 2

        with rt.db.connect() as conn:
            online_n = conn.execute(
                "SELECT COUNT(*) FROM file_location fl JOIN image im ON im.id=fl.image_id WHERE fl.source_id=? AND fl.online=1",
                (s["id"],),
            ).fetchone()[0]
            ex_row = conn.execute(
                "SELECT im.sort_time, im.time_source FROM image im JOIN file_location fl ON fl.image_id=im.id "
                "WHERE fl.abs_path=?",
                (str(files["exif"]),),
            ).fetchone()
            bad_ex_row = conn.execute(
                "SELECT im.sort_time, im.time_source FROM image im JOIN file_location fl ON fl.image_id=im.id "
                "WHERE fl.abs_path=?",
                (str(files["bad_exif"]),),
            ).fetchone()
            reasons = {
                r["reason_code"]
                for r in conn.execute(
                    "SELECT reason_code FROM scan_issue WHERE task_id=?", (tid1,)
                ).fetchall()
            }

        assert int(online_n) == 15
        assert ex_row["time_source"] == "exif" and int(ex_row["sort_time"]) > 1700000000
        assert bad_ex_row["time_source"] == "mtime"
        assert {"DECODE_FAILED", "EMPTY_FILE"} <= reasons
        assert snapshot_hashes(src_root) == before  # 原图字节完全未变

        # 重复扫描：0 新增、15 跳过、不重复记录
        tid2 = rt.scanner.schedule(s["id"])
        rt.scanner.wait_idle(20)
        t2 = rt.tasks.get(tid2)
        assert t2["counters"]["indexed"] == 0 and t2["counters"]["skipped"] == 15

        # 外部删除 1 张 -> 扫描标记 online=0 但 DB 元数据与收藏保留 -> 放回后恢复
        # 先给 normal_0 设收藏
        with rt.db.connect() as conn:
            conn.execute(
                "UPDATE image SET is_favorite=1 WHERE id IN (SELECT image_id FROM file_location WHERE abs_path=?)",
                (str(files["normal_0"]),),
            )
        moved_away = src_root.parent / (files["normal_0"].name + ".park")
        os.replace(files["normal_0"], moved_away)
        rt.scanner.wait_idle(1)
        rt.scanner.schedule(s["id"])
        rt.scanner.wait_idle(20)
        with rt.db.connect() as conn:
            online0 = conn.execute(
                "SELECT online FROM file_location WHERE abs_path=?", (str(files["normal_0"]),)
            ).fetchone()[0]
        assert online0 == 0
        os.replace(moved_away, files["normal_0"])
        rt.scanner.schedule(s["id"])
        rt.scanner.wait_idle(20)
        with rt.db.connect() as conn:
            row = conn.execute(
                "SELECT fl.online, im.is_favorite FROM file_location fl JOIN image im ON im.id=fl.image_id WHERE fl.abs_path=?",
                (str(files["normal_0"]),),
            ).fetchone()
        assert row["online"] == 1 and row["is_favorite"] == 1

        # 移除来源：原图文件一个不少
        rt.sources.remove_source(s["id"])
        assert snapshot_hashes(src_root) == before
    finally:
        rt.stop()


def test_offline_source_preserves_index_and_cancel_keeps_batches(tmp_path: Path) -> None:
    rt = make_rt(tmp_path)
    try:
        src_root, _ = build_sample_tree(tmp_path)
        s = rt.sources.add_source("snipaste", str(src_root))
        rt.scanner.schedule(s["id"])
        assert rt.scanner.wait_idle(30)

        # 模拟移动硬盘离线（重命名目录根）
        parked = tmp_path / "离线拔走的目录"
        os.rename(src_root, parked)
        tid_off = rt.scanner.schedule(s["id"])
        assert rt.scanner.wait_idle(20)
        assert rt.tasks.get(tid_off)["state"] == "done"  # 不崩，只跳过并说明
        assert rt.sources.get(s["id"])["status"] == "offline"
        with rt.db.connect() as conn:
            online_n = conn.execute(
                "SELECT COUNT(*) FROM file_location WHERE source_id=? AND online=1", (s["id"],)
            ).fetchone()[0]
        assert online_n == 15  # 离线索引未被清空或误标缺失

        # 插回恢复
        os.rename(parked, src_root)
        rt.scanner.schedule(s["id"])
        assert rt.scanner.wait_idle(20)
        assert rt.sources.get(s["id"])["status"] == "ok"

        # 取消测试：先生成大量新图（单独来源目录）
        big_root = tmp_path / "大量样本目录"
        big_root.mkdir()
        from PIL import Image

        for i in range(160):
            Image.new("RGB", (1920, 1080), (i % 255, 80, 150)).save(
                big_root / f"batch_{i:03d}.jpg", quality=92
            )
        sb = rt.sources.add_source("snipaste", str(big_root), "大批量")
        tid_c = rt.scanner.schedule(sb["id"])
        rt.scanner.cancel(tid_c)
        deadline = __import__("time").time() + 20
        while __import__("time").time() < deadline:
            if rt.tasks.get(tid_c)["state"] in {"done", "cancelled", "failed"}:
                break
            __import__("time").sleep(0.1)
        assert rt.tasks.get(tid_c)["state"] in {"cancelled", "done"}

        # 取消/重启语义验证：重启扫描服务后未扫文件不会被误标 missing，再补扫完整恢复
        rt.scanner.schedule(sb["id"])
        assert rt.scanner.wait_idle(40)
        with rt.db.connect() as conn:
            cnt_b = conn.execute(
                "SELECT COUNT(*) FROM file_location fl JOIN image im ON im.id=fl.image_id WHERE fl.source_id=? AND fl.online=1 AND im.status='active'",
                (sb["id"],),
            ).fetchone()[0]
        assert cnt_b == 160
    finally:
        rt.stop()


def test_v1_to_v2_migration_creates_backup(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy_v1.db"
    conn = sqlite3.connect(db_file)
    conn.executescript(_MIGRATION_V1)
    conn.execute("PRAGMA user_version = 1")
    conn.execute("INSERT INTO setting(key, value_json, updated_at) VALUES('theme_choice', '\"dark\"', 1)")
    conn.commit()
    conn.close()

    db = Database(db_file)
    db.initialize()
    assert db_file.with_name("legacy_v1.db.bak_v1").is_file()
    assert SettingsService(db).get_all()["theme_choice"] == "dark"
    assert SettingsService(db).get_all()["cache_limit_mb"] == 1024
    assert SCHEMA_VERSION == 4
