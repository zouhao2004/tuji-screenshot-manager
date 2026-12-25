"""SQLite 数据访问基础与可回退版本迁移（PRAGMA user_version）。"""

import logging
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .errors import StorageError

SCHEMA_VERSION = 4

_MIGRATION_V2 = """
ALTER TABLE image ADD COLUMN format TEXT NOT NULL DEFAULT '';
ALTER TABLE image ADD COLUMN time_source TEXT NOT NULL DEFAULT 'mtime';
ALTER TABLE image ADD COLUMN ctime INTEGER;
ALTER TABLE image ADD COLUMN thumb_stamp INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS scan_issue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    source_id INTEGER,
    file_name TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    detail TEXT,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scan_issue_task ON scan_issue(task_id);
"""

_MIGRATION_V1 = """
CREATE TABLE IF NOT EXISTS setting (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS source (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    root_path TEXT NOT NULL UNIQUE COLLATE NOCASE,
    label TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    watch_enabled INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'ok',
    last_error TEXT,
    last_scan_at INTEGER,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS game (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    appid INTEGER NOT NULL UNIQUE,
    resolved_name TEXT,
    custom_alias TEXT,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS image (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    sort_time INTEGER NOT NULL,
    is_favorite INTEGER NOT NULL DEFAULT 0,
    game_id INTEGER REFERENCES game(id),
    status TEXT NOT NULL DEFAULT 'active',
    first_seen_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS file_location (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    image_id INTEGER NOT NULL REFERENCES image(id),
    source_id INTEGER NOT NULL REFERENCES source(id),
    abs_path TEXT NOT NULL UNIQUE COLLATE NOCASE,
    volume_serial INTEGER,
    file_index INTEGER,
    file_size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    online INTEGER NOT NULL DEFAULT 1,
    last_scan_gen INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_file_location_image ON file_location(image_id);
CREATE INDEX IF NOT EXISTS idx_file_location_source ON file_location(source_id);

CREATE TABLE IF NOT EXISTS scan_task (
    task_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    source_id INTEGER REFERENCES source(id),
    state TEXT NOT NULL,
    processed INTEGER NOT NULL DEFAULT 0,
    indexed INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0,
    total_hint INTEGER,
    error_summary TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
"""


def _migrate_v3(conn: sqlite3.Connection) -> None:
    """P06：source 绑定/布局列、file_location Steam 账号列；game.appid 改为可空以容纳纯备注名游戏。

    重建父表 game 时按 SQLite 官方流程临时关闭外键并显式包裹事务，完成后恢复并检查。
    """
    conn.commit()
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ALTER TABLE source ADD COLUMN steam_appid INTEGER")
        conn.execute("ALTER TABLE source ADD COLUMN custom_game_name TEXT")
        conn.execute("ALTER TABLE source ADD COLUMN detected_layout TEXT NOT NULL DEFAULT ''")
        conn.execute("ALTER TABLE file_location ADD COLUMN steam_account_id TEXT")
        conn.execute(
            "CREATE TABLE game_v3 ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "appid INTEGER UNIQUE, "
            "resolved_name TEXT, "
            "custom_alias TEXT, "
            "updated_at INTEGER NOT NULL)"
        )
        conn.execute(
            "INSERT INTO game_v3(id, appid, resolved_name, custom_alias, updated_at) "
            "SELECT id, appid, resolved_name, custom_alias, updated_at FROM game"
        )
        conn.execute("DROP TABLE game")
        conn.execute("ALTER TABLE game_v3 RENAME TO game")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_image_game ON image(game_id)")
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")
    violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        raise sqlite3.IntegrityError(f"v3 迁移后外键校验未通过: {len(violations)} 处")


_MIGRATION_V4 = """
CREATE TABLE IF NOT EXISTS location_hash (
    location_id INTEGER PRIMARY KEY REFERENCES file_location(id) ON DELETE CASCADE,
    sha256 TEXT NOT NULL,
    file_size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_location_hash_sha ON location_hash(sha256);
"""


_MIGRATIONS: dict[int, str | Callable[[sqlite3.Connection], None]] = {
    1: _MIGRATION_V1,
    2: _MIGRATION_V2,
    3: _migrate_v3,
    4: _MIGRATION_V4,
}


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._initialized = False
        # 进程内事务互斥锁：串行化 db.connect() 内的事务块，消除高负载下多个内部连接并发写入
        # 导致的 SQLite database is locked / 快照冲突型偶发 StorageError；RLock 允许同线程嵌套连接。
        self._tx_lock = threading.RLock()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with self._tx_lock:
            try:
                conn = sqlite3.connect(str(self.path), timeout=5.0)
            except sqlite3.Error as e:
                raise StorageError("无法打开本地数据库，请检查数据目录权限", code="DB_OPEN_FAILED") from e
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            try:
                yield conn
                conn.commit()
            except sqlite3.Error as e:
                conn.rollback()
                # 只记录 sqlite 错误类别与简短系统消息（不含 SQL 参数与路径值），便于定位锁/约束根因
                logging.getLogger("tuji.db").error(
                    "SQLite 操作失败 type=%s: %s", type(e).__name__, str(e)[:160], exc_info=True
                )
                raise StorageError() from e
            finally:
                conn.close()

    def initialize(self) -> None:
        """初始化空库或按版本迁移；迁移已有库前生成元数据库备份，失败保留原库。"""

        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            probe = sqlite3.connect(str(self.path), timeout=5.0)
            try:
                probe.execute("PRAGMA journal_mode=WAL")
                current = int(probe.execute("PRAGMA user_version").fetchone()[0])
            finally:
                probe.close()

            if current > SCHEMA_VERSION:
                raise StorageError(
                    f"数据库版本（{current}）高于当前程序支持的版本（{SCHEMA_VERSION}），请先升级程序",
                    code="DB_VERSION_TOO_NEW",
                )
            if current >= SCHEMA_VERSION:
                self._initialized = True
                return

            if current > 0:
                # 使用 SQLite backup API 确保包含 WAL 已提交内容的一致性备份
                backup_path = self.path.with_name(f"{self.path.name}.bak_v{current}")
                src_conn = sqlite3.connect(str(self.path), timeout=5.0)
                dst_conn = sqlite3.connect(str(backup_path), timeout=5.0)
                try:
                    src_conn.backup(dst_conn)
                finally:
                    dst_conn.close()
                    src_conn.close()

            conn = sqlite3.connect(str(self.path), timeout=5.0)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA foreign_keys=ON")
                ver = current
                for step in sorted(k for k in _MIGRATIONS if k > current):
                    mig = _MIGRATIONS[step]
                    if callable(mig):
                        mig(conn)
                    else:
                        for stmt in mig.split(";"):
                            if stmt.strip():
                                conn.execute(stmt)
                    ver = step
                    conn.execute(f"PRAGMA user_version = {ver}")
                    conn.commit()
            finally:
                conn.close()
            self._initialized = True
        except StorageError:
            raise
        except sqlite3.Error as e:
            raise StorageError(
                "本地数据库初始化或迁移失败，已停止以避免破坏数据", code="DB_MIGRATION_FAILED"
            ) from e

    def check_health(self) -> bool:
        with self.connect() as conn:
            row = conn.execute("SELECT 1 AS ok").fetchone()
            return bool(row is not None and row["ok"] == 1)
