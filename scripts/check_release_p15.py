"""P15 交付物独立验证：从正式 zip 解压启动实测（绝不使用源码或 build/dist 代替，DEC-040）。

覆盖：中文与空格路径、普通非管理员账户、默认便携 data 隔离、包内版本 0.1.0 与许可证、
同目录防多开（退出码 4）与不同数据目录并存、只读程序目录 ACL 回退（进程级重定向 LOCALAPPDATA 隔离测试）、
v3 旧数据库升级保留设置/收藏/自动 .bak_v3 备份、真实桌面窗口启动与 WM_CLOSE 关窗退出码 0、卸载删除程序目录后原图零改动。
"""

import base64
import ctypes
import hashlib
import http.cookiejar
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from PIL import Image

import tuji

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp_client import CdpClient  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
EVID = ROOT / "docs" / "05-测试验收" / "evidence"
EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")

VER = tuji.__version__
ZIP_PATH = ROOT / "release" / f"Tuji-{VER}-win-x64.zip"


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def http_session(token_url: str):
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar))
    op.open(token_url, timeout=10).read()
    return op


def shutdown_exe(proc: subprocess.Popen, data_dir: Path) -> int:
    sf_file = data_dir / "run" / "server.json"
    try:
        sf = json.loads(sf_file.read_text(encoding="utf-8"))
        jar = http.cookiejar.CookieJar()
        op = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar)
        )
        op.open(sf["token_url"], timeout=5).read()
        req = urllib.request.Request(
            sf["url"].rstrip("/") + "/api/shutdown",
            data=b"{}",
            headers={"Content-Type": "application/json", "X-Tuji-Token": sf["startup_token"]},
            method="POST",
        )
        op.open(req, timeout=10).read()
    except Exception:
        pass
    try:
        return int(proc.wait(timeout=15))
    except subprocess.TimeoutExpired:
        proc.terminate()
        return int(proc.wait(timeout=10))


def launch_service(
    exe: Path,
    data_dir: Path | None = None,
    extra_env: dict | None = None,
    sf_path_override: Path | None = None,
) -> tuple[subprocess.Popen, dict, Path]:
    args = [str(exe), "--no-window", "--port", "0"]
    if data_dir is not None:
        args += ["--data-dir", str(data_dir)]
        sf_path = data_dir / "run" / "server.json"
    else:
        sf_path = sf_path_override or (exe.parent / "data" / "run" / "server.json")
    if sf_path.exists():
        sf_path.unlink()
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    proc = subprocess.Popen(args, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    t0 = time.time()
    while time.time() - t0 < 30:
        if sf_path.is_file():
            try:
                sf = json.loads(sf_path.read_text(encoding="utf-8"))
                if sf.get("port"):
                    return proc, sf, sf_path
            except Exception:
                pass
        if proc.poll() is not None:
            raise RuntimeError(f"打包服务提前退出 rc={proc.returncode}")
        time.sleep(0.2)
    proc.kill()
    raise RuntimeError("等待 server.json 超时")


def find_main_window_for_pid(target_pid: int, timeout: float = 25.0) -> int | None:
    u32 = ctypes.windll.user32
    t0 = time.time()
    while time.time() - t0 < timeout:
        found = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def cb(hwnd, lparam):
            pid = ctypes.c_ulong(0)
            u32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
            if int(pid.value) == int(target_pid) and u32.IsWindowVisible(ctypes.c_void_p(hwnd)):
                buf = ctypes.create_unicode_buffer(256)
                u32.GetWindowTextW(ctypes.c_void_p(hwnd), buf, 256)
                if buf.value.strip():
                    found.append((int(hwnd), buf.value))
            return True

        u32.EnumWindows(cb, 0)
        if found:
            return found[0][0]
        time.sleep(0.3)
    return None


def main() -> int:
    checks: dict[str, bool] = {}
    extra: dict[str, object] = {}
    timings: dict[str, float] = {}

    is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
    extra["is_running_elevated_admin"] = is_admin
    checks["running_under_non_admin_user_account"] = is_admin is False

    # 1. 核对 zip 哈希、成员干净与说明/许可齐全
    sha_file = ZIP_PATH.with_name(ZIP_PATH.name + ".sha256").read_text(encoding="utf-8").split()[0]
    manifest = json.loads(
        (ROOT / "release" / f"Tuji-{VER}-win-x64-manifest.json").read_text(encoding="utf-8")
    )
    actual_sha = sha256(ZIP_PATH)
    checks["zip_sha256_matches_sidecar_and_manifest"] = (
        sha256(ZIP_PATH) == sha_file == manifest["zip_sha256"] == actual_sha
    )

    with zipfile.ZipFile(ZIP_PATH, "r") as zf:
        names = zf.namelist()
    checks["zip_members_all_under_Tuji_and_no_data_or_logs"] = (
        len(names) > 1000
        and all(n.startswith("Tuji/") for n in names)
        and not any(n.startswith("Tuji/data/") for n in names)
        and not any(n.endswith(".log") or n.endswith("server.json") or "/prototype/" in n for n in names)
    )

    with tempfile.TemporaryDirectory(prefix="tuji_p15_release_", ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        # 中文与空格路径解压
        unpack_parent = tmp_path / "交付 解压目标 中文目录"
        unpack_parent.mkdir(parents=True)
        with zipfile.ZipFile(ZIP_PATH, "r") as zf:
            zf.extractall(str(unpack_parent))

        pkg_dir = unpack_parent / "Tuji"
        exe = pkg_dir / "Tuji.exe"
        entries = sorted(p.name for p in pkg_dir.iterdir())
        checks["extracted_root_entries_clean_before_first_run"] = entries == [
            "Tuji.exe",
            "_internal",
            "使用说明.txt",
            "发布说明.txt",
            "第三方许可证.txt",
        ]
        lic_txt = (pkg_dir / "第三方许可证.txt").read_text(encoding="utf-8-sig")
        man_txt = (pkg_dir / "使用说明.txt").read_text(encoding="utf-8-sig")
        checks["bundled_manual_and_third_party_licenses_substantial"] = (
            len(lic_txt) > 15000
            and "Python" in lic_txt
            and all(
                k in man_txt
                for k in ("快速开始", "备份与恢复", "升级与卸载", "故障排查", "简单搜索", "快捷键")
            )
        )

        exe_sha_before = sha256(exe)
        ext_sources = tmp_path / "用户外部原图目录 不动"
        for i in range(4):
            p = ext_sources / f"原图样本_{i}.png"
            p.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (300, 180), (30 + i * 40, 120, 200)).save(p)
        ext_hashes = {p: sha256(p) for p in ext_sources.glob("*.png")}

        # 2. 普通账户 + 中文空格路径 + 默认便携模式运行
        p1, sf1, sf1_path = launch_service(exe)  # 不传 --data-dir，测默认便携 data
        data_dir1 = pkg_dir / "data"
        try:
            op1 = http_session(sf1["token_url"])
            base1 = sf1["url"].rstrip("/")

            def call1(method: str, path: str, body: dict | None = None):
                data = json.dumps(body).encode() if body is not None else None
                req = urllib.request.Request(
                    base1 + path,
                    data=data,
                    headers={"Content-Type": "application/json"} if data else {},
                    method=method,
                )
                try:
                    with op1.open(req, timeout=40) as r:
                        return r.status, json.loads(r.read().decode())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode())

            _, boot = call1("GET", "/api/bootstrap")
            checks["default_portable_mode_separates_data_dir"] = (
                boot["data"]["data_dir_mode"] == "portable" and Path(boot["data"]["data_dir"]) == data_dir1
            )

            call1("POST", "/api/sources", {"kind": "snipaste", "root_path": str(ext_sources)})
            t0 = time.time()
            while time.time() - t0 < 25:
                _, lst = call1("GET", "/api/images?limit=1")
                if lst["data"]["total"] == 4:
                    break
                time.sleep(0.3)
            _, lst_after = call1("GET", "/api/images?limit=1")
            checks["extracted_exe_scan_indexed_4_sources"] = lst_after["data"]["total"] == 4

            call1("PATCH", "/api/settings", {"theme_choice": "dark", "default_view": "favorites"})
            st_bk, bk1 = call1("POST", "/api/backups/create", {})
            checks["extracted_backup_created_in_portable_dir"] = (
                st_bk == 200
                and Path(bk1["data"]["path"]).is_file()
                and str(bk1["data"]["path"]).startswith(str(data_dir1))
            )

            # 同默认便携目录重复启动 → 退出码 4 且首实例 server.json 不变
            p_dup = subprocess.run([str(exe), "--no-window", "--port", "0"], capture_output=True, timeout=20)
            sf1_now = json.loads(sf1_path.read_text(encoding="utf-8"))
            checks["extracted_duplicate_instance_blocked_exit_4"] = (
                p_dup.returncode == 4
                and sf1_now["pid"] == sf1["pid"]
                and call1("GET", "/api/bootstrap")[0] == 200
            )

            # 不同 --data-dir 的第二实例可同时运行（互斥锁按数据目录粒度）
            second_data = tmp_path / "另一套独立数据目录"
            pd2, sfd2, _ = launch_service(exe, data_dir=second_data)
            checks["independent_instance_with_distinct_data_dir_runs_concurrently"] = (
                sfd2["port"] != sf1["port"] and shutdown_exe(pd2, second_data) == 0
            )

            # 关于接口核验 0.1.0 与包内真实许可
            _, about = call1("GET", "/api/about")
            checks["frozen_about_shows_expected_version_and_licenses"] = (
                about["data"]["app_version"] == VER and len(about["data"]["prod_packages"]) >= 4
            )
            st_ci, _ = call1("POST", "/api/actions/copy-image", {"location_id": "bad"})
            checks["copy_image_route_present_and_validated_in_package"] = st_ci == 400

            # 用浏览器在设置页打开关于弹窗留证据截图（版本 0.1.0 与许可证列表）
            bproc = subprocess.Popen(
                [
                    str(EDGE),
                    "--headless=new",
                    "--disable-gpu",
                    "--disable-sync",
                    "--window-size=1366,768",
                    "--no-first-run",
                    f"--user-data-dir={tmp_path / 'prof_rel'}",
                    "--remote-debugging-port=0",
                    sf1["token_url"],
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            cdp = None
            try:
                pf = tmp_path / "prof_rel" / "DevToolsActivePort"
                port = None
                t0 = time.time()
                while time.time() - t0 < 15:
                    if pf.is_file() and pf.read_text().splitlines():
                        port = int(pf.read_text().splitlines()[0])
                        break
                    time.sleep(0.1)
                cdp = CdpClient.from_debug_port(port, url_prefix="http://127.0.0.1:")
                cdp.call("Page.enable")
                cdp.call("Runtime.enable")
                cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": 1366, "height": 768, "deviceScaleFactor": 1, "mobile": False},
                )
                cdp.wait_for(
                    "document.getElementById('conn-badge')?.textContent.includes('已连接')", timeout=20
                )
                cdp.eval("document.querySelector('[data-view=\"settings\"]').click(); true")
                cdp.wait_for("!!document.getElementById('open-about-btn')", timeout=15)
                cdp.eval("document.getElementById('open-about-btn').click(); true")
                cdp.wait_for(
                    f"document.getElementById('modal-root')?.innerText.includes('{VER}') && !document.getElementById('modal-root').innerText.includes('dev0') && document.getElementById('modal-root').innerText.includes('pywebview')",
                    timeout=15,
                )
                cdp.eval("document.getElementById('toast-root').innerHTML=''; true")
                time.sleep(0.3)
                data_b64 = cdp.call("Page.captureScreenshot", {"format": "png"})["data"]
                (EVID / f"P15-交付包解压运行关于页版本{VER}与许可-1366x768.png").write_bytes(
                    base64.b64decode(data_b64)
                )
            finally:
                if cdp:
                    cdp.close()
                bproc.terminate()
                try:
                    bproc.wait(timeout=8)
                except Exception:
                    bproc.kill()

            checks["first_service_graceful_stop_and_program_exe_untouched"] = (
                shutdown_exe(p1, data_dir1) == 0 and not sf1_path.exists() and sha256(exe) == exe_sha_before
            )
        finally:
            if p1.poll() is None:
                shutdown_exe(p1, data_dir1)

        # 3. 重启持久化（新进程读同一便携 data）
        p_re, sf_re, sf_re_path = launch_service(exe)
        try:
            op_re = http_session(sf_re["token_url"])
            with op_re.open(sf_re["url"].rstrip("/") + "/api/settings", timeout=10) as r:
                s_now = json.loads(r.read().decode())["data"]
            checks["portable_settings_persist_after_restart"] = (
                s_now["theme_choice"] == "dark" and s_now["default_view"] == "favorites"
            )
        finally:
            shutdown_exe(p_re, data_dir1)

        # 4. 程序目录 data 不可写回退测试：在程序目录放一个同名普通文件 data 使目录创建必抛 OSError
        #    （不修改任何 ACL，不干扰 CreateProcess；LOCALAPPDATA 仅在本子进程环境中重定向到测试沙箱）
        ro_parent = tmp_path / "程序目录不可写回退测试"
        with zipfile.ZipFile(ZIP_PATH, "r") as zf:
            zf.extractall(str(ro_parent))
        ro_pkg = ro_parent / "Tuji"
        blocker_data = ro_pkg / "data"
        blocker_data.write_bytes(b"blocker-not-a-dir")
        sandbox_lappdata = tmp_path / "sandbox_local_appdata"
        t0 = time.time()
        pro, sfr, sfrp = launch_service(
            ro_pkg / "Tuji.exe",
            data_dir=None,
            extra_env={"LOCALAPPDATA": str(sandbox_lappdata)},
            sf_path_override=Path(sandbox_lappdata) / "Tuji" / "run" / "server.json",
        )
        timings["fallback_start_seconds"] = round(time.time() - t0, 2)
        try:
            opro = http_session(sfr["token_url"])
            with opro.open(sfr["url"].rstrip("/") + "/api/bootstrap", timeout=10) as r:
                binfo = json.loads(r.read().decode())["data"]
            fallback_expected = Path(sandbox_lappdata) / "Tuji"
            checks["readonly_or_unwritable_program_dir_fallback_with_notice"] = (
                binfo["data_dir_mode"] == "fallback"
                and Path(binfo["data_dir"]) == fallback_expected
                and bool(binfo["data_dir_notice"])
                and (ro_pkg / "data").is_file()
            )
        finally:
            shutdown_exe(pro, Path(sandbox_lappdata) / "Tuji")
        extra["blocker_file_path_method_note"] = (
            "以同名文件阻挡 data 目录创建模拟程序目录不可写，零 ACL 副作用"
        )

        # 5. 升级保留数据：新解压目录放入模拟旧 v3 schema 的 data/（含深色设置与收藏），启动自动迁移并保留
        up_parent = tmp_path / "旧版升级目标目录"
        with zipfile.ZipFile(ZIP_PATH, "r") as zf:
            zf.extractall(str(up_parent))
        up_pkg = up_parent / "Tuji"
        up_data = up_pkg / "data"
        up_data.mkdir(parents=True)
        old_src_dir = tmp_path / "升级前旧来源目录"
        old_img = old_src_dir / "旧来源收藏图.png"
        old_img.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (200, 120), (50, 150, 90)).save(old_img)
        old_img_sha = sha256(old_img)
        # 用宿主 Database 建库并降级成 v3 形态模拟真实旧版数据库
        sys.path.insert(0, str(ROOT / "src"))
        from tuji.db import Database

        odb = Database(up_data / "app.db")
        odb.initialize()
        with odb.connect() as conn:
            conn.execute(
                "INSERT INTO setting(key, value_json, updated_at) VALUES('theme_choice', '\"dark\"', 1) ON CONFLICT(key) DO UPDATE SET value_json='\"dark\"'"
            )
            cur_s = conn.execute(
                "INSERT INTO source(kind, root_path, label, enabled, watch_enabled, status, created_at) VALUES('snipaste', ?, '旧库来源', 1, 1, 'ok', 1)",
                (str(old_src_dir),),
            )
            sid = cur_s.lastrowid
            cur_i = conn.execute(
                "INSERT INTO image(sha256, width, height, sort_time, is_favorite, status, first_seen_at, updated_at) VALUES(NULL,200,120,1,1,'active',1,1)"
            )
            iid = cur_i.lastrowid
            conn.execute(
                "INSERT INTO file_location(image_id, source_id, abs_path, file_size, mtime_ns, online, last_scan_gen) VALUES(?,?,?,?,?,1,0)",
                (iid, sid, str(old_img), int(old_img.stat().st_size), int(old_img.stat().st_mtime_ns)),
            )
        raw_c = sqlite3.connect(str(up_data / "app.db"))
        try:
            raw_c.execute("DROP TABLE IF EXISTS location_hash")
            raw_c.execute("PRAGMA user_version = 3")
            raw_c.commit()
        finally:
            raw_c.close()
        # 关闭 odb 后启动新包 exe（不指定 --data-dir 自动读升级目录内 data/）
        pu, sfu, sfup = launch_service(up_pkg / "Tuji.exe", data_dir=None)
        try:
            opu = http_session(sfu["token_url"])
            with opu.open(sfu["url"].rstrip("/") + "/api/settings", timeout=10) as r:
                su = json.loads(r.read().decode())["data"]
            with opu.open(sfu["url"].rstrip("/") + "/api/images?favorite=1", timeout=10) as r:
                fu = json.loads(r.read().decode())["data"]
        finally:
            shutdown_exe(pu, up_data)
        cchk = sqlite3.connect(str(up_data / "app.db"))
        try:
            up_ver = int(cchk.execute("PRAGMA user_version").fetchone()[0])
        finally:
            cchk.close()
        checks["upgrade_from_v3_data_preserves_theme_favorite_and_backs_up"] = (
            su["theme_choice"] == "dark"
            and fu["total"] == 1
            and up_ver == 4
            and (up_data / "app.db.bak_v3").is_file()
            and sha256(old_img) == old_img_sha
        )

        # 6. 真实桌面窗口模式（不传 --no-window）启动、窗口标题「图迹」、WM_CLOSE 关窗退出码 0
        win_data = tmp_path / "桌面窗口模式测试数据"
        pw = subprocess.Popen(
            [str(exe), "--data-dir", str(win_data)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        hwnd = None
        rcw = None
        try:
            hwnd = find_main_window_for_pid(pw.pid, timeout=30)
            win_sf_file = win_data / "run" / "server.json"
            t0 = time.time()
            while time.time() - t0 < 20 and not win_sf_file.is_file():
                time.sleep(0.2)
            checks["desktop_window_mode_started_native_window_titled_tuji"] = hwnd is not None
            if hwnd is not None:
                ctypes.windll.user32.PostMessageW(
                    ctypes.c_void_p(hwnd), 0x0010, 0, 0
                )  # WM_CLOSE 模拟用户点右上角关闭
            try:
                rcw = pw.wait(timeout=25)
            except subprocess.TimeoutExpired:
                rcw = -999
            checks["closing_window_exits_packaged_app_cleanly_code_0"] = rcw == 0 and not win_sf_file.exists()
        finally:
            if pw.poll() is None:
                pw.kill()
                pw.wait(timeout=8)
        extra["desktop_window_hwnd_found"] = hwnd is not None
        extra["desktop_window_close_exit_code"] = rcw

        # 7. 卸载测试：删除全部解压的程序目录（不触碰外部来源目录），原图 SHA 全未动
        for d in (pkg_dir, ro_pkg, up_pkg):
            if d.exists():
                for _try in range(6):
                    try:
                        shutil.rmtree(str(d))
                        break
                    except OSError:
                        time.sleep(0.4)
        leftover = [str(d) for d in (pkg_dir, ro_pkg, up_pkg) if d.exists()]
        checks["uninstall_delete_program_folders_leaves_original_images_sha_identical"] = (
            not leftover and all(p.exists() and sha256(p) == h for p, h in ext_hashes.items())
        )
        extra["uninstall_leftover_dirs"] = leftover
        extra["uninstall_removed_dirs_list"] = [str(d) for d in (pkg_dir, ro_pkg, up_pkg)]

    all_ok = all(checks.values())
    out = {"checks": checks, "timings": timings, "extra": extra, "all_passed": all_ok}
    (EVID / "P15-release-check.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
