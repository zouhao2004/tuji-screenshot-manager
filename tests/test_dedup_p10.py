"""P10 完全重复整理、空间统计、失效位置与预览重关联测试（全部使用临时合成样本）。"""

import hashlib
import http.cookiejar
import json
import os
import shutil
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from tuji.db import SCHEMA_VERSION, Database
from tuji.runtime import AppRuntime
from tuji.sources import norm_abs
from tuji.trash_guard import ShellRecycleBinReader


@pytest.fixture()
def purge_recycle_entries_for():
    """登记临时目录前缀；测试结束仅清理原始路径位于这些前缀下的回收站条目（绝不动用户其它回收站项）。"""
    roots: list[str] = []

    def register(root_dir: Path) -> None:
        roots.append(os.path.normcase(os.path.normpath(str(root_dir.resolve()))))

    yield register

    rb = ShellRecycleBinReader()
    root_rb = os.path.normcase(os.path.normpath(rb._recycle_root()))
    removed = 0
    for sub in os.listdir(root_rb):
        sp = os.path.join(root_rb, sub)
        try:
            names = os.listdir(sp)
        except OSError:
            continue
        for n in names:
            if not n.startswith("$R"):
                continue
            rp = os.path.join(sp, n)
            ip = os.path.join(sp, "$I" + n[2:])
            try:
                orig = rb._parse_i_original_path(rp)
            except Exception:
                orig = None
            if not orig:
                continue
            on = os.path.normcase(os.path.normpath(orig))
            for rr in roots:
                if on.startswith(rr + os.sep) and os.path.normcase(os.path.normpath(rp)).startswith(
                    root_rb + os.sep
                ):
                    try:
                        os.remove(rp)  # 仅清理本测试专用合成样本的回收站残留数据文件
                        if os.path.exists(ip):
                            os.remove(ip)
                        removed += 1
                    except OSError:
                        pass
                    break
    print(f"P10 recycle test residues cleaned: {removed}")


def _save_png(path: Path, size: tuple[int, int], color: tuple[int, int, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, "PNG")


def _sha_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _add_and_scan(rt: AppRuntime, src_dir: Path, kind: str = "snipaste") -> dict[str, Any]:
    s = rt.sources.add_source(kind, str(src_dir))
    rt.scanner.schedule(source_id=s["id"], kind="manual")
    assert rt.scanner.wait_idle(20)
    return s


def _run_dedup_wait(rt: AppRuntime, timeout: float = 30.0) -> dict[str, Any]:
    info = rt.dedup.start_scan()
    tid = info["task_id"]
    t0 = time.time()
    while time.time() - t0 < timeout:
        t = rt.tasks.get(tid)
        if t["state"] in {"done", "cancelled", "failed"}:
            assert t["state"] == "done", f"dedup task not done: {t}"
            return rt.dedup.get_report()
        time.sleep(0.05)
    raise AssertionError("dedup scan timeout")


def _loc_id(rt: AppRuntime, path: Path) -> int:
    with rt.db.connect() as conn:
        r = conn.execute("SELECT id FROM file_location WHERE abs_path=?", (str(path),)).fetchone()
    assert r is not None, f"location not indexed: {path}"
    return int(r["id"])


@pytest.fixture()
def rt(tmp_path: Path):
    r = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False).start()
    yield r
    r.stop()


def test_v3_to_v4_migration_backs_up_and_preserves_rows(tmp_path: Path) -> None:
    db_file = tmp_path / "mig_v3.db"
    db = Database(db_file)
    db.initialize()
    # 回退构造一个 v3 形态库（无 location_hash 表、user_version=3）
    with sqlite3.connect(str(db_file)) as conn:
        conn.execute("DROP TABLE IF EXISTS location_hash")
        conn.execute("PRAGMA user_version = 3")
        conn.execute(
            "INSERT INTO source(kind, root_path, label, enabled, watch_enabled, status, created_at) "
            "VALUES('snipaste', ?, '旧库来源', 1, 1, 'ok', 1)",
            (str(tmp_path / "old_src"),),
        )
        conn.commit()

    db2 = Database(db_file)
    db2.initialize()
    assert SCHEMA_VERSION == 4
    assert db_file.with_name("mig_v3.db.bak_v3").is_file()
    with db2.connect() as conn:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 4
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "location_hash" in tables
        s = conn.execute("SELECT label FROM source WHERE label='旧库来源'").fetchone()
        assert s is not None
        # 外键 ON DELETE CASCADE 生效：删除 file_location 自动清理对应 location_hash
        im = conn.execute(
            "INSERT INTO image(width, height, sort_time, status, first_seen_at, updated_at) VALUES(10,10,1,'active',1,1)"
        )
        fl = conn.execute(
            "INSERT INTO file_location(image_id, source_id, abs_path, file_size, mtime_ns) "
            "SELECT ?, id, '/tmp/nonexist_p10', 10, 1 FROM source LIMIT 1",
            (im.lastrowid,),
        )
        conn.execute(
            "INSERT INTO location_hash(location_id, sha256, file_size, mtime_ns, updated_at) VALUES(?,?,10,1,1)",
            (fl.lastrowid, "a" * 64),
        )
        lid = fl.lastrowid
    with db2.connect() as conn:
        conn.execute("DELETE FROM file_location WHERE id=?", (lid,))
        left = conn.execute("SELECT COUNT(*) AS n FROM location_hash WHERE location_id=?", (lid,)).fetchone()
        assert int(left["n"]) == 0


def test_dedup_groups_independent_copies_hardlinks_aliases_and_cache_invalidation(
    rt: AppRuntime, tmp_path: Path
) -> None:
    src = tmp_path / "src"
    src.mkdir()
    # X 内容：3 个物理文件副本（其中 orig_A 另有一个硬链接路径 alias_A）→ 4 个索引位置、3 个物理簇
    p_orig = src / "orig_A.png"
    _save_png(p_orig, (320, 200), (10, 160, 40))
    p_copy_b = src / "copy_B.png"
    shutil.copyfile(p_orig, p_copy_b)
    p_copy_c = src / "copy_C.png"
    shutil.copyfile(p_orig, p_copy_c)
    p_alias = src / "alias_of_A_hardlink.png"
    os.link(p_orig, p_alias)

    # 同一张图的“重新导出不同字节”版本：不应与 X 归为完全重复
    p_diff = src / "reencode_diff.png"
    _save_png(p_diff, (320, 200), (12, 160, 41))
    # 纯硬链接别名对（内容 Y 唯一，仅 1 个物理文件）
    p_h1 = src / "hl_only_main.png"
    _save_png(p_h1, (100, 80), (200, 10, 10))
    p_h2 = src / "hl_only_link.png"
    os.link(p_h1, p_h2)

    _add_and_scan(rt, src)
    rep1 = _run_dedup_wait(rt)
    assert rep1["has_result"] and rep1["group_count"] == 1
    assert rep1["alias_group_count"] == 1
    g = rep1["groups"][0]
    assert g["member_count"] == 4 and g["cluster_count"] == 3
    # 硬链接簇包含 orig_A 与 alias_of_A，但物理副本簇数为 3，估算收益 = (3-1)*size，绝不多算硬链接
    size_x = p_orig.stat().st_size
    assert g["file_size"] == size_x
    assert g["est_reclaimable_bytes"] == (3 - 1) * size_x
    assert g["logical_bytes"] == 4 * size_x and g["physical_bytes"] == 3 * size_x
    assert "同一物理文件" in g["note"] or "硬链接" in g["note"]
    assert {m["location_id"] for m in rep1["alias_groups"][0]["members"]} == {
        _loc_id(rt, p_h1),
        _loc_id(rt, p_h2),
    }

    # 第二次扫描走哈希缓存（size/mtime 未变），不重复算哈希
    rep2 = _run_dedup_wait(rt)
    assert rep2["hash_cache_hits"] >= 4 and rep2["hashed_files"] == 0

    # 外部修改 copy_B：报告实时标记过期（失效重算提示）
    time.sleep(0.02)
    _save_png(p_copy_b, (500, 300), (1, 2, 3))
    os.utime(p_copy_b, ns=(time.time_ns(), time.time_ns()))
    stale_rep = rt.dedup.get_report()
    assert _loc_id(rt, p_copy_b) in stale_rep["stale_location_ids"]
    assert g["group_key"] in stale_rep["stale_group_keys"]

    # 重扫后 copy_B 不再属于重复组
    rep3 = _run_dedup_wait(rt)
    all_member_locs = {m["location_id"] for gr in rep3["groups"] for m in gr["members"]}
    assert _loc_id(rt, p_copy_b) not in all_member_locs


def test_byte_verification_blocks_forged_or_colliding_hash_cache(rt: AppRuntime, tmp_path: Path) -> None:
    src = tmp_path / "forge_src"
    src.mkdir()
    # 手工构造两张字节长度完全相同但像素内容不同的 PNG（用固定尺寸无压缩差异难保证，直接补齐到相同长度）
    p1 = src / "f1.png"
    p2 = src / "f2.png"
    Image.new("RGB", (80, 60), (10, 20, 30)).save(p1, "PNG", compress_level=0)
    Image.new("RGB", (80, 60), (200, 120, 40)).save(p2, "PNG", compress_level=0)
    b1, b2 = p1.read_bytes(), p2.read_bytes()
    n = max(len(b1), len(b2))
    p1.write_bytes(b1.ljust(n, b"\x00"))  # PNG 允许尾部填充字节，解码不受影响
    p2.write_bytes(b2.ljust(n, b"\x00"))
    assert p1.read_bytes() != p2.read_bytes() and p1.stat().st_size == p2.stat().st_size

    _add_and_scan(rt, src)
    fake_sha = "0" * 64
    with rt.db.connect() as conn:
        for row in conn.execute("SELECT id, file_size, mtime_ns FROM file_location").fetchall():
            conn.execute(
                "INSERT INTO location_hash(location_id, sha256, file_size, mtime_ns, updated_at) VALUES(?,?,?,?,1)",
                (row["id"], fake_sha, row["file_size"], row["mtime_ns"]),
            )
    rep = _run_dedup_wait(rt)
    assert rep["group_count"] == 0  # 逐字节核对拦截了相同假哈希的两张不同图


def test_scan_cancel_preserves_previous_complete_report(rt: AppRuntime, tmp_path: Path, monkeypatch) -> None:
    src = tmp_path / "cancel_src"
    src.mkdir()
    p1 = src / "c1.png"
    _save_png(p1, (64, 48), (5, 5, 5))
    for i in range(2, 6):
        shutil.copyfile(p1, src / f"c{i}.png")
    _add_and_scan(rt, src)
    rep_first = _run_dedup_wait(rt)
    assert rep_first["has_result"] and rep_first["group_count"] == 1
    hashes_before = _sha_file(p1)

    import tuji.dedup as dedup_mod

    real_sha = dedup_mod._sha256_file

    # 新增一对全新尺寸副本使第二次扫描必定产生缓存未命中，从而真实进入哈希回调后取消
    p_new1 = src / "new_size_dup_1.png"
    _save_png(p_new1, (777, 333), (99, 88, 77))
    shutil.copyfile(p_new1, src / "new_size_dup_2.png")
    rt.scanner.schedule(source_id=None, kind="manual")
    assert rt.scanner.wait_idle(20)

    def cancel_after_one(path: str, is_cancelled: Any = None) -> Any:
        out = real_sha(path, is_cancelled)
        # 找到当前活动 dedup 任务并请求取消
        for t in rt.tasks.list_active():
            if t["kind"] == "dedup":
                rt.tasks.request_cancel(t["task_id"])
        return out

    monkeypatch.setattr(dedup_mod, "_sha256_file", cancel_after_one)
    info = rt.dedup.start_scan()
    tid = info["task_id"]
    t0 = time.time()
    while time.time() - t0 < 15:
        t = rt.tasks.get(tid)
        if t["state"] in {"done", "cancelled", "failed"}:
            break
        time.sleep(0.02)
    assert rt.tasks.get(tid)["state"] == "cancelled"
    rep_after = rt.dedup.get_report()
    assert rep_after["generated_at"] == rep_first["generated_at"]
    assert rep_after["cancelled"] is False
    assert _sha_file(p1) == hashes_before  # 取消绝不影响任何磁盘原图


def test_batch_recycle_preflight_confirm_partial_failure_and_keep_protection(
    rt: AppRuntime, tmp_path: Path, purge_recycle_entries_for
) -> None:
    src = tmp_path / "batch_recycle_samples"
    src.mkdir()
    purge_recycle_entries_for(src)
    p_keep = src / "00_keep_original.png"
    _save_png(p_keep, (360, 200), (40, 90, 210))
    copies = [src / f"{i:02d}_copy.png" for i in range(1, 6)]  # 5 个独立副本
    for c in copies:
        shutil.copyfile(p_keep, c)
    p_hlink = src / "99_hardlink_to_keep.png"
    os.link(p_keep, p_hlink)
    keep_sha = _sha_file(p_keep)
    _add_and_scan(rt, src)

    loc_keep = _loc_id(rt, p_keep)
    loc_c1 = _loc_id(rt, copies[0])
    loc_c2 = _loc_id(rt, copies[1])
    loc_c3 = _loc_id(rt, copies[2])
    loc_hl = _loc_id(rt, p_hlink)

    # 保留项被放进删除列表 → 直接 400 拒绝
    with pytest.raises(Exception) as ei:
        rt.dedup.preflight_batch(
            [{"group_key": "g1", "keep_location_id": loc_keep, "delete_location_ids": [loc_keep]}]
        )
    assert getattr(ei.value, "code", "") == "KEEP_IN_DELETE_LIST"

    # 预检：c1 通过，硬链接别名被跳过（与保留项同一物理文件）
    pf1 = rt.dedup.preflight_batch(
        [
            {
                "group_key": "g1",
                "keep_location_id": loc_keep,
                "delete_location_ids": [loc_c1, loc_hl],
            }
        ]
    )
    assert pf1["ready_count"] == 1 and pf1["skipped_count"] == 1
    assert pf1["skipped"][0]["location_id"] == loc_hl and "同一物理文件" in pf1["skipped"][0]["reason"]
    assert os.path.isfile(p_hlink)  # 预检不动任何文件

    with pytest.raises(Exception):
        rt.dedup.confirm_batch(
            [
                {
                    "location_id": loc_c1,
                    "keep_location_id": loc_keep,
                    "delete_token": pf1["ready"][0]["delete_token"],
                }
            ],
            False,
        )
    assert copies[0].is_file()

    # 正常单张确认：真实移入系统回收站（可还原），保留项与硬链接原样保留
    res1 = rt.dedup.confirm_batch(
        [
            {
                "location_id": loc_c1,
                "keep_location_id": loc_keep,
                "delete_token": pf1["ready"][0]["delete_token"],
            }
        ],
        True,
    )
    assert res1["success_count"] == 1 and res1["fail_count"] == 0
    assert not copies[0].exists() and _sha_file(p_keep) == keep_sha and p_hlink.is_file()

    # 部分失败隔离：c2 正常删除，c3 在预检后外部修改导致 token 快照不符被拒删，但保留在磁盘原位置
    pf2 = rt.dedup.preflight_batch(
        [{"group_key": "g1", "keep_location_id": loc_keep, "delete_location_ids": [loc_c2, loc_c3]}]
    )
    assert pf2["ready_count"] == 2
    tokens2 = {x["location_id"]: x["delete_token"] for x in pf2["ready"]}
    with open(copies[2], "ab") as f:
        f.write(b"external-change-after-preflight")
    res2 = rt.dedup.confirm_batch(
        [
            {"location_id": loc_c2, "keep_location_id": loc_keep, "delete_token": tokens2[loc_c2]},
            {"location_id": loc_c3, "keep_location_id": loc_keep, "delete_token": tokens2[loc_c3]},
        ],
        True,
    )
    assert res2["success_count"] == 1 and res2["fail_count"] == 1
    assert not copies[1].exists()
    assert copies[2].exists()  # 校验失败的那张原图完好留在原位

    # 确认前保留项消失保护：预检 c4 后临时把 keep 移开 → confirm 整项跳过且不删 c4，随后恢复 keep
    c4 = copies[3]
    loc_c4 = _loc_id(rt, c4)
    pf3 = rt.dedup.preflight_batch(
        [{"group_key": "g1", "keep_location_id": loc_keep, "delete_location_ids": [loc_c4]}]
    )
    assert pf3["ready_count"] == 1
    tok3 = pf3["ready"][0]["delete_token"]
    bak_keep = tmp_path / "keep_temp_aside.png"
    os.replace(p_keep, bak_keep)
    try:
        res3 = rt.dedup.confirm_batch(
            [{"location_id": loc_c4, "keep_location_id": loc_keep, "delete_token": tok3}], True
        )
    finally:
        os.replace(bak_keep, p_keep)
    assert res3["success_count"] == 0 and res3["fail_count"] == 1
    assert res3["results"][0]["code"] == "KEEP_FILE_MISSING"
    assert c4.exists() and _sha_file(p_keep) == keep_sha


def test_missing_vs_offline_and_relink_preview_confirm_conflict_and_metadata(
    rt: AppRuntime, tmp_path: Path
) -> None:
    src_a = tmp_path / "src_online"
    src_off = tmp_path / "src_offline"
    src_a.mkdir()
    src_off.mkdir()
    p_orig = src_a / "原始截图_保留收藏.png"
    _save_png(p_orig, (400, 240), (15, 140, 200))
    # 冲突对照副本：与 p_orig 字节相同，并且在移动前就已作为另一条位置索引入库
    p_conflicted = src_a / "另一索引位置_同内容.png"
    shutil.copyfile(p_orig, p_conflicted)
    p_off_file = src_off / "离线盘里的图.png"
    _save_png(p_off_file, (200, 120), (120, 30, 30))
    src_a_rec = _add_and_scan(rt, src_a)
    _add_and_scan(rt, src_off)
    # 先把原图哈希算进 location_hash 供精确重关联使用
    _run_dedup_wait(rt)

    loc_orig = _loc_id(rt, p_orig)
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar))
    op.open(rt.token_url, timeout=5).read()
    base = rt.url.rstrip("/")

    def call(method: str, path: str, body: dict | None = None, raw: bool = False):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            base + path,
            data=data,
            headers={"Content-Type": "application/json"} if data else {},
            method=method,
        )
        try:
            with op.open(req, timeout=30) as r:
                b = r.read()
                return r.status, (b if raw else json.loads(b.decode())), r.headers
        except urllib.error.HTTPError as e:
            b = e.read()
            return e.code, (b if raw else json.loads(b.decode())), e.headers

    st, fav_res, _ = call("POST", f"/api/images/{loc_orig}/favorite", {"is_favorite": True})
    assert st == 200 and fav_res["data"]["is_favorite"] is True

    # 模拟离线来源：整个目录被外部临时改名（磁盘根不存在）
    src_off_moved = tmp_path / "src_offline_drive_unplugged"
    os.replace(src_off, src_off_moved)
    # 模拟在线来源中的单文件被外部移动并改名到子目录（新位置未入库）
    new_sub = src_a / "外部整理子目录"
    new_sub.mkdir()
    p_moved = new_sub / "改名后的新文件名.png"
    shutil.move(str(p_orig), str(p_moved))

    st, missing, _ = call("GET", "/api/maintenance/missing")
    assert st == 200
    md = missing["data"]
    assert md["offline_source_count"] == 1 and md["offline_sources"][0]["source_id"] != src_a_rec["id"]
    assert os.path.normcase(md["offline_sources"][0]["root_path"]) == os.path.normcase(str(src_off))
    miss_ids = {x["location_id"] for x in md["missing_locations"]}
    assert loc_orig in miss_ids
    # 离线来源里的图绝不被列入“文件缺失”
    with rt.db.connect() as conn:
        off_loc = int(
            conn.execute("SELECT id FROM file_location WHERE abs_path=?", (str(p_off_file),)).fetchone()[0]
        )
    assert off_loc not in miss_ids

    st, prev, _ = call("POST", "/api/maintenance/relink/preview", {"location_id": loc_orig})
    assert st == 200
    pd = prev["data"]
    assert pd["can_relink"] and pd["expected_sha256_available"] is True
    cands = pd["candidates"]
    new_path_norm = norm_abs(str(p_moved))
    conf_path_norm = norm_abs(str(p_conflicted))
    ok_cand = next((c for c in cands if norm_abs(c["abs_path"]) == new_path_norm), None)
    cf_cand = next((c for c in cands if norm_abs(c["abs_path"]) == conf_path_norm), None)
    assert ok_cand is not None and not ok_cand["conflict"] and ok_cand["match_basis"] == "sha256"
    assert cf_cand is not None and cf_cand["conflict"]  # 已被另一条 file_location 索引，标冲突不可确认

    # 候选缩略图流接口（受 token 保护 + 来源根校验）
    st_t, thumb_bytes, _ = call("GET", ok_cand["thumb_url"], raw=True)
    assert st_t == 200 and len(thumb_bytes) > 100

    # 冲突候选确认 → 409 拒绝且索引路径不变
    st_cf, cf_res, _ = call(
        "POST",
        "/api/maintenance/relink/confirm",
        {"location_id": loc_orig, "candidate_token": cf_cand["candidate_token"]},
    )
    assert st_cf == 409 and cf_res["error"]["code"] == "RELINK_TARGET_CONFLICT"

    # 正常候选确认 → 更新原 location 行路径，image_id/收藏保留，磁盘文件位置不被软件移动
    moved_sha_before = _sha_file(p_moved)
    st_ok, ok_res, _ = call(
        "POST",
        "/api/maintenance/relink/confirm",
        {"location_id": loc_orig, "candidate_token": ok_cand["candidate_token"]},
    )
    assert st_ok == 200 and ok_res["data"]["relinked"] is True
    assert ok_res["data"]["location_id"] == loc_orig
    with rt.db.connect() as conn:
        r = conn.execute(
            "SELECT fl.abs_path, fl.online, fl.image_id, im.is_favorite FROM file_location fl "
            "JOIN image im ON im.id=fl.image_id WHERE fl.id=?",
            (loc_orig,),
        ).fetchone()
        assert r is not None
        assert os.path.normcase(r["abs_path"]) == os.path.normcase(new_path_norm)
        assert int(r["online"]) == 1 and int(r["is_favorite"]) == 1
    assert p_moved.exists() and _sha_file(p_moved) == moved_sha_before  # 软件没有移动或改写原图

    # 空间统计 HTTP 接口字段与容量汇总校验
    st_s, sp, _ = call("GET", "/api/maintenance/stats")
    assert st_s == 200
    sd = sp["data"]
    assert sd["logical_total_bytes"] > 0 and sd["physical_total_bytes"] > 0
    assert sd["cache_bytes"] >= 0 and sd["db_file_bytes"] > 0
    assert sum(s["file_count"] for s in sd["sources"]) == sd["logical_location_count"]
    assert len(sd["largest_files"]) >= 1 and "thumb_url" in sd["largest_files"][0]

    # 恢复离线来源目录，避免临时目录清理异常（沙箱内保持目录存在）
    os.replace(src_off_moved, src_off)


def test_relink_size_dims_heuristic_when_no_cached_hash(rt: AppRuntime, tmp_path: Path) -> None:
    src = tmp_path / "heur_src"
    src.mkdir()
    p_old = src / "原名_无哈希缓存.png"
    _save_png(p_old, (640, 360), (33, 144, 220))
    s = _add_and_scan(rt, src)
    lid = _loc_id(rt, p_old)
    # 确保没有任何缓存哈希，并改尺寸无关的文件内容一致（无缓存时走启发式）
    with rt.db.connect() as conn:
        conn.execute("DELETE FROM location_hash WHERE location_id=?", (lid,))
        conn.execute(
            "UPDATE image SET is_favorite=1 WHERE id=(SELECT image_id FROM file_location WHERE id=?)", (lid,)
        )

    sub = src / "另一个子目录"
    sub.mkdir()
    p_new = sub / "新名字完全不同.png"
    shutil.move(str(p_old), str(p_new))

    prev = rt.dedup.preview_relink(lid)
    assert prev["can_relink"] and prev["expected_sha256_available"] is False
    cands = prev["candidates"]
    assert any(
        os.path.normcase(c["abs_path"]) == os.path.normcase(str(p_new)) and c["match_basis"] == "size+dims"
        for c in cands
    )
    chosen = next(c for c in cands if os.path.normcase(c["abs_path"]) == os.path.normcase(str(p_new)))
    res = rt.dedup.confirm_relink(lid, chosen["candidate_token"])
    assert res["relinked"] and res["location_id"] == lid
    assert p_new.is_file()
    _ = s
