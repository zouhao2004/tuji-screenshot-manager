"""P15 重复启动互斥锁与初始化失败干净退出测试（只使用临时目录子进程）。"""

import http.cookiejar
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path


def test_duplicate_instance_blocked_and_mutex_released_after_exit(tmp_path: Path) -> None:
    data_dir = tmp_path / "共享便携数据"
    env = dict(os.environ)
    env["PYTHONPATH"] = (
        str(Path(__file__).resolve().parents[1] / "src") + os.pathsep + env.get("PYTHONPATH", "")
    )

    p1 = subprocess.Popen(
        [sys.executable, "-m", "tuji", "--no-window", "--port", "0", "--data-dir", str(data_dir)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        sf_path = data_dir / "run" / "server.json"
        t0 = time.time()
        sf = None
        while time.time() - t0 < 20:
            if sf_path.is_file():
                try:
                    sf = json.loads(sf_path.read_text(encoding="utf-8"))
                    if sf.get("port"):
                        break
                except Exception:
                    pass
            time.sleep(0.2)
        assert sf is not None and isinstance(sf.get("pid"), int)
        # .venv python.exe 启动器可能是壳进程，server.json 内 pid 才是真实服务进程 pid
        pid1 = sf["pid"]

        # 第二个实例使用同一数据目录启动 → 应在几秒内以退出码 4 干净退出（无模态弹窗卡死）
        p2 = subprocess.run(
            [sys.executable, "-m", "tuji", "--no-window", "--port", "0", "--data-dir", str(data_dir)],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert p2.returncode == 4, f"expected exit 4 got {p2.returncode}: {p2.stdout} {p2.stderr}"

        # 第一个实例的 server.json 未被覆盖（pid 不变）且服务仍正常响应
        sf_now = json.loads(sf_path.read_text(encoding="utf-8"))
        assert sf_now["pid"] == pid1
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar)
        )
        opener.open(sf["token_url"], timeout=5).read()
        with opener.open(f"{sf['url'].rstrip('/')}/api/health", timeout=5) as resp:
            assert resp.status == 200
    finally:
        # 用带 X-Tuji-Token 的优雅停机结束 p1
        try:
            sf_cur = json.loads(sf_path.read_text(encoding="utf-8"))
            req = urllib.request.Request(
                sf_cur["url"].rstrip("/") + "/api/shutdown",
                data=b"{}",
                headers={"Content-Type": "application/json", "X-Tuji-Token": sf_cur["startup_token"]},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=10).read()
        except Exception:
            p1.terminate()
        rc1 = p1.wait(timeout=15)
        assert rc1 == 0, f"first instance exit code {rc1}"
        assert not sf_path.exists(), "server.json should be cleaned after graceful stop"

    # 锁随进程退出释放：第三个实例可以再次正常启动同一数据目录并自检通过
    out_json = tmp_path / "selfcheck.json"
    p3 = subprocess.run(
        [sys.executable, "-m", "tuji", "--data-dir", str(data_dir), "--self-check", str(out_json)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert p3.returncode == 0, p3.stderr
    assert json.loads(out_json.read_text(encoding="utf-8"))["ok"] is True


def test_init_failure_no_window_exits_code_2_cleanly(tmp_path: Path) -> None:
    # 把一个已存在的普通文件当 --data-dir 传入，目录创建必然失败 → 非窗口模式应迅速返回 2 而不卡死或写坏文件
    blocker = tmp_path / "i_am_a_file"
    blocker.write_text("keep me intact", encoding="utf-8")
    before_bytes = blocker.read_bytes()
    env = dict(os.environ)
    env["PYTHONPATH"] = (
        str(Path(__file__).resolve().parents[1] / "src") + os.pathsep + env.get("PYTHONPATH", "")
    )
    t0 = time.time()
    p = subprocess.run(
        [sys.executable, "-m", "tuji", "--no-window", "--data-dir", str(blocker)],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert p.returncode == 2, f"rc={p.returncode} stderr={p.stderr[-300:]}"
    assert time.time() - t0 < 12
    assert blocker.read_bytes() == before_bytes
