"""P11 冻结包 Tuji.exe 冒烟：新设置持久化、元数据导出、数据库在线备份/轮换/恢复与许可元数据（DEC-037）。

安全边界：只在系统临时目录内的独立测试数据目录与合成样本上演练恢复；绝不触碰任何真实图库或用户数据库。
"""

import http.cookiejar
import json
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
    if not EXE.is_file():
        raise RuntimeError(f"未找到打包产物：{EXE}，请先执行 scripts/build.py")

    tmp = Path(tempfile.mkdtemp(prefix="tuji_pkg_p11_"))
    samples = tmp / "pkg_p11_samples"
    samples.mkdir(parents=True)
    for i in range(3):
        Image.new("RGB", (260, 150), (20 + i * 50, 120, 180)).save(samples / f"pkg_setting_{i}.png", "PNG")

    data_dir = tmp / "pkg_data"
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

        # 1. 包内关于接口能读到真实依赖版本与许可（--copy-metadata 生效证明）
        st_ab, ab = call("GET", "/api/about")
        pkgs = ab["data"]["prod_packages"] if st_ab == 200 else []
        checks["frozen_about_reads_real_metadata_licenses"] = (
            st_ab == 200 and len(pkgs) >= 4 and all(p["version"] and p["license"] for p in pkgs)
        )

        # 2. 添加来源入库
        st_s, _ = call("POST", "/api/sources", {"kind": "snipaste", "root_path": str(samples)})
        checks["frozen_add_source_ok"] = st_s == 200
        deadline = time.time() + 30
        items = []
        while time.time() < deadline:
            _, lst = call("GET", "/api/images?limit=20")
            items = lst["data"]["items"]
            if len(items) >= 3:
                break
            time.sleep(0.3)
        checks["frozen_indexed_3_samples"] = len(items) >= 3

        # 3. 新设置校验与持久化 + 不可写/相对备份目录拒绝
        st_p, p1 = call(
            "PATCH",
            "/api/settings",
            {
                "theme_choice": "dark",
                "default_view": "timeline",
                "viewer_autohide_sec": 5,
                "backup_keep_count": 3,
            },
        )
        checks["frozen_new_settings_saved"] = (
            st_p == 200
            and p1["data"]["default_view"] == "timeline"
            and p1["data"]["viewer_autohide_sec"] == 5
        )
        st_bad, _ = call("PATCH", "/api/settings", {"viewer_autohide_sec": 2})
        checks["frozen_invalid_setting_rejected_400"] = st_bad == 400

        # 4. 连续 4 次数据库备份触发保留 3 份轮换（默认目录 data_dir/backups）
        t0 = time.perf_counter()
        first_names = []
        for i in range(4):
            st_b, b = call("POST", "/api/backups/create", {})
            assert st_b == 200, b
            first_names.append(b["data"]["name"])
            time.sleep(0.03)
        timing["four_backups_total_seconds"] = round(time.perf_counter() - t0, 3)
        _, bl = call("GET", "/api/backups")
        bk_list = bl["data"]["backups"]
        newest_name = bk_list[0]["name"] if bk_list else ""
        checks["frozen_backup_rotation_keeps_3"] = len(bk_list) == 3 and first_names[0] not in [
            x["name"] for x in bk_list
        ]

        # 5. 元数据导出在默认 exports 目录生成 JSON（不含像素）
        st_ex, ex = call("POST", "/api/backups/export-metadata", {})
        ex_path = Path(ex["data"]["path"]) if st_ex == 200 else Path("nonexistent")
        checks["frozen_metadata_export_json_valid"] = (
            st_ex == 200
            and ex_path.is_file()
            and "locations" in json.loads(ex_path.read_text(encoding="utf-8"))
        )

        # 6. 改主题回 light 后从备份恢复 → 主题恢复 dark；无 confirmed 拒绝
        call("PATCH", "/api/settings", {"theme_choice": "light", "default_view": "games"})
        st_nc, _ = call("POST", "/api/backups/restore", {"name": newest_name, "confirmed": False})
        st_pv, pv = call("POST", "/api/backups/preview-restore", {"name": newest_name})
        t0 = time.perf_counter()
        st_rs, rs = call("POST", "/api/backups/restore", {"name": newest_name, "confirmed": True})
        timing["restore_seconds"] = round(time.perf_counter() - t0, 3)
        _, cur_s = call("GET", "/api/settings")
        safety_exists = (
            Path(rs["data"]["safety_backup_path"]).is_file() if st_rs == 200 and "data" in rs else False
        )
        checks["frozen_restore_requires_confirm_and_restores_db"] = (
            st_nc == 400
            and st_pv == 200
            and pv["data"]["compatible"]
            and st_rs == 200
            and rs["data"]["restored"]
            and cur_s["data"]["theme_choice"] == "dark"
            and cur_s["data"]["default_view"] == "timeline"
            and safety_exists
        )

        # 7. 后台重建缩略图接口在冻结包内跑完
        st_rt, rt_res = call("POST", "/api/cache/rebuild-thumbs", {})
        tid = rt_res["data"]["task_id"] if st_rt == 200 else ""
        done_ok = False
        t_end = time.time() + 30
        while tid and time.time() < t_end:
            _, td = call("GET", f"/api/tasks/{tid}")
            if td["data"]["state"] in {"done", "cancelled", "failed"}:
                done_ok = td["data"]["state"] == "done"
                break
            time.sleep(0.2)
        checks["frozen_rebuild_thumbs_task_done"] = done_ok

        # 8. 优雅停机与 server.json 清理
        try:
            call("POST", "/api/shutdown", {}, extra_h={"X-Tuji-Token": sf["startup_token"]}, timeout=10)
        except Exception:
            pass
        try:
            rc_exit = proc.wait(timeout=12)
        except subprocess.TimeoutExpired:
            rc_exit = -1
        checks["frozen_graceful_exit_and_run_file_cleaned"] = rc_exit == 0 and not list(
            data_dir.rglob("server.json")
        )
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except Exception:
                proc.kill()
                proc.wait(timeout=5)
        shutil.rmtree(tmp, ignore_errors=True)

    all_ok = all(checks.values())
    out = {"checks": checks, "timing": timing, "all_passed": all_ok}
    (EVID / "P11-packaged-smoke.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
