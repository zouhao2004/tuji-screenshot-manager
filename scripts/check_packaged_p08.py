"""冻结包 Tuji.exe 的 P08/P09 冒烟验证（安全删除、回收站核验/还原、/full 与简单搜索）。

安全边界：
- 仅用系统临时目录合成的可丢弃 PNG 样本；只删除 1 张专用测试样本，随后通过 Shell「还原」恢复原字节；
  最后确认回收站内属于本临时根的测试残留为 0，绝不触碰用户原有回收站条目。
- 打包前需已执行 scripts/build.py；所有服务均以 --no-window 启动并使用独立临时 --data-dir。
"""

import http.cookiejar
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
EXE = ROOT / "build" / "dist" / "Tuji" / "Tuji.exe"
EVID = ROOT / "docs" / "05-测试验收" / "evidence"


def find_target_r_file(target_path: Path) -> str | None:
    from tuji.trash_guard import ShellRecycleBinReader

    rb = ShellRecycleBinReader()
    root = rb._recycle_root()
    for sub in os.listdir(root):
        sp = os.path.join(root, sub)
        try:
            names = os.listdir(sp)
        except OSError:
            continue
        for n in names:
            if n.startswith("$R"):
                try:
                    orig_p = rb._parse_i_original_path(os.path.join(sp, n))
                except Exception:
                    orig_p = None
                if orig_p and os.path.normcase(orig_p) == os.path.normcase(str(target_path)):
                    return os.path.normcase(os.path.normpath(os.path.join(sp, n)))
    return None


def main() -> int:
    if not EXE.is_file():
        raise RuntimeError(f"未找到打包产物：{EXE}，请先运行 scripts/build.py")

    tmp = Path(tempfile.mkdtemp(prefix="tuji_pkg_p89_"))
    samples = tmp / "pkg_samples"
    samples.mkdir(parents=True)
    orig: dict[str, bytes] = {}
    for name, col in [
        ("打包Alpha_1.png", (10, 200, 30)),
        ("打包Alpha_2.png", (40, 90, 210)),
        ("打包待删样本.png", (220, 60, 80)),
    ]:
        p = samples / name
        Image.new("RGB", (360, 200), col).save(p, "PNG")
        orig[name] = p.read_bytes()

    proc = subprocess.Popen(
        [str(EXE), "--no-window", "--port", "0", "--data-dir", str(tmp / "data")],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    checks: dict[str, bool] = {}
    timing: dict[str, float] = {}
    try:
        sf = None
        t0 = time.time()
        while time.time() - t0 < 25:
            found = list((tmp / "data").rglob("server.json"))
            if found:
                sf = json.loads(found[0].read_text(encoding="utf-8"))
                break
            time.sleep(0.3)
        assert sf, "未找到打包进程 server.json"

        jar = http.cookiejar.CookieJar()
        op = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar)
        )
        op.open(sf["token_url"], timeout=10).read()
        base = sf["url"].rstrip("/")

        def call(
            method: str, path: str, body: dict | None = None, raw: bool = False, hdr: dict | None = None
        ):
            data = json.dumps(body).encode() if body is not None else None
            h = {"Content-Type": "application/json"} if data else {}
            if hdr:
                h.update(hdr)
            req = urllib.request.Request(base + path, data=data, headers=h, method=method)
            try:
                with op.open(req, timeout=30) as r:
                    b = r.read()
                    return r.status, (b if raw else (json.loads(b.decode()) if b else {})), r.headers
            except urllib.error.HTTPError as e:
                b = e.read()
                return e.code, (b if raw else json.loads(b.decode())), e.headers

        st, _, _ = call("POST", "/api/sources", {"kind": "snipaste", "root_path": str(samples)})
        checks["add_source_http_200"] = st == 200
        deadline = time.time() + 40
        items: list[dict] = []
        while time.time() < deadline:
            _, lst, _ = call("GET", "/api/images?limit=50")
            items = lst["data"]["items"]
            if lst["data"]["total"] == 3 and len(items) == 3:
                break
            time.sleep(0.5)
        checks["indexed_3_samples"] = len(items) == 3
        by_title = {it["title"]: it for it in items}
        loc_del = by_title["打包待删样本.png"]["location_id"]
        loc1 = by_title["打包Alpha_1.png"]["location_id"]

        stf, fb, fh = call("GET", f"/img/{loc1}/full", raw=True)
        st304, _, _ = call("GET", f"/img/{loc1}/full", raw=True, hdr={"If-None-Match": fh.get("ETag")})
        checks["full_stream_exact_bytes_and_304"] = (
            stf == 200 and fb == orig["打包Alpha_1.png"] and st304 == 304
        )
        _, det, _ = call("GET", f"/api/images/{loc1}/detail")
        checks["detail_api_ok"] = det["data"]["abs_path"] == str(samples / "打包Alpha_1.png")
        _, q1, _ = call("GET", "/api/images?" + urllib.parse.urlencode({"q": "打包Alpha_1"}))
        _, qp, _ = call("GET", "/api/images?" + urllib.parse.urlencode({"q": "%"}))
        checks["search_keyword_and_percent_escape"] = q1["data"]["total"] == 1 and qp["data"]["total"] == 0

        t0 = time.perf_counter()
        st_pf, pf, _ = call("POST", f"/api/images/{loc_del}/delete/preflight", {})
        timing["preflight_seconds"] = round(time.perf_counter() - t0, 3)
        t0 = time.perf_counter()
        st_ex, ex, _ = call(
            "POST",
            f"/api/images/{loc_del}/delete/confirm",
            {"delete_token": pf["data"]["delete_token"], "confirmed": True},
        )
        timing["confirm_seconds"] = round(time.perf_counter() - t0, 3)
        p_del = samples / "打包待删样本.png"
        checks["frozen_preflight_shell_com_ok"] = st_pf == 200 and pf["data"]["recycle_bin_checked"] is True
        checks["frozen_send2trash_and_verify_ok"] = (
            st_ex == 200 and ex["data"]["recycle_verified"] is True and not p_del.exists()
        )
        checks["preflight_fast_under_3s"] = timing["preflight_seconds"] < 3.0
        checks["confirm_fast_under_5s"] = timing["confirm_seconds"] < 5.0

        import pythoncom
        import win32com.client

        restored = False
        target_r = find_target_r_file(p_del)
        pythoncom.CoInitialize()
        try:
            shell = win32com.client.Dispatch("Shell.Application")
            ns = shell.Namespace(0xA)
            for it in ns.Items():
                try:
                    ip = os.path.normcase(os.path.normpath(str(it.Path)))
                    if target_r and ip == target_r:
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
        checks["shell_restore_bytes_identical"] = (
            restored and p_del.exists() and p_del.read_bytes() == orig["打包待删样本.png"]
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        from tuji.trash_guard import ShellRecycleBinReader

        rb_root = ShellRecycleBinReader()._recycle_root()
        resid: list[str] = []
        for sub in os.listdir(rb_root):
            sp = os.path.join(rb_root, sub)
            try:
                names = os.listdir(sp)
            except OSError:
                continue
            for n in names:
                if n.startswith("$R"):
                    try:
                        p = ShellRecycleBinReader._parse_i_original_path(os.path.join(sp, n))
                    except Exception:
                        p = None
                    if p and str(tmp).lower() in p.lower():
                        resid.append(p)
        checks["recycle_bin_zero_test_residue"] = len(resid) == 0
        shutil.rmtree(tmp, ignore_errors=True)

    all_ok = all(checks.values())
    out = {"checks": checks, "timing": timing, "all_passed": all_ok}
    (EVID / "P08-packaged-smoke.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
