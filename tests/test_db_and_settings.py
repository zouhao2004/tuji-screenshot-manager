import sqlite3
from pathlib import Path

import pytest

from tuji.db import SCHEMA_VERSION, Database
from tuji.errors import StorageError, ValidationError
from tuji.settings import SettingsService


def test_empty_db_init_and_idempotent_reopen(tmp_path: Path) -> None:
    db_file = tmp_path / "nested" / "app.db"
    db = Database(db_file)
    db.initialize()
    db.initialize()  # 幂等
    with db.connect() as conn:
        ver = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert ver == SCHEMA_VERSION
    assert {"setting", "source", "game", "image", "file_location", "scan_task"} <= tables


def test_settings_persist_across_database_instances(tmp_path: Path) -> None:
    db_file = tmp_path / "app.db"
    db1 = Database(db_file)
    db1.initialize()
    s1 = SettingsService(db1)
    assert s1.get_all()["theme_choice"] == "light"

    updated = s1.update({"theme_choice": "dark", "view_mode": "compact", "reduce_motion": True})
    assert updated["theme_choice"] == "dark" and updated["reduce_motion"] is True

    # 模拟重启：全新实例重新读取同一 SQLite 文件
    db2 = Database(db_file)
    db2.initialize()
    s2 = SettingsService(db2)
    got = s2.get_all()
    assert got == {
        "theme_choice": "dark",
        "view_mode": "compact",
        "reduce_motion": True,
        "cache_limit_mb": 1024,
        "thumb_size_px": 220,
        "default_view": "games",
        "startup_sync_enabled": True,
        "viewer_autohide_sec": 3,
        "backup_dir": "",
        "backup_keep_count": 5,
    }

    reset = s2.reset()
    assert reset == {
        "theme_choice": "light",
        "view_mode": "immersive",
        "reduce_motion": False,
        "cache_limit_mb": 1024,
        "thumb_size_px": 220,
        "default_view": "games",
        "startup_sync_enabled": True,
        "viewer_autohide_sec": 3,
        "backup_dir": "",
        "backup_keep_count": 5,
    }


def test_settings_atomic_validation_rejects_partial_write(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    db.initialize()
    svc = SettingsService(db)
    with pytest.raises(ValidationError):
        svc.update({"theme_choice": "dark", "view_mode": "huge"})
    assert svc.get_all()["theme_choice"] == "light"  # 合法的前半部分也不能写入

    with pytest.raises(ValidationError):
        svc.update({"reduce_motion": 1})  # int 1 不能冒充布尔值
    with pytest.raises(ValidationError):
        svc.update({"unknown_key": "x"})
    with pytest.raises(ValidationError):
        svc.update({})


def test_future_db_version_rejected_without_modification(tmp_path: Path) -> None:
    db_file = tmp_path / "app.db"
    conn = sqlite3.connect(db_file)
    conn.execute("PRAGMA user_version = 999")
    conn.close()
    with pytest.raises(StorageError) as ei:
        Database(db_file).initialize()
    assert ei.value.code == "DB_VERSION_TOO_NEW"
    check = sqlite3.connect(db_file)
    try:
        assert check.execute("PRAGMA user_version").fetchone()[0] == 999
    finally:
        check.close()


def test_database_connect_concurrent_mixed_writes_no_storage_error(tmp_path: Path) -> None:
    """10 线程 × 40 次混合读写 db.connect() 事务（块内带微小延迟放大重叠窗口）零 StorageError。"""
    import threading
    import time as _time

    db = Database(tmp_path / "conc.db")
    db.initialize()
    errors: list[str] = []

    def worker(wid: int) -> None:
        for i in range(40):
            try:
                with db.connect() as conn:
                    conn.execute("SELECT COUNT(*) FROM setting").fetchone()
                    if i % 3 == 0:
                        _time.sleep(0.002)
                    conn.execute(
                        "INSERT INTO setting(key, value_json, updated_at) VALUES(?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                        (f"w_{wid % 4}_{i % 10}", '"ok"', i),
                    )
                svc = SettingsService(db)
                svc.get_all()
            except Exception as e:  # noqa: BLE001
                errors.append(f"{type(e).__name__}: {e}")

    threads = [threading.Thread(target=worker, args=(w,)) for w in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert SettingsService(db).get_all()["theme_choice"] in ("light", "dark", "system")
