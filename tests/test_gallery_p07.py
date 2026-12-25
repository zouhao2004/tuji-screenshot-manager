"""P07 图库查询过滤、同时间戳游标边界、容量合计、收藏与缩略图宽度设置测试。"""

import http.cookiejar
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest
from PIL import Image

from tuji.runtime import AppRuntime


@pytest.fixture
def env(tmp_path: Path) -> Iterator[tuple[AppRuntime, urllib.request.OpenerDirector]]:
    rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False).start()
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar)
    )
    opener.open(rt.token_url, timeout=5).read()
    yield rt, opener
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
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def make_png(path: Path, size: tuple[int, int] = (320, 180)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (70, 120, 180)).save(path, "PNG")


def test_p07_pagination_same_timestamp_kind_and_favorite_filters(env) -> None:
    rt, opener = env
    base = rt.url.rstrip("/")
    s_dir = rt.paths.data_dir.parent / "Snipaste 多日期"

    # 25 张完全同 mtime 的 Snipaste 图（构造同时间戳分页压力）+ 2 个昨天日期组
    fixed_mtime = int(time.time()) - 86400 * 2
    for i in range(25):
        p = s_dir / f"same_ts_{i:02d}.png"
        make_png(p)
        ts_ns = fixed_mtime * 1_000_000_000
        import os

        os.utime(p, ns=(ts_ns, ts_ns))
    # 另外 4 张较新 mtime 图
    for i in range(4):
        make_png(s_dir / f"newer_{i}.png")
    # Steam 来源 3 张（标准 userdata 结构）
    s_steam_root = rt.paths.data_dir.parent / "SteamDir"
    st_ud = s_steam_root / "userdata" / "1" / "760" / "remote" / "12345" / "screenshots"
    for i in range(3):
        make_png(st_ud / f"st_{i}.png")

    rt.sources.add_source("snipaste", str(s_dir))
    rt.sources.add_source("steam", str(s_steam_root))
    tid_all = rt.scanner.schedule(None, kind="manual")
    assert rt.scanner.wait_idle(25)
    # BUG-006 回归：任务终态必须在所有来源完成后才置 done，且汇总计数包含全部来源
    assert rt.tasks.get(tid_all)["state"] == "done"
    assert rt.tasks.get(tid_all)["counters"]["indexed"] == 32
    assert "新增/更新 32" in (rt.tasks.get(tid_all)["message"] or "")

    # 游标分页 limit=6 翻完全部（32 张），同 sort_time 25 张不得重复或遗漏
    seen: list[int] = []
    cursor = None
    while True:
        q = "limit=6"
        if cursor:
            q += "&cursor=" + urllib.parse.quote(cursor)
        st, page = api(opener, "GET", f"{base}/api/images?{q}")
        assert st == 200
        d = page["data"]
        for it in d["items"]:
            seen.append(it["location_id"])
        if not d["next_cursor"]:
            assert d["total_bytes"] > 0
            break
        cursor = d["next_cursor"]
    assert len(seen) == len(set(seen)) == 32

    # kind=snipaste 只返回 29 张，kind=steam 只返回 3 张（st_0..2 共 3 张）
    _, sn = api(opener, "GET", f"{base}/api/images?kind=snipaste&limit=100")
    _, st_res = api(opener, "GET", f"{base}/api/images?kind=steam&limit=100")
    assert sn["data"]["total"] == 29 and st_res["data"]["total"] == 3

    # 收藏 2 张图，重启后仍保留；收藏过滤、类型小片过滤与 total_bytes 精确
    loc1 = sn["data"]["items"][0]["location_id"]
    loc2 = st_res["data"]["items"][0]["location_id"]
    assert (
        api(opener, "POST", f"{base}/api/images/{loc1}/favorite", {"is_favorite": True})[1]["data"][
            "is_favorite"
        ]
        is True
    )
    assert api(opener, "POST", f"{base}/api/images/{loc2}/favorite", {"is_favorite": True})[0] == 200

    _, fav_all = api(opener, "GET", f"{base}/api/images?favorite=1&limit=10")
    assert fav_all["data"]["total"] == 2
    assert fav_all["data"]["total_bytes"] == sum(it["file_size"] for it in fav_all["data"]["items"])
    _, fav_steam = api(opener, "GET", f"{base}/api/images?favorite=1&kind=steam&limit=10")
    assert fav_steam["data"]["total"] == 1
    assert fav_steam["data"]["items"][0]["location_id"] == loc2

    # 非法参数与越界位置拒绝
    assert api(opener, "POST", f"{base}/api/images/{loc1}/favorite", {"is_favorite": 1})[0] == 400
    assert api(opener, "POST", f"{base}/api/images/999999/favorite", {"is_favorite": True})[0] == 404
    assert api(opener, "GET", f"{base}/api/images?kind=invalid")[0] == 400

    rt.stop()
    rt2 = AppRuntime(data_dir=rt.paths.data_dir, auto_scan=False, enable_watcher=False).start()
    try:
        rt2_jar = http.cookiejar.CookieJar()
        op2 = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(rt2_jar)
        )
        op2.open(rt2.token_url, timeout=5).read()
        _, fav_after = api(op2, "GET", f"{rt2.url.rstrip('/')}/api/images?favorite=1")
        assert fav_after["data"]["total"] == 2
        # 取消收藏
        st_un, body_un = api(
            op2, "POST", f"{rt2.url.rstrip('/')}/api/images/{loc1}/favorite", {"is_favorite": False}
        )
        assert st_un == 200 and body_un["data"]["is_favorite"] is False
        _, fav_left = api(op2, "GET", f"{rt2.url.rstrip('/')}/api/images?favorite=1")
        assert fav_left["data"]["total"] == 1
    finally:
        rt2.stop()


def test_thumb_size_setting_persistence_and_validation(tmp_path: Path) -> None:
    from tuji.db import Database
    from tuji.settings import SettingsService

    db = Database(tmp_path / "s.db")
    db.initialize()
    svc = SettingsService(db)
    assert svc.get_all()["thumb_size_px"] == 220
    got = svc.update({"thumb_size_px": 300, "view_mode": "compact"})
    assert got["thumb_size_px"] == 300 and got["view_mode"] == "compact"
    with pytest.raises(Exception):
        svc.update({"thumb_size_px": 120, "theme_choice": "dark"})  # 原子拒绝，theme 也不应被部分写入
    assert svc.get_all()["theme_choice"] == "light" and svc.get_all()["thumb_size_px"] == 300
    with pytest.raises(Exception):
        svc.update({"thumb_size_px": 400})
    with pytest.raises(Exception):
        svc.update({"thumb_size_px": True})

    svc2 = SettingsService(Database(db.path))
    assert svc2.get_all()["thumb_size_px"] == 300
    reset = svc.reset()
    assert reset["thumb_size_px"] == 220 and reset["view_mode"] == "immersive"
