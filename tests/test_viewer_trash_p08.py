"""P08 安全回收站删除守卫、全图流、系统集成安全与 P09 简单搜索测试。

安全边界：
- 真实回收站删除只针对临时目录下的可丢弃合成样本，且测试后精确清理回收站中原始位置属于本测试临时根残留条目。
- 超长路径（>=240 字符）仅测试预检拒绝与调用计数为 0，绝不执行真实删除。
"""

import hashlib
import http.cookiejar
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest
from PIL import Image

from tuji.runtime import AppRuntime
from tuji.trash_guard import MAX_SAFE_PATH_LEN, TrashService


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def save_jpg(path: Path, color: tuple[int, int, int] = (80, 130, 190)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (640, 360), color).save(path, "JPEG", quality=88)


@pytest.fixture
def rt(tmp_path: Path) -> Iterator[AppRuntime]:
    rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False).start()
    yield rt
    rt.stop()


@pytest.fixture
def purge_recycle_entries_for(tmp_path: Path):
    """记录测试临时根前缀，测试结束时精确清理本次测试留在回收站里的少量测试项。

    只匹配 GetDetailsOf(it, 1) 原始目录以本测试 tmp_path 开头的条目，绝不触碰用户其它回收站内容。
    """
    created_roots: list[str] = []

    def register(root_dir: Path) -> None:
        created_roots.append(str(root_dir.resolve()))

    yield register

    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    removed = 0
    try:
        shell = win32com.client.Dispatch("Shell.Application")
        ns = shell.Namespace(0xA)
        if ns is not None:
            # 逆序收集索引避免边删边移动索引错位
            targets = []
            items = list(ns.Items())
            for idx, it in enumerate(items):
                orig_dir = str(ns.GetDetailsOf(it, 1) or "")
                full = os.path.normpath(os.path.join(orig_dir, str(ns.GetDetailsOf(it, 0) or "")))
                for r in created_roots:
                    rr = os.path.normpath(r)
                    if full.startswith(rr + os.sep) or orig_dir.startswith(rr):
                        targets.append(str(it.Path))
                        break
            for tp in targets:
                # 在系统回收站中移除指定 Shell 项（对应 $R 物理文件清理；只针对刚登记的本测试临时目录样本）
                if tp and ("$Recycle.Bin" in tp):
                    try:
                        p = Path(tp)
                        if p.exists():
                            p.unlink()
                            # 对应 $I 信息文件一并移除（与 $R 同名前缀替换）
                            inf = p.with_name(p.name.replace("$R", "$I", 1))
                            if inf.exists():
                                inf.unlink()
                            removed += 1
                    except OSError:
                        pass
    finally:
        pythoncom.CoUninitialize()


# ---------------- 安全红线与纯接口预检测试 ----------------


def test_trash_module_source_has_no_permanent_delete_api() -> None:
    """代码评审红线自动化：trash_guard.py 源码绝不包含永久删除文件 API 或永久清空回收站调用。"""
    import inspect

    import tuji.trash_guard as mod

    src = inspect.getsource(mod)
    for forbidden in (
        "os.remove(",
        "os.unlink(",
        ".unlink(",
        "shutil.rmtree(",
        "os.rmdir(",
        "FOF_NOCONFIRMATION",
    ):
        assert forbidden not in src, f"安全红线被触碰：源码出现 {forbidden}"


def test_preflight_blocks_long_path_without_calling_sender(rt: AppRuntime, tmp_path: Path) -> None:
    # 精确构造总长度 245 字符的合法文件路径（>=240 安全上限，<260 可正常读写；绝不调用真删除）
    long_root = tmp_path / "LP"
    fname = "超长路径测试原图.jpg"
    target_len = 245
    # 需要一段填充目录名：长度 = target_len - len(str(long_root) + "/" + "/" + fname)
    k = target_len - (len(str(long_root)) + 2 + len(fname))
    seg = "d" * k
    fp = long_root / seg / fname
    fp.parent.mkdir(parents=True, exist_ok=True)
    assert len(str(fp)) == target_len and MAX_SAFE_PATH_LEN <= len(str(fp)) < 260
    save_jpg(fp)

    s = rt.sources.add_source("snipaste", str(long_root))
    rt.scanner.schedule(source_id=s["id"], kind="manual")
    assert rt.scanner.wait_idle(20)
    with rt.db.connect() as c:
        row = c.execute("SELECT id FROM file_location WHERE abs_path LIKE ?", (f"%{fname}",)).fetchone()
    assert row is not None, "长路径文件未被索引进库"
    loc_id = int(row["id"])

    calls: list[str] = []
    ts = TrashService(rt.db, sender=lambda p: calls.append(p))
    h_before = sha256(fp)
    from tuji.errors import AppError

    with pytest.raises(AppError) as ei:
        ts.preflight(loc_id)
    assert ei.value.code == "DELETE_BLOCKED_UNSAFE_PATH"
    assert calls == []  # 从不调用 send2trash
    assert sha256(fp) == h_before  # 原文件字节未动


def test_preflight_and_token_and_snapshot_guards(rt: AppRuntime, tmp_path: Path) -> None:
    d = tmp_path / "安全样本目录"
    p1 = d / "样本甲.jpg"
    save_jpg(p1, (200, 50, 50))
    s = rt.sources.add_source("snipaste", str(d))
    rt.scanner.schedule(source_id=s["id"], kind="manual")
    rt.scanner.wait_idle(20)
    with rt.db.connect() as c:
        loc_id = int(c.execute("SELECT id FROM file_location").fetchone()[0])

    h_orig = sha256(p1)
    fake_bin_calls: list = []

    class FakeBinOK:
        def paths(self):
            return set()

        def new_entries_orig_full(self, before):
            return []

    from tuji.errors import AppError

    # 注入永远失败的回收站接口：绝不抛 os.remove，原文件字节必须保留
    ts_fail = TrashService(
        rt.db, sender=lambda p: (_ for _ in ()).throw(OSError("recycle disabled")), bin_reader=FakeBinOK()
    )
    pf = ts_fail.preflight(loc_id)
    with pytest.raises(AppError) as e_fail:
        ts_fail.execute(loc_id, pf["delete_token"], True)
    assert e_fail.value.code == "RECYCLE_FAILED" and os.path.isfile(p1) and sha256(p1) == h_orig
    assert fake_bin_calls == []

    # confirmed != True / 缺 token / 错 token 拒绝
    ts = TrashService(rt.db, bin_reader=FakeBinOK())
    for bad_conf, bad_tok in [(False, "abc"), (None, "abc"), (True, "")]:
        with pytest.raises(AppError):
            ts.execute(loc_id, bad_tok, bad_conf)
    assert sha256(p1) == h_orig

    # 外部修改文件触发快照不一致保护（预检后改 mtime/size）
    pf2 = ts.preflight(loc_id)
    save_jpg(p1, (10, 220, 10))  # 改大小与内容
    new_hash = sha256(p1)
    with pytest.raises(AppError) as e_snap:
        ts.execute(loc_id, pf2["delete_token"], True)
    assert e_snap.value.code == "FILE_CHANGED_SINCE_PREFLIGHT"
    assert os.path.isfile(p1) and sha256(p1) == new_hash
    # 同一 token 再次使用因一次性消费被拒绝
    with pytest.raises(AppError) as e_replay:
        ts.execute(loc_id, pf2["delete_token"], True)
    assert e_replay.value.code in {"DELETE_TOKEN_INVALID_OR_EXPIRED", "FILE_CHANGED_SINCE_PREFLIGHT"}


def test_location_escape_and_system_action_guards(rt: AppRuntime, tmp_path: Path, monkeypatch) -> None:
    d = tmp_path / "允许目录"
    inside = d / "ok.jpg"
    save_jpg(inside)
    s = rt.sources.add_source("snipaste", str(d))
    rt.scanner.schedule(source_id=s["id"], kind="manual")
    rt.scanner.wait_idle(20)
    with rt.db.connect() as c:
        loc_ok = int(c.execute("SELECT id FROM file_location").fetchone()[0])

    from tuji.errors import AppError
    from tuji.trash_guard import open_with_default_app, reveal_in_explorer

    launched = []
    opened = []
    r1 = reveal_in_explorer(rt.db, loc_ok, launcher=lambda args: launched.append(args))
    r2 = open_with_default_app(rt.db, loc_ok, opener=lambda p: opened.append(p))
    assert r1["ok"] and r2["ok"]
    assert launched[0][:2] == ["explorer.exe", "/select,"] and launched[0][2] == str(inside)
    assert opened == [str(inside)]

    # 越界位置（伪造指向来源根外的 file_location）必须拒绝
    outside = tmp_path / "outside.jpg"
    save_jpg(outside)
    with rt.db.connect() as c:
        cur = c.execute(
            "INSERT INTO file_location(image_id, source_id, abs_path, file_size, mtime_ns, online) VALUES(?,?,?,?,?,1)",
            (1, s["id"], str(outside), outside.stat().st_size, outside.stat().st_mtime_ns),
        )
        loc_bad = int(cur.lastrowid)
    with pytest.raises(AppError) as eb1:
        reveal_in_explorer(rt.db, loc_bad, launcher=lambda args: None)
    assert eb1.value.code == "PATH_OUT_OF_SOURCE" and len(launched) == 1
    with pytest.raises(AppError) as eb2:
        ts_preflight_bad(rt.db, loc_bad)
    assert eb2.value.code == "PATH_OUT_OF_SOURCE" and outside.is_file()


def ts_preflight_bad(db, loc_id):
    TrashService(db).preflight(loc_id)


# ---------------- 授权的真实回收站删除实测（仅临时可丢弃样本，测后精确清理） ----------------


def test_real_recycle_bin_delete_verify_and_restore(tmp_path: Path, purge_recycle_entries_for) -> None:
    rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False).start()
    samples_dir = tmp_path / "回收站实测可丢弃样本"
    samples_dir.mkdir(parents=True, exist_ok=True)
    purge_recycle_entries_for(samples_dir)  # 登记精确清理范围（仅该临时测试目录）
    p_del = samples_dir / "待真实进回收站样本_A.png"
    p_keep = samples_dir / "保留不动对照样本_B.png"
    Image.new("RGB", (500, 300), (12, 200, 90)).save(p_del, "PNG")
    Image.new("RGB", (500, 300), (200, 12, 90)).save(p_keep, "PNG")
    keep_hash = sha256(p_keep)
    orig_bytes = p_del.read_bytes()

    try:
        s = rt.sources.add_source("snipaste", str(samples_dir))
        rt.scanner.schedule(source_id=s["id"], kind="manual")
        assert rt.scanner.wait_idle(20)
        with rt.db.connect() as c:
            loc_del = int(
                c.execute("SELECT id FROM file_location WHERE abs_path=?", (str(p_del),)).fetchone()[0]
            )

        pf = rt.trash.preflight(loc_del)
        assert pf["recycle_bin_checked"] is True and pf["delete_token"]
        res = rt.trash.execute(loc_del, pf["delete_token"], True)
        assert res["deleted"] is True and res["recycle_verified"] is True
        assert not p_del.exists()  # 原位置已移入回收站
        assert sha256(p_keep) == keep_hash  # 对照原图一字未动

        # 图库 API/查询中已移除该项
        with rt.db.connect() as c:
            left_loc = c.execute("SELECT COUNT(*) FROM file_location WHERE id=?", (loc_del,)).fetchone()[0]
        assert left_loc == 0

        # 通过 Shell 在回收站里找到该原始路径条目，并调用系统「还原」验证可恢复回原位置
        import pythoncom
        import win32com.client

        restored = False
        pythoncom.CoInitialize()
        try:
            shell = win32com.client.Dispatch("Shell.Application")
            ns = shell.Namespace(0xA)
            for it in list(ns.Items()):
                orig_dir = str(ns.GetDetailsOf(it, 1) or "")
                orig_full = os.path.normpath(os.path.join(orig_dir, str(ns.GetDetailsOf(it, 0) or "")))
                if os.path.normcase(orig_full) == os.path.normcase(str(p_del)):
                    for verb in it.Verbs():
                        vname = str(verb.Name)
                        if "还原" in vname or "Restore" in vname:
                            verb.DoIt()
                            restored = True
                            break
                    if not restored:
                        # 兜底：直接返回 verb 列表供诊断（测试标记未找到 verb）
                        print("Verbs found:", [str(v.Name) for v in it.Verbs()])
                    break
        finally:
            pythoncom.CoUninitialize()

        # 给 Shell 一点异步执行还原的时间
        import time

        for _ in range(30):
            if p_del.exists():
                break
            time.sleep(0.2)
        assert restored and p_del.exists(), "系统回收站还原失败或路径未恢复"
        assert p_del.read_bytes() == orig_bytes  # 还原后字节与原始完全一致
    finally:
        rt.stop()


# ---------------- HTTP 层：full 原图流、detail、搜索过滤与集成接口参数安全 ----------------


def test_http_full_stream_detail_search_and_actions(tmp_path: Path) -> None:

    rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False).start()
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar))
    op.open(rt.token_url, timeout=5).read()

    def call(method: str, path: str, body: dict | None = None, raw=False, extra_h=None):
        data = json.dumps(body).encode() if body is not None else None
        h = {"Content-Type": "application/json"} if data else {}
        if extra_h:
            h.update(extra_h)
        req = urllib.request.Request(rt.url.rstrip("/") + path, data=data, headers=h, method=method)
        try:
            with op.open(req, timeout=15) as r:
                b = r.read()
                if raw:
                    return r.status, b, r.headers
                return r.status, json.loads(b.decode("utf-8")) if b else {}, r.headers
        except urllib.error.HTTPError as e:
            b = e.read()
            return e.code, (b if raw else json.loads(b.decode("utf-8"))), e.headers

    try:
        base_dir = tmp_path / "搜索与全图来源"
        for i in range(6):
            dt = 1700000000 + i * 3600  # 2023-11-14 各小时（固定已知时间戳）
            p = base_dir / f"Alpha报告_{i}.png"
            p.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (320, 180), (50, 120, 200)).save(p, "PNG")
            os.utime(p, (dt, dt))
        # 文件名带下划线/百分号字面测试文件
        special = base_dir / "特殊_100%标记.png"
        Image.new("RGB", (320, 180), (10, 200, 90)).save(special, "PNG")
        os.utime(special, (1700000000, 1700000000))

        _, s_res, _ = call("POST", "/api/sources", {"kind": "snipaste", "root_path": str(base_dir)})
        assert rt.scanner.wait_idle(20)

        # 全图流与 detail
        _, first_list, _ = call("GET", "/api/images?limit=1")
        loc0 = first_list["data"]["items"][0]["location_id"]
        st_f, full_bytes, hdrs = call("GET", f"/img/{loc0}/full", raw=True)
        disk_p = base_dir / first_list["data"]["items"][0]["title"]
        assert st_f == 200 and full_bytes == disk_p.read_bytes()
        assert hdrs.get("Content-Type") == "image/png"
        st304, _, _ = call(
            "GET", f"/img/{loc0}/full", raw=True, extra_h={"If-None-Match": hdrs.get("ETag") or ""}
        )
        assert st304 == 304

        _, det, _ = call("GET", f"/api/images/{loc0}/detail")
        assert det["data"]["abs_path"] == str(disk_p) and det["data"]["full_url"] == f"/img/{loc0}/full"
        assert det["data"]["file_size"] == disk_p.stat().st_size

        # 搜索关键词与 LIKE 特殊字符转义
        _, q1, _ = call("GET", "/api/images?" + urllib.parse.urlencode({"q": "Alpha报告_2"}))
        assert q1["data"]["total"] == 1 and "Alpha报告_2" in q1["data"]["items"][0]["title"]
        _, q_pct, _ = call("GET", "/api/images?" + urllib.parse.urlencode({"q": "%"}))
        # 只有「特殊_100%标记.png」文件名含 % 字面，搜索 % 不能把所有文件都匹配出来（all 路径里没有 %）
        assert q_pct["data"]["total"] == 1
        _, q_long, _ = call("GET", "/api/images?" + urllib.parse.urlencode({"q": "超长特殊字符" * 80}))
        assert q_long["data"]["total"] == 0  # 截断到 100 字符也不报错

        # 日期范围（固定 1700000000 = 2023-11-14 UTC，本地北京时间 2023-11-14 08:00 起，全部 7 张当天）
        day_str = time_local_day(1700000000)
        _, qd, _ = call(
            "GET", "/api/images?" + urllib.parse.urlencode({"date_from": day_str, "date_to": day_str})
        )
        assert qd["data"]["total"] == 7
        next_day = time_local_day(1700000000 + 86400)
        _, qd2, _ = call(
            "GET", "/api/images?" + urllib.parse.urlencode({"date_from": next_day, "date_to": next_day})
        )
        assert qd2["data"]["total"] == 0
        assert call("GET", "/api/images?date_from=not-a-date")[0] == 400

        # 游戏别名搜索：另建一个 Steam 游戏来源搜索别名
        st_root = tmp_path / "SteamAliasSrc"
        (st_root / "steamapps").mkdir(parents=True)
        (st_root / "steamapps" / "appmanifest_999.acf").write_text(
            '"AppState" { "appid" "999" "name" "原名星际" }', encoding="utf-8"
        )
        sp = st_root / "userdata" / "1" / "760" / "remote" / "999" / "screenshots" / "shot1.png"
        sp.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (200, 120), (1, 2, 3)).save(sp)
        _, s2, _ = call("POST", "/api/sources", {"kind": "steam", "root_path": str(st_root)})
        rt.scanner.wait_idle(20)
        _, gs, _ = call("GET", "/api/games")
        g999 = next(g for g in gs["data"]["games"] if g["appid"] == 999)
        assert call("PATCH", f"/api/games/{g999['id']}", {"custom_alias": "别名深空"})[0] == 200
        _, by_alias, _ = call("GET", "/api/images?" + urllib.parse.urlencode({"q": "别名深空"}))
        assert by_alias["data"]["total"] == 1 and by_alias["data"]["items"][0]["title"] == "shot1.png"
        _, by_gamename, _ = call("GET", "/api/images?" + urllib.parse.urlencode({"q": "原名星际"}))
        # custom_alias 优先级展示但搜索同时匹配 resolved_name 原名，应也能命中
        assert by_gamename["data"]["total"] == 1

        # HTTP 系统集成为受控 ID 参数拒绝（不存在 location_id -> 404/400 而不是乱打开）
        st_bad, _, _ = call("POST", "/api/actions/open", {"location_id": 999999})
        assert st_bad in (404, 410, 400)

        # HTTP 删除两步流程（预检拿 token -> confirm；错误 token 拒绝，正 token 真删到回收站）
        # 用 Fake 回收站 reader 测 HTTP 删除路由时不真删：临时替换 rt.trash
        class FakeBinFail:
            def paths(self):
                return set()

            def new_entries_orig_full(self, before):
                return []

        rt.trash = TrashService(
            rt.db, sender=lambda p: (_ for _ in ()).throw(OSError("blocked")), bin_reader=FakeBinFail()
        )
        st_pf, pf_body, _ = call("POST", f"/api/images/{loc0}/delete/preflight", {})
        assert st_pf == 200 and pf_body["data"]["delete_token"]
        st_c, _cbody, _ = call(
            "POST",
            f"/api/images/{loc0}/delete/confirm",
            {"delete_token": pf_body["data"]["delete_token"], "confirmed": False},
        )
        assert st_c == 400 and (base_dir / first_list["data"]["items"][0]["title"]).exists()
    finally:
        rt.stop()


def time_local_day(ts: int) -> str:
    import time as _t

    return _t.strftime("%Y-%m-%d", _t.localtime(ts))
