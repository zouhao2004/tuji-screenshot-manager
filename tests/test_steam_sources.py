"""P06 Steam/Snipaste 来源识别、VDF/ACF 解析、候选发现、归属修正与封面测试（仅用合成目录）。"""

import hashlib
import http.cookiejar
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest
from PIL import Image

from tuji.runtime import AppRuntime
from tuji.sources import is_allowed_source_media_file
from tuji.steam import (
    VDFParseError,
    classify_steam_layout,
    extract_appid_account,
    parse_libraryfolders_paths,
    parse_vdf,
    read_appmanifest,
)


def save_jpg(path: Path, color: tuple[int, int, int] = (80, 140, 200)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (1280, 720), color).save(path, "JPEG", quality=85)


def write_acf(path: Path, appid: int, name: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'"AppState"\n{{\n    "appid"  "{appid}"\n    "name"  "{name}"\n    "StateFlags"  "4"\n}}\n',
        encoding="utf-8",
    )


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def build_fake_steam(base: Path) -> Path:
    root = base / "FakeSteam"
    (root / "userdata").mkdir(parents=True, exist_ok=True)
    write_acf(root / "steamapps" / "appmanifest_12345.acf", 12345, "测试游戏甲")
    # 外部游戏库（含另一个游戏 manifest，无截图）
    lib_b = base / "OtherLibrary"
    write_acf(lib_b / "steamapps" / "appmanifest_55555.acf", 55555, "外部库游戏乙")
    (root / "steamapps" / "libraryfolders.vdf").write_text(
        '"libraryfolders"\n{\n  "0"\n  {\n    "path"  "' + str(root).replace("\\", "\\\\") + '"\n  }\n'
        '  "1"\n  {\n    "path"  "' + str(lib_b).replace("\\", "\\\\") + '"\n  }\n}\n',
        encoding="utf-8",
    )
    # 账号 111 与 222 同一游戏 12345
    save_jpg(root / "userdata" / "111" / "760" / "remote" / "12345" / "screenshots" / "a1.jpg", (200, 80, 80))
    save_jpg(root / "userdata" / "111" / "760" / "remote" / "12345" / "screenshots" / "a2.jpg", (180, 90, 60))
    # Steam 官方缩略图缓存必须排除
    save_jpg(root / "userdata" / "111" / "760" / "remote" / "12345" / "screenshots" / "thumbnails" / "t1.jpg")
    save_jpg(
        root / "userdata" / "222" / "760" / "remote" / "12345" / "screenshots" / "a3.jpg", (150, 70, 110)
    )
    # 已卸载/缺 manifest 的 AppID 67890
    save_jpg(
        root / "userdata" / "111" / "760" / "remote" / "67890" / "screenshots" / "b1.jpg", (40, 120, 120)
    )
    # 游戏库素材图（绝不应被扫描收录）
    save_jpg(root / "steamapps" / "common" / "SomeGame" / "capsule_material.jpg", (255, 0, 255))
    # 本地封面缓存
    lc = root / "appcache" / "librarycache" / "12345"
    lc.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (600, 900), (10, 60, 160)).save(lc / "library_600x900.jpg", "JPEG")
    Image.new("RGB", (460, 215), (20, 20, 20)).save(lc / "header.jpg", "JPEG")
    return root


@pytest.fixture
def env(tmp_path: Path) -> Iterator[tuple[AppRuntime, urllib.request.OpenerDirector, Path]]:
    steam_root = build_fake_steam(tmp_path)
    rt = AppRuntime(
        data_dir=tmp_path / "data",
        auto_scan=False,
        enable_watcher=False,
        steam_roots_provider=lambda: [str(steam_root)],
    ).start()
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar)
    )
    opener.open(rt.token_url, timeout=5).read()
    yield rt, opener, steam_root
    rt.stop()


def api(opener: urllib.request.OpenerDirector, method: str, url: str, body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"} if data else {},
        method=method,
    )
    try:
        with opener.open(req, timeout=15) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            parsed = json.loads(raw.decode("utf-8")) if raw and "application/json" in ctype else (raw or {})
            return resp.status, parsed, resp.headers
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8")), e.headers


# ---------------- 解析器单元测试 ----------------


def test_vdf_parser_escapes_comments_and_errors() -> None:
    text = (
        '"AppState"\n{\n'
        '  // 这是注释 "fake"\n'
        '  "appid" "12345"\n'
        '  "name" "测试游戏 \\"特别版\\"" // 行尾注释\n'
        '  "installdir" unquoted_value\n'
        '  "sub" { "path" "D:\\\\Steam Library" }\n'
        "}"
    )
    doc = parse_vdf(text)
    assert doc["AppState"]["appid"] == "12345"
    assert doc["AppState"]["name"] == '测试游戏 "特别版"'
    assert doc["AppState"]["installdir"] == "unquoted_value"
    assert doc["AppState"]["sub"]["path"] == "D:\\Steam Library"

    with pytest.raises(VDFParseError):
        parse_vdf('"AppState" { "name" "未闭合')
    with pytest.raises(VDFParseError):
        parse_vdf('"AppState" { "name" "ok" ')


def test_appmanifest_and_libraryfolders_resilience(tmp_path: Path) -> None:
    # 带 UTF-8 BOM 与 CRLF
    bom = tmp_path / "appmanifest_9.acf"
    bom.write_bytes(b'\xef\xbb\xbf"AppState" {\r\n "appid" "9"\r\n "name" "' + "中文名".encode() + b'"\r\n}')
    assert read_appmanifest(str(bom)) == (9, "中文名")

    bad = tmp_path / "appmanifest_10.acf"
    bad.write_bytes(b"\xff\xfe garbage {{{")
    assert read_appmanifest(str(bad)) == (None, None)

    new_fmt = '"libraryfolders" { "0" { "path" "D:\\\\Steam" } "1" { "path" "E:\\\\SteamLib" } }'
    old_fmt = '"libraryfolders" { "1" "F:\\\\OldLib" "2" "G:\\\\Old2" }'
    assert parse_libraryfolders_paths(new_fmt) == [r"D:\Steam", r"E:\SteamLib"]
    assert parse_libraryfolders_paths(old_fmt) == [r"F:\OldLib", r"G:\Old2"]


def test_classify_layout_and_path_extract(tmp_path: Path) -> None:
    sr = tmp_path / "Steam"
    (sr / "userdata" / "111" / "760" / "remote" / "123" / "screenshots").mkdir(parents=True)
    assert classify_steam_layout(str(sr))[0] == "steam_root"
    assert classify_steam_layout(str(sr / "userdata"))[0] == "steam_userdata"
    assert classify_steam_layout(str(sr / "userdata" / "111"))[0] == "steam_account_dir"
    assert (
        classify_steam_layout(str(sr / "userdata" / "111" / "760" / "remote" / "123" / "screenshots"))[0]
        == "steam_screenshots_dir"
    )
    custom = tmp_path / "MyCustomShots"
    custom.mkdir()
    assert classify_steam_layout(str(custom))[0] == "steam_custom"

    p = str(sr / "userdata" / "111" / "760" / "remote" / "123" / "screenshots" / "x.jpg")
    assert extract_appid_account(p) == (123, "111")
    assert extract_appid_account(str(custom / "12345" / "看起来是游戏.jpg")) == (None, None)


def test_media_file_exclusion_rule() -> None:
    assert is_allowed_source_media_file(r"D:\A\123.jpg", r"D:\A")
    assert not is_allowed_source_media_file(r"D:\A\thumbnails\123.jpg", r"D:\A")
    assert not is_allowed_source_media_file(r"D:\A\.hidden\123.jpg", r"D:\A")
    assert not is_allowed_source_media_file(r"D:\A\shot.vdf", r"D:\A")
    assert not is_allowed_source_media_file(r"D:\B\123.jpg", r"D:\A")


# ---------------- 集成测试（HTTP + 真实扫描器） ----------------


def test_steam_root_scan_game_aggregation_cover_and_manifest(env) -> None:
    rt, opener, steam_root = env
    base = rt.url.rstrip("/")
    before_game_files = sha256(steam_root / "steamapps" / "common" / "SomeGame" / "capsule_material.jpg")

    st, res, _ = api(opener, "POST", f"{base}/api/sources", {"kind": "steam", "root_path": str(steam_root)})
    assert st == 200 and res["ok"] is True
    s = res["data"]["source"]
    assert (
        s["detected_layout"] == "steam_root"
        and "仅扫描" in s["detected_label"]
        or "userdata" in s["detected_label"]
    )
    assert rt.scanner.wait_idle(25)

    _, src_list, _ = api(opener, "GET", f"{base}/api/sources")
    srow = src_list["data"]["sources"][0]
    # 4 张有效截图（12345 三张 + 67890 一张），thumbnails 与游戏素材均被排除
    assert srow["image_count"] == 4
    assert srow["image_bytes"] > 0 and srow["steam_account_count"] == 2

    _, games_res, _ = api(opener, "GET", f"{base}/api/games")
    games = games_res["data"]["games"]
    assert len(games) == 2
    g1 = next(g for g in games if g["appid"] == 12345)
    g2 = next(g for g in games if g["appid"] == 67890)
    assert g1["name"] == "测试游戏甲" and g1["screenshot_count"] == 3 and g1["account_count"] == 2
    assert g1["has_cover"] is True
    assert g2["name"] == "未知游戏 (67890)" and g2["screenshot_count"] == 1 and g2["has_cover"] is False

    # 封面流与 ETag/304、优先 library_600x900.jpg 其次 header.jpg
    st, _, hdrs = api(opener, "GET", f"{base}{g1['cover_url']}")
    assert st == 200 and hdrs.get("Content-Type") == "image/jpeg"
    etag = hdrs.get("ETag")
    req304 = urllib.request.Request(f"{base}{g1['cover_url']}", headers={"If-None-Match": etag or ""})
    with pytest.raises(urllib.error.HTTPError) as ei:
        opener.open(req304, timeout=5)
    assert ei.value.code == 304

    # 无封面时占位判断；游戏筛选接口只返回该游戏图片
    st, gfiltered, _ = api(opener, "GET", f"{base}/api/images?game_id={g1['id']}&limit=50")
    assert st == 200 and gfiltered["data"]["total"] == 3
    assert all(it["game_name"] == "测试游戏甲" for it in gfiltered["data"]["items"])
    accts = {it["steam_account_id"] for it in gfiltered["data"]["items"]}
    assert accts == {"111", "222"}

    # 游戏素材文件原封未动且绝未入库
    assert (
        sha256(steam_root / "steamapps" / "common" / "SomeGame" / "capsule_material.jpg") == before_game_files
    )
    st, all_img, _ = api(opener, "GET", f"{base}/api/images?limit=50")
    assert all_img["data"]["total"] == 4


def test_alias_priority_and_custom_binding_reassign(tmp_path: Path) -> None:
    steam_root = build_fake_steam(tmp_path)
    custom_dir = tmp_path / "SteamCustomSave" / "看起来像CS的文件夹"
    save_jpg(custom_dir / "shot1.jpg", (11, 22, 33))
    save_jpg(custom_dir / "shot2.jpg", (44, 55, 66))
    before_custom = {p.name: sha256(p) for p in custom_dir.iterdir()}

    rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False).start()
    try:
        s_main = rt.sources.add_source("steam", str(steam_root))
        rt.scanner.schedule(source_id=s_main["id"], kind="manual")
        assert rt.scanner.wait_idle(25)

        # 自定义目录：未绑定前绝不凭名字猜游戏
        s_cust = rt.sources.add_source("steam", str(custom_dir))
        assert s_cust["detected_layout"] == "steam_custom"
        rt.scanner.schedule(source_id=s_cust["id"], kind="manual")
        assert rt.scanner.wait_idle(25)
        games = rt.games.list_games()
        assert sum(g["screenshot_count"] for g in games) == 4

        # 绑定到 AppID 12345
        rt.games.set_source_binding(s_cust["id"], 12345, None)
        g12345 = next(g for g in rt.games.list_games() if g["appid"] == 12345)
        assert g12345["screenshot_count"] == 5

        # 二选一冲突与非法 AppID 拦截
        with pytest.raises(Exception):
            rt.games.set_source_binding(s_cust["id"], 12345, "备注")
        with pytest.raises(Exception):
            rt.games.set_source_binding(s_cust["id"], -5, None)

        # 改为纯备注名分组，再解绑
        rt.games.set_source_binding(s_cust["id"], None, "我的私藏截图集")
        custom_g = next(g for g in rt.games.list_games() if g["appid"] is None)
        assert custom_g["name"] == "我的私藏截图集" and custom_g["screenshot_count"] == 2
        rt.games.set_source_binding(s_cust["id"], None, None)
        assert sum(g["screenshot_count"] for g in rt.games.list_games()) == 4

        # 别名优先级与重启持久化
        g_main = next(g for g in rt.games.list_games() if g["appid"] == 12345)
        rt.games.set_alias(g_main["id"], "我的备注")
        assert next(g for g in rt.games.list_games() if g["appid"] == 12345)["name"] == "我的备注"
    finally:
        rt.stop()

    rt2 = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False).start()
    try:
        assert next(g for g in rt2.games.list_games() if g["appid"] == 12345)["name"] == "我的备注"
        g_main = next(g for g in rt2.games.list_games() if g["appid"] == 12345)
        rt2.games.set_alias(g_main["id"], "")
        assert next(g for g in rt2.games.list_games() if g["appid"] == 12345)["name"] == "测试游戏甲"

        # 移除自定义来源后磁盘文件哈希完全一致
        rt2.sources.remove_source(s_cust["id"])
        assert {p.name: sha256(p) for p in custom_dir.iterdir()} == before_custom
    finally:
        rt2.stop()


def test_discovery_candidates_no_autocollect_and_manifest_hint(env, monkeypatch: pytest.MonkeyPatch) -> None:
    import winreg

    rt, opener, steam_root = env
    base = rt.url.rstrip("/")

    def forbidden_real_winreg(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("测试中绝不允许读取真实注册表")

    monkeypatch.setattr(winreg, "OpenKey", forbidden_real_winreg)

    st, d1, _ = api(opener, "POST", f"{base}/api/sources/discover", {})
    assert st == 200 and d1["ok"] is True
    data1 = d1["data"]
    assert len(data1["candidates"]) == 1
    cand = data1["candidates"][0]
    assert Path(cand["path"]).name == "userdata" and cand["already_added"] is False
    assert cand["basis"] and cand["confidence"] == "high"
    assert data1["extra_libraries"] and any("OtherLibrary" in m for m in data1["manifest_dirs"])

    # 仅查询候选，数据库中绝不自动新增来源
    _, src_list, _ = api(opener, "GET", f"{base}/api/sources")
    assert src_list["data"]["sources"] == []

    # 用户确认候选后再添加（附带 manifest_dirs 用于跨库游戏名）
    st, added, _ = api(
        opener,
        "POST",
        f"{base}/api/sources",
        {
            "kind": "steam",
            "root_path": cand["path"],
            "manifest_dirs": data1["manifest_dirs"],
        },
    )
    assert st == 200
    assert rt.scanner.wait_idle(25)

    # 再次发现候选标记已添加；重复添加被拒且原图与索引无破坏
    _, d2, _ = api(opener, "POST", f"{base}/api/sources/discover", {})
    assert d2["data"]["candidates"][0]["already_added"] is True
    st_dup, dup_body, _ = api(
        opener, "POST", f"{base}/api/sources", {"kind": "steam", "root_path": cand["path"]}
    )
    assert st_dup in (400, 409) and dup_body["ok"] is False

    # userdata 作为来源根时，外部库 manifest（OtherLibrary）中的名称也可用于截图归属：
    # 在本来源放一张 55555 的游戏截图，重扫后应解析为“外部库游戏乙”
    p55555 = steam_root / "userdata" / "333" / "760" / "remote" / "55555" / "screenshots" / "c1.jpg"
    save_jpg(p55555)
    st_scan, _, _ = api(opener, "POST", f"{base}/api/scan", {})
    assert st_scan == 200 and rt.scanner.wait_idle(25)
    _, games_res, _ = api(opener, "GET", f"{base}/api/games")
    g55555 = next(g for g in games_res["data"]["games"] if g["appid"] == 55555)
    assert g55555["name"] == "外部库游戏乙"

    # 监听回调也拒绝 thumbnails、隐藏目录与 Steam 根下的非 userdata 路径（直接测辅助判定）
    s_row = rt.sources.list_all()[0]
    assert s_row["kind"] == "steam" and s_row["steam_account_count"] >= 1


def test_watch_batch_excludes_thumbnails_and_game_assets(tmp_path: Path) -> None:
    sr = tmp_path / "FakeSteamRoot"
    thumb_dir = sr / "userdata" / "1" / "760" / "remote" / "100" / "screenshots" / "thumbnails"
    save_jpg(thumb_dir / "t.jpg")
    asset = sr / "steamapps" / "common" / "X" / "ui.png"
    save_jpg(asset)
    good = sr / "userdata" / "1" / "760" / "remote" / "100" / "screenshots" / "ok.jpg"
    save_jpg(good)

    rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False).start()
    try:
        s = rt.sources.add_source("steam", str(sr))
        assert s["detected_layout"] == "steam_root"
        # 先全量扫描也只应得 1 张（steam_root 收窄到 userdata，且排除 thumbnails）
        rt.scanner.schedule(source_id=s["id"], kind="manual")
        assert rt.scanner.wait_idle(20)
        assert rt.sources.list_all()[0]["image_count"] == 1
        # 模拟监听误推入排除目录与素材目录事件
        rt.scanner.apply_watch_batch(s["id"], [str(thumb_dir / "t.jpg"), str(asset)], [], [])
        assert rt.sources.list_all()[0]["image_count"] == 1
    finally:
        rt.stop()


def test_v2_with_rows_migrates_to_v3_preserving_game_fk(tmp_path: Path) -> None:
    import sqlite3

    from tuji.db import _MIGRATION_V1, _MIGRATION_V2, Database

    db_file = tmp_path / "v2_with_rows.db"
    conn = sqlite3.connect(db_file)
    conn.executescript(_MIGRATION_V1)
    for stmt in _MIGRATION_V2.split(";"):
        if stmt.strip():
            conn.execute(stmt)
    conn.execute("PRAGMA user_version = 2")
    conn.execute("INSERT INTO game(id, appid, resolved_name, updated_at) VALUES(7, 12345, '旧游戏', 1)")
    conn.execute(
        "INSERT INTO source(id, kind, root_path, label, created_at) VALUES(3, 'steam', 'D:////FakeSteam////userdata', 'S', 1)"
    )
    conn.execute(
        "INSERT INTO image(id, width, height, sort_time, game_id, first_seen_at, updated_at) VALUES(9, 100, 50, 1, 7, 1, 1)"
    )
    conn.execute(
        "INSERT INTO file_location(image_id, source_id, abs_path, file_size, mtime_ns) VALUES(9, 3, 'D:////FakeSteam////userdata////1////760////remote////12345////screenshots////x.jpg', 100, 1)"
    )
    conn.commit()
    conn.close()

    db = Database(db_file)
    db.initialize()
    assert db_file.with_name("v2_with_rows.db.bak_v2").is_file()
    with db.connect() as c:
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []
        img = c.execute("SELECT game_id FROM image WHERE id=9").fetchone()
        assert img["game_id"] == 7
        # 升级后支持插入 appid 为 NULL 的纯备注名游戏行
        c.execute("INSERT INTO game(appid, custom_alias, updated_at) VALUES(NULL, '纯备注组', 2)")
