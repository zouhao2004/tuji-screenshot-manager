"""开发环境后台启动 / 停止 / 状态 / 重启命令。

用法：
  .venv/Scripts/python.exe scripts/dev.py start
  .venv/Scripts/python.exe scripts/dev.py status
  .venv/Scripts/python.exe scripts/dev.py stop
"""

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
RUN_FILE = DATA_DIR / "run" / "server.json"


def _read_run_file():
    if not RUN_FILE.is_file():
        return None
    try:
        return json.loads(RUN_FILE.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        # PROCESS_QUERY_LIMITED_INFORMATION (0x1000) | SYNCHRONIZE (0x100000)：查询退出码必需前者权限
        handle = kernel32.OpenProcess(0x101000, False, pid)
        if not handle:
            return False
        try:
            exit_code = wintypes.DWORD(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            return bool(ok) and exit_code.value == 259  # STILL_ACTIVE = 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _service_healthy(info: dict) -> bool:
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{int(info['port'])}/api/health",
            headers={"X-Tuji-Token": str(info["startup_token"])},
        )
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        return bool(body.get("ok")) and int(body["data"]["pid"]) == int(info["pid"])
    except Exception:
        return False


def start() -> int:
    existing = _read_run_file()
    if existing and _pid_alive(int(existing.get("pid", -1))) and _service_healthy(existing):
        print(f"服务已在运行（PID {existing['pid']}）：{existing['token_url']}")
        return 0
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "run").mkdir(parents=True, exist_ok=True)
    RUN_FILE.unlink(missing_ok=True)  # 清理残留运行记录，避免误读旧 PID
    log_path = DATA_DIR / "run" / "dev_console.log"
    log_f = open(log_path, "ab")
    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
    env = dict(os.environ)
    env["TUJI_DATA_DIR"] = str(DATA_DIR)
    proc = subprocess.Popen(
        [sys.executable, "-m", "tuji", "--no-window", "--data-dir", str(DATA_DIR)],
        cwd=str(ROOT),
        stdout=log_f,
        stderr=subprocess.STDOUT,
        env=env,
        creationflags=creationflags,
    )
    log_f.close()

    deadline = time.time() + 15
    while time.time() < deadline:
        info = _read_run_file()
        if info and _service_healthy(info):
            print("开发服务启动成功（后台运行）。")
            print(f"浏览器访问地址：{info['token_url']}")
            print("停止命令：.venv/Scripts/python.exe scripts/dev.py stop")
            return 0
        if proc.poll() is not None:
            print(f"启动进程提前退出（代码 {proc.returncode}），日志见 {log_path}", file=sys.stderr)
            return 1
        time.sleep(0.2)
    print("启动超时，请检查日志：" + str(log_path), file=sys.stderr)
    return 1


def stop() -> int:
    info = _read_run_file()
    if not info:
        print("未找到运行中的开发服务记录（server.json 不存在）。")
        return 0
    pid = int(info["pid"])
    port = int(info["port"])
    token = info["startup_token"]
    if not _pid_alive(pid):
        RUN_FILE.unlink(missing_ok=True)
        print("服务进程已不在运行，已清理运行记录文件。")
        return 0

    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/shutdown",
        method="POST",
        headers={"X-Tuji-Token": token},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            resp.read()
    except Exception as e:
        print(f"优雅停机接口未响应（{type(e).__name__}），尝试终止进程 PID {pid}")

    deadline = time.time() + 6
    while time.time() < deadline:
        if not _pid_alive(pid):
            print("开发服务已正常退出。")
            return 0
        time.sleep(0.2)

    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else:
        import signal

        os.kill(pid, signal.SIGTERM)
    print("已强制终止未按时退出的开发进程。")
    return 0


def status() -> int:
    info = _read_run_file()
    if not info or not _pid_alive(int(info.get("pid", -1))):
        print("开发服务未运行。")
        return 1
    print(f"运行中：PID {info['pid']}，端口 {info['port']}")
    print(f"访问地址：{info['token_url']}")
    return 0


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else "status"
    if action == "start":
        raise SystemExit(start())
    elif action == "stop":
        raise SystemExit(stop())
    elif action == "restart":
        stop()
        raise SystemExit(start())
    elif action == "status":
        raise SystemExit(status())
    else:
        print("用法：python scripts/dev.py [start|stop|restart|status]")
        raise SystemExit(2)
