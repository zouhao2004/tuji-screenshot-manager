import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_run_info(data_dir: Path, timeout: float = 15.0, after_mtime: float = 0.0) -> dict[str, Any]:
    run_file = data_dir / "run" / "server.json"
    deadline = time.time() + timeout
    while time.time() < deadline:
        if run_file.is_file() and run_file.stat().st_mtime > after_mtime:
            try:
                return json.loads(run_file.read_text(encoding="utf-8"))
            except ValueError:
                pass
        time.sleep(0.15)
    raise AssertionError("等待子进程写出 server.json 超时")


def _api(port: int, method: str, path: str, token: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"X-Tuji-Token": token}
    if data:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _spawn(port: int, data_dir: Path) -> subprocess.Popen[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    env.pop("TUJI_DATA_DIR", None)
    return subprocess.Popen(
        [sys.executable, "-m", "tuji", "--no-window", "--port", str(port), "--data-dir", str(data_dir)],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )


def test_process_restart_persists_settings_and_graceful_shutdown(tmp_path: Path) -> None:
    data_dir = tmp_path / "persist_data"
    port = _free_port()

    p1 = _spawn(port, data_dir)
    try:
        info1 = _wait_run_info(data_dir)
        assert _api(port, "GET", "/api/health", info1["startup_token"])["data"]["status"] == "ok"
        res = _api(
            port,
            "PATCH",
            "/api/settings",
            info1["startup_token"],
            {"theme_choice": "dark", "reduce_motion": True},
        )
        assert res["data"]["theme_choice"] == "dark"

        t_stop = time.time()
        s1 = _api(port, "POST", "/api/shutdown", info1["startup_token"])
        assert s1["ok"] is True
        out1, err1 = p1.communicate(timeout=10)
        assert p1.returncode == 0, f"首次退出非 0: {p1.returncode} stdout={out1} stderr={err1}"
        assert not (data_dir / "run" / "server.json").exists()
        assert time.time() - t_stop < 8
    finally:
        if p1.poll() is None:
            p1.kill()
            p1.wait(timeout=5)

    # 重启全新进程，检查设置从 SQLite 持久恢复
    p2 = _spawn(port, data_dir)
    try:
        info2 = _wait_run_info(data_dir, after_mtime=0.0)
        assert (
            info2["pid"] != info1["pid"]
        )  # venv 启动器会派生子 Python 进程，PID 以 server.json 记录的真实服务进程为准
        settings_after = _api(port, "GET", "/api/settings", info2["startup_token"])["data"]
        assert settings_after["theme_choice"] == "dark" and settings_after["reduce_motion"] is True
        _api(port, "POST", "/api/shutdown", info2["startup_token"])
        out2, err2 = p2.communicate(timeout=10)
        assert p2.returncode == 0, f"重启退出非 0: {p2.returncode} stdout={out2} stderr={err2}"
    finally:
        if p2.poll() is None:
            p2.kill()
            p2.wait(timeout=5)
