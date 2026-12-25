"""Steam 游戏条目、名称优先级、截图归属计算/重算、手动别名与本地封面只读查找。"""

import json
import os
import time
from pathlib import Path
from typing import Any

from .db import Database
from .errors import NotFoundError, ValidationError
from .sources import is_within, real_path
from .steam import extract_appid_account, read_appmanifest

_MANIFEST_DIRS_KEY = "p06_manifest_dirs"
_MAX_COVER_BYTES = 20 * 1024 * 1024


class GameService:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._gid_by_appid: dict[int, int] = {}
        self._custom_gid_by_name: dict[str, int] = {}
        self._manifest_name_cache: dict[int, str | None] = {}

    # ---------- manifest 搜索目录管理（仅保存 steamapps 目录路径，不扫描其内容） ----------
    def _stored_manifest_dirs(self) -> list[str]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT value_json FROM setting WHERE key=?", (_MANIFEST_DIRS_KEY,)).fetchone()
        if row is None:
            return []
        try:
            arr = json.loads(str(row["value_json"]))
            return [str(x) for x in arr if isinstance(x, str)] if isinstance(arr, list) else []
        except (ValueError, TypeError):
            return []

    def add_manifest_dirs(self, dirs: list[str]) -> None:
        if not isinstance(dirs, list):
            raise ValidationError("manifest_dirs 必须是目录路径数组")
        clean: list[str] = []
        for d in dirs[:80]:
            if isinstance(d, str) and d.strip() and Path(d.strip()).is_absolute():
                clean.append(os.path.normpath(d.strip()))
        merged = list(dict.fromkeys([*self._stored_manifest_dirs(), *clean]))[:200]
        now = int(time.time())
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO setting(key, value_json, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                (_MANIFEST_DIRS_KEY, json.dumps(merged, ensure_ascii=False), now),
            )
        self._manifest_name_cache.clear()

    def known_manifest_dirs(self) -> list[str]:
        dirs: list[str] = [os.path.normpath(d) for d in self._stored_manifest_dirs()]
        with self.db.connect() as conn:
            rows = conn.execute("SELECT root_path FROM source WHERE kind='steam'").fetchall()
        for r in rows:
            p = Path(str(r["root_path"]))
            # 精确拼父链 steamapps 目录存在性（不遍历目录），向上最多 4 级
            cur = p
            for _ in range(5):
                cand = cur / "steamapps"
                if cand.is_dir():
                    dirs.append(os.path.normpath(str(cand)))
                if cur.parent == cur:
                    break
                cur = cur.parent
        return list(dict.fromkeys(d for d in dirs if Path(d).is_dir()))

    def resolve_manifest_name(self, appid: int) -> str | None:
        if appid in self._manifest_name_cache:
            return self._manifest_name_cache[appid]
        name: str | None = None
        fname = f"appmanifest_{appid}.acf"
        for mdir in self.known_manifest_dirs():
            fp = os.path.join(mdir, fname)
            if os.path.isfile(fp):
                _aid, found = read_appmanifest(fp)
                if found:
                    name = found
                    break
        self._manifest_name_cache[appid] = name
        return name

    # ---------- game 行确保与归属计算 ----------
    def _ensure_appid_game(self, conn: Any, appid: int) -> int:
        cached = self._gid_by_appid.get(appid)
        if cached is not None:
            return cached
        row = conn.execute("SELECT id, resolved_name FROM game WHERE appid=?", (appid,)).fetchone()
        if row is None:
            name = self.resolve_manifest_name(appid)
            now = int(time.time())
            cur = conn.execute(
                "INSERT INTO game(appid, resolved_name, custom_alias, updated_at) VALUES(?,?,NULL,?)",
                (appid, name, now),
            )
            gid = int(cur.lastrowid or 0)
        else:
            gid = int(row["id"])
            if not row["resolved_name"]:
                name = self.resolve_manifest_name(appid)
                if name:
                    conn.execute(
                        "UPDATE game SET resolved_name=?, updated_at=? WHERE id=?",
                        (name, int(time.time()), gid),
                    )
        self._gid_by_appid[appid] = gid
        return gid

    def _ensure_custom_game(self, conn: Any, custom_name: str) -> int:
        cached = self._custom_gid_by_name.get(custom_name)
        if cached is not None:
            return cached
        row = conn.execute(
            "SELECT id FROM game WHERE appid IS NULL AND custom_alias=?", (custom_name,)
        ).fetchone()
        if row is None:
            now = int(time.time())
            cur = conn.execute(
                "INSERT INTO game(appid, resolved_name, custom_alias, updated_at) VALUES(NULL,NULL,?,?)",
                (custom_name, now),
            )
            gid = int(cur.lastrowid or 0)
        else:
            gid = int(row["id"])
        self._custom_gid_by_name[custom_name] = gid
        return gid

    def _resolve_with_src_row(
        self, conn: Any, src: dict[str, Any], abs_path: str
    ) -> tuple[int | None, str | None]:
        if str(src["kind"]) != "steam":
            return None, None
        path_appid, account = extract_appid_account(abs_path)
        if path_appid is not None:
            return self._ensure_appid_game(conn, path_appid), account
        bound_appid = src.get("steam_appid")
        if bound_appid is not None:
            return self._ensure_appid_game(conn, int(bound_appid)), account
        custom_name = src.get("custom_game_name")
        if isinstance(custom_name, str) and custom_name.strip():
            return self._ensure_custom_game(conn, custom_name.strip()), account
        return None, account

    def resolve_for_conn(self, conn: Any, source_id: int, abs_path: str) -> tuple[int | None, str | None]:
        """注入给 ScanService 的回调：在写库事务内解析单张截图的 (game_id, steam_account_id)。"""
        row = conn.execute(
            "SELECT kind, steam_appid, custom_game_name FROM source WHERE id=?", (source_id,)
        ).fetchone()
        if row is None:
            return None, None
        return self._resolve_with_src_row(conn, dict(row), abs_path)

    def set_source_binding(self, source_id: int, steam_appid: Any, custom_game_name: Any) -> dict[str, Any]:
        src_row = self._fetch_source_row(source_id)
        appid_val: int | None = None
        if steam_appid is not None and steam_appid != "":
            if type(steam_appid) is not int or not (0 < steam_appid < 10_000_000_000):
                raise ValidationError("AppID 必须是正整数（例如 12345）", code="INVALID_GAME_APPID")
            appid_val = steam_appid
        custom_val: str | None = None
        if custom_game_name is not None and str(custom_game_name).strip() != "":
            if not isinstance(custom_game_name, str) or len(custom_game_name.strip()) > 80:
                raise ValidationError("自定义游戏备注名须为 1 到 80 个字符", code="INVALID_CUSTOM_GAME_NAME")
            custom_val = custom_game_name.strip()
        if appid_val is not None and custom_val is not None:
            raise ValidationError(
                "绑定 AppID 与自定义备注名二选一填写，请只保留一项", code="BINDING_CONFLICT"
            )

        now = int(time.time())
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE source SET steam_appid=?, custom_game_name=? WHERE id=?",
                (appid_val, custom_val, source_id),
            )
            rows = conn.execute(
                "SELECT id, image_id, abs_path FROM file_location WHERE source_id=?", (source_id,)
            ).fetchall()
            updates: dict[int, int | None] = {}
            for r in rows:
                gid, acct = self._resolve_with_src_row(
                    conn,
                    {
                        "kind": src_row["kind"],
                        "steam_appid": appid_val,
                        "custom_game_name": custom_val,
                    },
                    str(r["abs_path"]),
                )
                conn.execute("UPDATE file_location SET steam_account_id=? WHERE id=?", (acct, int(r["id"])))
                iid = int(r["image_id"])
                if iid not in updates or (updates[iid] is None and gid is not None):
                    updates[iid] = gid
            for iid, gid in updates.items():
                conn.execute("UPDATE image SET game_id=?, updated_at=? WHERE id=?", (gid, now, iid))
        self._gid_by_appid.clear()
        self._custom_gid_by_name.clear()
        return self._fetch_source_row(source_id)

    def _fetch_source_row(self, source_id: int) -> dict[str, Any]:
        with self.db.connect() as conn:
            r = conn.execute("SELECT * FROM source WHERE id=?", (source_id,)).fetchone()
        if r is None:
            raise NotFoundError("来源目录不存在")
        return dict(r)

    # ---------- 游戏查询与别名 ----------
    def _display_name(self, row: dict[str, Any]) -> str:
        alias = row.get("custom_alias")
        if isinstance(alias, str) and alias.strip():
            return alias.strip()
        rname = row.get("resolved_name")
        if isinstance(rname, str) and rname.strip():
            return rname.strip()
        if row.get("appid") is not None:
            return f"未知游戏 ({row['appid']})"
        return "自定义分组"

    def list_games(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT g.id, g.appid, g.resolved_name, g.custom_alias, "
                "COUNT(DISTINCT im.id) AS cnt, COUNT(DISTINCT fl.steam_account_id) AS accts "
                "FROM game g "
                "JOIN image im ON im.game_id=g.id AND im.status='active' "
                "JOIN file_location fl ON fl.image_id=im.id AND fl.online=1 "
                "JOIN source s ON s.id=fl.source_id AND s.enabled=1 "
                "GROUP BY g.id HAVING COUNT(DISTINCT im.id) > 0 "
                "ORDER BY cnt DESC, COALESCE(g.custom_alias, g.resolved_name, '') COLLATE NOCASE ASC"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            gid = int(d["id"])
            appid = int(d["appid"]) if d["appid"] is not None else None
            has_cover = appid is not None and self.cover_path_for_game(gid, appid=appid) is not None
            out.append(
                {
                    "id": gid,
                    "appid": appid,
                    "name": self._display_name(d),
                    "resolved_name": d["resolved_name"],
                    "custom_alias": d["custom_alias"],
                    "screenshot_count": int(d["cnt"]),
                    "account_count": int(d["accts"]),
                    "has_cover": has_cover,
                    "cover_url": f"/img/game/{gid}/cover",
                }
            )
        return out

    def get_game(self, game_id: int) -> dict[str, Any]:
        for g in self.list_games():
            if g["id"] == game_id:
                return g
        raise NotFoundError("游戏条目不存在")

    def set_alias(self, game_id: int, custom_alias: Any) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT id FROM game WHERE id=?", (game_id,)).fetchone()
            if row is None:
                raise NotFoundError("游戏条目不存在")
            val: str | None = None
            if custom_alias is not None and str(custom_alias).strip() != "":
                if not isinstance(custom_alias, str) or len(custom_alias.strip()) > 80:
                    raise ValidationError("游戏别名须为 1 到 80 个字符", code="INVALID_GAME_ALIAS")
                val = custom_alias.strip()
            conn.execute(
                "UPDATE game SET custom_alias=?, updated_at=? WHERE id=?",
                (val, int(time.time()), game_id),
            )
        self._gid_by_appid.clear()
        self._custom_gid_by_name.clear()
        return self.get_game(game_id)

    def clear_custom_game_alias_or_none(self, game_id: int) -> None:
        self.set_alias(game_id, None)

    # ---------- 本地封面只读查找（绝不联网） ----------
    def cover_path_for_game(self, game_id: int, appid: int | None = None) -> Path | None:
        if appid is None:
            with self.db.connect() as conn:
                r = conn.execute("SELECT appid FROM game WHERE id=?", (game_id,)).fetchone()
            if r is None or r["appid"] is None:
                return None
            appid = int(r["appid"])

        seen_roots: set[str] = set()
        for mdir in self.known_manifest_dirs():
            # mdir 形如 <SteamRoot>/steamapps（或库 steamapps）
            steam_root = str(Path(mdir).parent)
            for cand_root in (
                os.path.join(steam_root, "appcache", "librarycache"),
                os.path.join(steam_root, "steamapps", "librarycache"),
            ):
                if cand_root in seen_roots:
                    continue
                seen_roots.add(cand_root)
                root_real = real_path(cand_root)
                for fn in (f"{appid}/library_600x900.jpg", f"{appid}/header.jpg"):
                    full = os.path.normpath(os.path.join(cand_root, fn))
                    if not is_within(full, root_real):
                        continue
                    try:
                        p = Path(full)
                        if p.is_file():
                            sz = p.stat().st_size
                            if 0 < sz <= _MAX_COVER_BYTES:
                                return p
                    except OSError:
                        continue
        return None
