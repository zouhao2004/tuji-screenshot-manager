"""P11 设置中心、数据备份恢复与维护动作测试（仅临时隔离测试库与合成样本，DEC-037）。"""

import hashlib
import http.cookiejar
import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from PIL import Image

from tuji.db import SCHEMA_VERSION, Database
from tuji.errors import ValidationError
from tuji.runtime import AppRuntime
from tuji.settings import SettingsService


def _save_jpg(path: Path, color: tuple[int, int, int], size: tuple[int, int] = (160, 100)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, "JPEG", quality=85)


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _http_opener(rt: AppRuntime):
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar))
    op.open(rt.token_url, timeout=5).read()
    base = rt.url.rstrip("/")

    def call(method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            base + path,
            data=data,
            headers={"Content-Type": "application/json"} if data else {},
            method=method,
        )
        try:
            with op.open(req, timeout=60) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    return call


def test_new_settings_validation_and_corrupt_value_fallback(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    db.initialize()
    s = SettingsService(db)
    defaults = s.get_all()
    assert defaults["default_view"] == "games"
    assert defaults["startup_sync_enabled"] is True
    assert defaults["viewer_autohide_sec"] == 3
    assert defaults["backup_dir"] == "" and defaults["backup_keep_count"] == 5

    bad_cases = [
        {"default_view": "settings"},
        {"startup_sync_enabled": 1},
        {"viewer_autohide_sec": 2},
        {"viewer_autohide_sec": True},
        {"backup_keep_count": 7},
        {"backup_dir": "relative/folder"},
        {"backup_dir": r"\\nas\share\back"},
    ]
    for patch in bad_cases:
        with pytest.raises(ValidationError):
            s.update(patch)
    # 原子性：混合非法项时前面的合法项也不落库
    with pytest.raises(ValidationError):
        s.update({"theme_choice": "dark", "viewer_autohide_sec": 1})
    assert s.get_all()["theme_choice"] == "light"

    good = s.update(
        {
            "default_view": "timeline",
            "viewer_autohide_sec": 0,
            "startup_sync_enabled": False,
            "backup_keep_count": 10,
        }
    )
    assert (
        good["default_view"] == "timeline"
        and good["viewer_autohide_sec"] == 0
        and good["backup_keep_count"] == 10
    )

    # 数据库中直接塞入损坏 JSON 和类型非法值，get_all 回退该项默认而不抛错
    with db.connect() as conn:
        conn.execute("UPDATE setting SET value_json='{bad json' WHERE key='theme_choice'")
        conn.execute(
            "INSERT INTO setting(key, value_json, updated_at) VALUES('default_view', '\"unknown\"', 1) ON CONFLICT(key) DO UPDATE SET value_json='\"unknown\"'"
        )
    after = SettingsService(db).get_all()
    assert after["theme_choice"] == "light" and after["default_view"] == "games"
    assert after["viewer_autohide_sec"] == 0  # 其它合法项不受影响


def test_startup_sync_setting_controls_real_startup_scan(tmp_path: Path) -> None:
    src_dir = tmp_path / "sync_src"
    _save_jpg(src_dir / "a.jpg", (10, 20, 30))
    data_dir = tmp_path / "sync_data"
    r1 = AppRuntime(data_dir=data_dir, auto_scan=True, enable_watcher=False).start()
    r1.sources.add_source("snipaste", str(src_dir))
    r1.scanner.wait_idle(15)
    r1.stop()

    # 关闭启动自动增量同步后重启：不应调度新的 startup 扫描
    with sqlite3.connect(str(data_dir / "app.db")) as conn:
        before_last = conn.execute("SELECT last_scan_at FROM source").fetchone()[0]
        conn.execute(
            "INSERT INTO setting(key, value_json, updated_at) VALUES('startup_sync_enabled', 'false', 1) "
            "ON CONFLICT(key) DO UPDATE SET value_json='false'"
        )
        conn.commit()
    r2 = AppRuntime(data_dir=data_dir, auto_scan=True, enable_watcher=False).start()
    try:
        time.sleep(0.8)
        kinds = [t["kind"] for t in r2.tasks.list_active()] + [
            t["kind"] for t in r2.tasks.list_recent_finished()
        ]
        assert "scan_all" not in kinds and "scan_source" not in kinds
        with r2.db.connect() as conn:
            assert conn.execute("SELECT last_scan_at FROM source").fetchone()[0] == before_last
    finally:
        r2.stop()


def test_cache_limit_patch_triggers_immediate_lru_eviction(tmp_path: Path) -> None:
    rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False).start()
    try:
        thumbs_dir = rt.thumbs.thumbs_dir
        thumbs_dir.mkdir(parents=True, exist_ok=True)
        # 造两个 130MB 的稀疏文件（NTFS 稀疏占位几乎不占物理磁盘），合计 260MB > 256MB 新上限
        for i in range(2):
            fp = thumbs_dir / f"{i + 1:016x}_{int((time.time() - 120) * 1000)}_256.jpg"
            with open(fp, "wb") as f:
                f.seek(130 * 1024 * 1024 - 1)
                f.write(b"\0")
            # enforce_budget 保护近 15 秒新生成的文件，测试样本设为 2 分钟前的旧文件以参与淘汰
            old_t = time.time() - 120 - i * 10
            os.utime(fp, (old_t, old_t))
        assert rt.thumbs.cache_bytes() >= 260 * 1024 * 1024
        call = _http_opener(rt)
        st, res = call("PATCH", "/api/settings", {"cache_limit_mb": 256})
        assert st == 200 and res["data"]["cache_limit_mb"] == 256
        # 保存接口返回前已执行 enforce_budget → 立即降到 256MB 预算以下
        left = sum(p.stat().st_size for p in thumbs_dir.iterdir() if p.is_file() and p.suffix == ".jpg")
        assert left < 256 * 1024 * 1024, f"LRU not evicted immediately: {left}"
    finally:
        rt.stop()


def test_backup_rotation_custom_dir_metadata_export_and_restore(tmp_path: Path) -> None:
    rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False).start()
    try:
        src_a = tmp_path / "图库目录A"
        p_img = src_a / "我的截图_01.png"
        p_img.parent.mkdir(parents=True)
        Image.new("RGB", (200, 120), (10, 200, 50)).save(p_img, "PNG")
        orig_sha = _sha(p_img)
        s_a = rt.sources.add_source("snipaste", str(src_a))
        rt.scanner.schedule(source_id=s_a["id"], kind="manual")
        assert rt.scanner.wait_idle(20)
        rt.settings.update({"theme_choice": "dark"})
        # 设收藏 1 张
        with rt.db.connect() as conn:
            lid = int(conn.execute("SELECT id FROM file_location").fetchone()[0])
        rt.trash.preflight  # service exists
        call = _http_opener(rt)
        call("POST", f"/api/images/{lid}/favorite", {"is_favorite": True})

        # 自定义本地备份目录（写探针校验通过）并设置保留 3 份
        custom_bk = tmp_path / "自定义备份存放"
        st, r = call("PATCH", "/api/settings", {"backup_dir": str(custom_bk), "backup_keep_count": 3})
        assert st == 200 and r["data"]["backup_keep_count"] == 3
        # 不可写/相对路径在 PATCH 阶段被拒绝且不落库
        st_bad, _ = call("PATCH", "/api/settings", {"backup_dir": "not_abs_dir"})
        assert st_bad == 400 and rt.settings.get_all()["backup_dir"] == str(custom_bk)

        # 创建 4 次备份 → 自动轮换只保留 3 份 tuji_backup_*.db；用户在目录里另放的同名其它文件绝不被碰
        decoy = custom_bk / "用户自己的重要记录.db"
        decoy.write_bytes(b"do-not-touch")
        for i in range(4):
            rt.backup.create_backup("manual")
            time.sleep(0.02)
        lst = call("GET", "/api/backups")[1]["data"]
        assert len(lst["backups"]) == 3 and lst["is_default_dir"] is False
        assert decoy.is_file() and decoy.read_bytes() == b"do-not-touch"
        latest_bk_name = lst["backups"][0]["name"]

        # 元数据导出：不含原图字节字段
        st_ex, ex = call("POST", "/api/backups/export-metadata", {})
        assert st_ex == 200
        payload = json.loads(Path(ex["data"]["path"]).read_text(encoding="utf-8"))
        assert payload["settings"]["theme_choice"] == "dark"
        assert payload["sources"][0]["label"] and isinstance(payload["locations"][0]["abs_path"], str)
        assert "image_bytes" not in payload and "pixels" not in json.dumps(payload)[:200]

        # 修改备份之后的状态：改主题浅色、取消收藏、加来源 B
        rt.settings.update({"theme_choice": "light"})
        call("POST", f"/api/images/{lid}/favorite", {"is_favorite": False})
        src_b = tmp_path / "图库目录B"
        _save_jpg(src_b / "b.jpg", (200, 10, 10))
        rt.sources.add_source("snipaste", str(src_b))

        # 预览恢复显示备份时数量与版本兼容
        st_pv, pv = call("POST", "/api/backups/preview-restore", {"name": latest_bk_name})
        pd = pv["data"]
        assert st_pv == 200 and pd["compatible"] is True and pd["user_version"] == SCHEMA_VERSION
        assert pd["source_count"] == 1

        # HTTP 不带 confirmed=true 拒绝恢复
        st_nc, _ = call("POST", "/api/backups/restore", {"name": latest_bk_name, "confirmed": False})
        assert st_nc == 400

        # 正式恢复
        st_rs, rs = call("POST", "/api/backups/restore", {"name": latest_bk_name, "confirmed": True})
        assert st_rs == 200 and rs["data"]["restored"] is True
        assert Path(rs["data"]["safety_backup_path"]).is_file()
        assert rt.settings.get_all()["theme_choice"] == "dark"
        with rt.db.connect() as conn:
            assert int(conn.execute("SELECT is_favorite FROM image").fetchone()[0]) == 1
            assert int(conn.execute("SELECT COUNT(*) FROM source").fetchone()[0]) == 1
        assert _sha(p_img) == orig_sha  # 恢复绝不触碰原图文件
    finally:
        rt.stop()


def test_restore_rollback_on_post_write_failure_and_traversal_rejected(tmp_path: Path, monkeypatch) -> None:
    rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False).start()
    try:
        src = tmp_path / "rollback_src"
        _save_jpg(src / "keep.jpg", (50, 60, 70))
        s = rt.sources.add_source("snipaste", str(src))
        rt.scanner.schedule(source_id=s["id"], kind="manual")
        assert rt.scanner.wait_idle(20)
        rt.settings.update({"theme_choice": "light"})
        bk = rt.backup.create_backup("manual")
        bk_name = bk["name"]

        # 备份后把当前库改成 dark：回滚验证若恢复中途失败应回滚回 dark（恢复前状态），而不是备份里的 light
        rt.settings.update({"theme_choice": "dark"})

        import tuji.backup_service as bmod

        real_connect = sqlite3.connect
        calls = {"integrity": 0}

        class WrapConn:
            def __init__(self, inner):
                self._inner = inner

            def backup(self, target, *args, **kwargs):
                return self._inner.backup(getattr(target, "_inner", target), *args, **kwargs)

            def execute(self, sql, *args, **kwargs):
                if "PRAGMA integrity_check" in str(sql):
                    calls["integrity"] += 1
                    # 第 1 次是临时副本预检（放行），第 2 次是写回当前库后校验（注入故障）
                    if calls["integrity"] >= 2:
                        raise sqlite3.OperationalError("injected post-restore verification fault")
                return self._inner.execute(sql, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def __setattr__(self, name, value):
                if name == "_inner":
                    object.__setattr__(self, name, value)
                else:
                    setattr(self._inner, name, value)

        def fake_connect(*args, **kwargs):
            c = real_connect(*args, **kwargs)
            # 只包装非只读模式连接（避免影响无关只读查询计数）
            return c if "mode=ro" in str(args[0]) else WrapConn(c)

        monkeypatch.setattr(bmod.sqlite3, "connect", fake_connect)
        with pytest.raises(Exception) as ei:
            rt.backup.restore_backup(bk_name)
        assert getattr(ei.value, "code", "") == "RESTORE_FAILED_ROLLED_BACK", str(ei)
        # 回滚后当前库仍是恢复前的 dark
        assert rt.settings.get_all()["theme_choice"] == "dark"
        # 且 safety 备份目录里生成了本次安全备份文件
        assert len(list((Path(rt.backup.effective_backup_dir()) / "safety").glob("tuji_safety_*.db"))) >= 1

        # 路径穿越文件名拒绝
        for bad_name in ("../app.db", "..\\app.db", "sub/x.db"):
            with pytest.raises(ValidationError):
                rt.backup.preview_restore(bad_name)

        # 损坏非数据库文件与过高 user_version 拒绝恢复
        bk_dir = Path(rt.backup.effective_backup_dir())
        (bk_dir / "broken.db").write_bytes(b"not a sqlite database at all")
        pv_bad = rt.backup.preview_restore("broken.db")
        assert pv_bad["compatible"] is False
        monkeypatch.undo()
        # 构造 version=99 的 SQLite 库
        high = bk_dir / "tuji_backup_20990101_000000_dead.db"
        c = sqlite3.connect(str(high))
        c.execute("CREATE TABLE x(id INTEGER)")
        c.execute("PRAGMA user_version = 99")
        c.commit()
        c.close()
        pv_high = rt.backup.preview_restore(high.name)
        assert pv_high["compatible"] is False and any("高于" in x for x in pv_high["issues"])
        assert _sha(src / "keep.jpg")  # 原图仍在
    finally:
        rt.stop()


def test_rebuild_thumbs_task_and_about_diagnostics(tmp_path: Path) -> None:
    rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False).start()
    try:
        src = tmp_path / "thumbs_src"
        hashes = []
        for i in range(4):
            p = src / f"t_{i}.jpg"
            _save_jpg(p, (20 * i, 40, 90))
            hashes.append(_sha(p))
        s = rt.sources.add_source("snipaste", str(src))
        rt.scanner.schedule(source_id=s["id"], kind="manual")
        assert rt.scanner.wait_idle(20)

        call = _http_opener(rt)
        st, rb = call("POST", "/api/cache/rebuild-thumbs", {})
        assert st == 200
        tid = rb["data"]["task_id"]
        for _ in range(100):
            _, td = call("GET", f"/api/tasks/{tid}")
            if td["data"]["state"] in {"done", "cancelled", "failed"}:
                assert td["data"]["state"] == "done", td
                break
            time.sleep(0.05)
        else:
            raise AssertionError("rebuild task timeout")
        # 全部 4 张 256 缩略图已重建且原图字节未动
        assert (
            rt.thumbs.find_thumb(str(src / "t_0.jpg"), (src / "t_0.jpg").stat().st_mtime_ns, 256) is not None
        )
        assert [_sha(src / f"t_{i}.jpg") for i in range(4)] == hashes

        _, ab = call("GET", "/api/about")
        assert ab["data"]["app_name"].startswith("图迹") and len(ab["data"]["prod_packages"]) >= 4
        assert all(p["version"] and p["license"] for p in ab["data"]["prod_packages"])
        assert ab["data"]["schema_version"] == SCHEMA_VERSION

        _, dg = call("GET", "/api/diagnostics")
        assert dg["data"]["paths_masked"]["data_dir"] == "<DATA_DIR>"
        _usr = os.environ.get("USERNAME", "")
        assert not _usr or _usr not in json.dumps(dg["data"], ensure_ascii=False)
        st_de, de = call("POST", "/api/diagnostics/export", {})
        assert st_de == 200 and Path(de["data"]["path"]).is_file()
        _ = s
    finally:
        rt.stop()
