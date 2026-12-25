"""P10 冻结包 Tuji.exe 冒烟：v3→v4 迁移、完全重复、批量回收站与重关联（DEC-035）。

安全边界：仅使用系统临时目录内的合成 PNG；只对 1 张专用副本做入回收站测试，随后用 Windows Shell「还原」
恢复原字节，确认回收站中属于本临时根的测试残留为 0；绝不触碰用户原有回收站项目或真实图库。
"""

import http.cookiejar
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
EXE = ROOT / "build" / "dist" / "Tuji" / "Tuji.exe"
EVID = ROOT / "docs" / "05-测试验收" / "evidence"


def main() -> int:
    import sys

    sys.path.insert(0, str(ROOT / "src"))
    from tuji.db import Database
    from tuji.trash_guard import ShellRecycleBinReader

    if not EXE.is_file():
        raise RuntimeError(f"未找到打包产物：{EXE}，请先执行 scripts/build.py")

    tmp = Path(tempfile.mkdtemp(prefix="tuji_pkg_p10_"))
    samples = tmp / "pkg_p10_samples"
    samples.mkdir(parents=True)
    p_keep = samples / "保留原图_keep.png"
    Image.new("RGB", (400, 200), (25, 140, 75)).save(p_keep, "PNG")
    t_keep = time.time() - 1000
    os.utime(p_keep, (t_keep, t_keep))
    p_del = samples / "待删独立副本_del.png"
    shutil.copyfile(p_keep, p_del)
    p_extra = samples / "另一独立副本_keep2.png"
    shutil.copyfile(p_keep, p_extra)
    p_hl = samples / "硬链接别名_hl.png"
    os.link(p_keep, p_hl)
    p_move = samples / "移动前原名.png"
    Image.new("RGB", (333, 167), (180, 30, 110)).save(p_move, "PNG")
    move_orig_bytes = p_move.read_bytes()
    keep_orig_bytes = p_keep.read_bytes()

    # 预先用宿主 Python 建 v3 形态数据库（无 location_hash 表），验证冻结包启动时自动迁移到 v4
    data_dir = tmp / "pkg_data"
    data_dir.mkdir()
    db_file = data_dir / "app.db"
    db = Database(db_file)
    db.initialize()
    import sqlite3

    with sqlite3.connect(str(db_file)) as conn:
        conn.execute("DROP TABLE IF EXISTS location_hash")
        conn.execute("PRAGMA user_version = 3")
        conn.execute(
            "INSERT INTO source(kind, root_path, label, enabled, watch_enabled, status, created_at) "
            "VALUES('snipaste', ?, '打包前已有来源', 1, 1, 'ok', 1)",
            (str(samples),),
        )
        conn.commit()

    proc = subprocess.Popen(
        [str(EXE), "--no-window", "--port", "0", "--data-dir", str(data_dir)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    checks: dict[str, bool] = {}
    timing: dict[str, float] = {}
    try:
        sf = None
        t0 = time.time()
        while time.time() - t0 < 25:
            found = list(data_dir.rglob("server.json"))
            if found:
                sf = json.loads(found[0].read_text(encoding="utf-8"))
                break
            time.sleep(0.25)
        assert sf, "server.json not found"

        jar = http.cookiejar.CookieJar()
        op = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar)
        )
        op.open(sf["token_url"], timeout=10).read()
        base = sf["url"].rstrip("/")

        def call(
            method: str, path: str, body: dict | None = None, extra_h: dict | None = None, timeout: int = 60
        ):
            data = json.dumps(body).encode() if body is not None else None
            h = {"Content-Type": "application/json"} if data else {}
            if extra_h:
                h.update(extra_h)
            req = urllib.request.Request(base + path, data=data, headers=h, method=method)
            try:
                with op.open(req, timeout=timeout) as r:
                    b = r.read()
                    return r.status, (json.loads(b.decode()) if b else {})
            except urllib.error.HTTPError as e:
                b = e.read()
                return e.code, json.loads(b.decode())

        checks["frozen_v3_to_v4_backup_created"] = (db_file.with_name("app.db.bak_v3")).is_file()
        st_src, src_list = call("GET", "/api/sources")
        checks["frozen_migration_preserved_existing_source"] = st_src == 200 and any(
            s["label"] == "打包前已有来源" for s in src_list["data"]["sources"]
        )

        # 触发扫描补齐索引（来源表里 root_path 是 samples；先按 location 更新再走扫描入库）
        call("POST", "/api/scan", {})
        deadline = time.time() + 30
        items: list[dict] = []
        while time.time() < deadline:
            _, lst = call("GET", "/api/images?limit=50")
            items = lst["data"]["items"]
            # 5 个物理路径全部入库（keep, del, extra, hl, move）+ keep/hl 各 1 条共 5 个文件路径
            if len(items) >= 5:
                break
            time.sleep(0.4)
        checks["frozen_indexed_sample_paths"] = len(items) >= 5

        t0 = time.perf_counter()
        st_s, sinfo = call("POST", "/api/dedup/scan", {})
        tid = sinfo["data"]["task_id"]
        last_td = {}
        t_wall_start = time.time()
        while time.time() - t_wall_start < 30:
            _, last_td = call("GET", f"/api/tasks/{tid}")
            td = last_td
            if td["data"]["state"] in {"done", "cancelled", "failed"}:
                assert td["data"]["state"] == "done", f"dedup failed: {td}"
                break
            time.sleep(0.15)
        if last_td.get("data", {}).get("state") != "done":
            print("DEDUP TASK NOT DONE:", json.dumps(last_td, ensure_ascii=False))
            for lg in list(data_dir.rglob("*.log"))[:3]:
                try:
                    print("LOG", lg.name, lg.read_text(encoding="utf-8", errors="replace")[-2500:])
                except Exception as ex:
                    print("read log err", ex)
            raise SystemExit(2)
        timing["dedup_scan_seconds"] = round(time.perf_counter() - t0, 3)
        _, rep = call("GET", "/api/dedup/report")
        groups = rep["data"]["groups"]
        checks["frozen_dedup_found_exact_group_and_clusters"] = (
            rep["data"]["group_count"] == 1
            and groups[0]["cluster_count"] == 3
            and groups[0]["member_count"] == 4
        )

        # 取 location_id：keep 与 del 与 hardlink
        _, lst = call("GET", "/api/images?limit=50")
        by_title = {it["title"]: it for it in lst["data"]["items"]}
        loc_keep = by_title["保留原图_keep.png"]["location_id"]
        loc_del = by_title["待删独立副本_del.png"]["location_id"]
        loc_hl = by_title["硬链接别名_hl.png"]["location_id"]
        gkey = groups[0]["group_key"]

        pf_body = {
            "selections": [
                {
                    "group_key": gkey,
                    "keep_location_id": loc_keep,
                    "delete_location_ids": [loc_del, loc_hl],
                }
            ]
        }
        t0 = time.perf_counter()
        st_pf, pf = call("POST", "/api/dedup/preflight", pf_body)
        timing["batch_preflight_seconds"] = round(time.perf_counter() - t0, 3)
        pd = pf["data"]
        checks["frozen_batch_preflight_readies_copy_and_skips_hardlink"] = (
            st_pf == 200
            and pd["ready_count"] == 1
            and pd["skipped_count"] == 1
            and pd["ready"][0]["location_id"] == loc_del
        )

        t0 = time.perf_counter()
        st_ex, ex = call(
            "POST",
            "/api/dedup/confirm",
            {
                "confirmed": True,
                "items": [
                    {
                        "location_id": x["location_id"],
                        "keep_location_id": x["keep_location_id"],
                        "delete_token": x["delete_token"],
                    }
                    for x in pd["ready"]
                ],
            },
        )
        timing["batch_confirm_seconds"] = round(time.perf_counter() - t0, 3)
        checks["frozen_batch_confirm_moved_only_target_to_recycle"] = (
            st_ex == 200
            and ex["data"]["success_count"] == 1
            and ex["data"]["fail_count"] == 0
            and not p_del.exists()
            and p_keep.exists()
            and p_hl.exists()
            and p_extra.exists()
        )

        # 宿主 Shell COM 核验回收站并「还原」
        import pythoncom
        import win32com.client

        restored = False
        target_r = None
        rb = ShellRecycleBinReader()
        for sub in os.listdir(rb._recycle_root()):
            sp = os.path.join(rb._recycle_root(), sub)
            try:
                names = os.listdir(sp)
            except OSError:
                continue
            for n in names:
                if n.startswith("$R"):
                    try:
                        orig = rb._parse_i_original_path(os.path.join(sp, n))
                    except Exception:
                        orig = None
                    if orig and os.path.normcase(orig) == os.path.normcase(str(p_del)):
                        target_r = os.path.normcase(os.path.normpath(os.path.join(sp, n)))
                        break
            if target_r:
                break
        pythoncom.CoInitialize()
        try:
            shell = win32com.client.Dispatch("Shell.Application")
            ns = shell.Namespace(0xA)
            for it in ns.Items():
                try:
                    if target_r and os.path.normcase(os.path.normpath(str(it.Path))) == target_r:
                        for v in it.Verbs():
                            if "还原" in str(v.Name) or "Restore" in str(v.Name):
                                v.DoIt()
                                restored = True
                                break
                        break
                except Exception:
                    continue
        finally:
            pythoncom.CoUninitialize()
        for _ in range(30):
            if p_del.exists():
                break
            time.sleep(0.2)
        checks["shell_restore_packaged_deleted_copy_bytes_match"] = (
            restored and p_del.exists() and p_del.read_bytes() == keep_orig_bytes
        )

        # 空间统计与失效重关联（冻结包内）
        _, sp = call("GET", "/api/maintenance/stats")
        checks["frozen_space_stats_api_ok"] = (
            sp["data"]["logical_total_bytes"] > 0 and sp["data"]["physical_total_bytes"] > 0
        )

        loc_move = by_title["移动前原名.png"]["location_id"]
        moved_dir = samples / "外部改名目录"
        moved_dir.mkdir()
        p_move_new = moved_dir / "移动后新名.png"
        shutil.move(str(p_move), str(p_move_new))
        st_mp, mp = call("POST", "/api/maintenance/relink/preview", {"location_id": loc_move})
        cands = mp["data"]["candidates"]
        chosen = next(
            (
                c
                for c in cands
                if not c["conflict"] and os.path.normcase(c["abs_path"]) == os.path.normcase(str(p_move_new))
            ),
            None,
        )
        checks["frozen_relink_preview_finds_moved_file"] = st_mp == 200 and chosen is not None
        if chosen:
            st_rc, rc = call(
                "POST",
                "/api/maintenance/relink/confirm",
                {"location_id": loc_move, "candidate_token": chosen["candidate_token"]},
            )
            checks["frozen_relink_confirm_updates_index_not_disk"] = (
                st_rc == 200
                and rc["data"]["relinked"]
                and p_move_new.exists()
                and p_move_new.read_bytes() == move_orig_bytes
            )
        else:
            checks["frozen_relink_confirm_updates_index_not_disk"] = False

        # 优雅停机：带 X-Tuji-Token 调用 /api/shutdown
        try:
            call("POST", "/api/shutdown", {}, extra_h={"X-Tuji-Token": sf["startup_token"]}, timeout=10)
        except Exception:
            pass
        try:
            rc_exit = proc.wait(timeout=12)
        except subprocess.TimeoutExpired:
            rc_exit = -1
        checks["packaged_graceful_shutdown_and_server_json_cleaned"] = rc_exit == 0 and not (
            list(data_dir.rglob("server.json"))
        )
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except Exception:
                proc.kill()
                proc.wait(timeout=5)
        # 确认回收站中属于本临时根的残留为 0（含已还原项）
        rb = ShellRecycleBinReader()
        root_rb = rb._recycle_root()
        resid = 0
        for sub in os.listdir(root_rb):
            sp = os.path.join(root_rb, sub)
            try:
                names = os.listdir(sp)
            except OSError:
                continue
            for n in names:
                if n.startswith("$R"):
                    try:
                        orig = rb._parse_i_original_path(os.path.join(sp, n))
                    except Exception:
                        orig = None
                    if orig and str(tmp).lower() in orig.lower():
                        resid += 1
        checks["recycle_bin_zero_test_residue"] = resid == 0
        shutil.rmtree(tmp, ignore_errors=True)

    all_ok = all(checks.values())
    out = {"checks": checks, "timing": timing, "all_passed": all_ok}
    (EVID / "P10-packaged-smoke.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
