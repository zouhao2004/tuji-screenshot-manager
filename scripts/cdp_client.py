"""仅用 Python 标准库实现的极简 Chrome DevTools Protocol 客户端（供 P04 验收脚本使用）。"""

import base64
import json
import os
import socket
import struct
import urllib.request
from typing import Any
from urllib.parse import urlparse


class CdpClient:
    def __init__(self, ws_url: str) -> None:
        u = urlparse(ws_url)
        assert u.port is not None
        self.sock = socket.create_connection(("127.0.0.1", u.port), timeout=25)
        self.sock.settimeout(25)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET {u.path} HTTP/1.1\r\nHost: {u.netloc}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("WebSocket 握手提前断开")
            buf += chunk
        self._next_id = 1

    @classmethod
    def from_debug_port(cls, port: int, url_prefix: str = "http://127.0.0.1:") -> "CdpClient":
        deadline_url = f"http://127.0.0.1:{port}/json/list"
        for _ in range(50):
            try:
                pages = json.loads(urllib.request.urlopen(deadline_url, timeout=3).read().decode())
                # 必须限定本地 HTTP 页面，避免误连 Edge 首次运行/账号同步等浏览器内部标签页
                page = next(
                    (
                        p
                        for p in pages
                        if p.get("type") == "page" and str(p.get("url", "")).startswith(url_prefix)
                    ),
                    None,
                )
                if page and page.get("webSocketDebuggerUrl"):
                    return cls(str(page["webSocketDebuggerUrl"]))
            except Exception:
                pass
            import time

            time.sleep(0.2)
        raise RuntimeError("无法连接 Edge 远程调试端口")

    def _send_text(self, text: str) -> None:
        data = text.encode("utf-8")
        mask = os.urandom(4)
        n = len(data)
        hdr = bytearray([0x81])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack(">H", n))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack(">Q", n))
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(hdr) + mask + masked)

    def _read_exact(self, n: int) -> bytes:
        out = b""
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise RuntimeError("WebSocket 连接已关闭")
            out += chunk
        return out

    def _recv_message(self) -> dict[str, Any]:
        chunks = b""
        while True:
            b0, b1 = self._read_exact(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read_exact(8))[0]
            payload = self._read_exact(length)
            if opcode == 9:  # ping -> pong
                pong = bytearray([0x8A, 0x80])
                mask = os.urandom(4)
                self.sock.sendall(bytes(pong) + mask)
                continue
            if opcode in (0, 1, 2):  # 0 为分片消息续帧，必须一并拼接
                chunks += payload
                if fin:
                    return json.loads(chunks.decode("utf-8"))
            elif opcode == 8:
                raise RuntimeError("收到 WebSocket Close 帧")

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        cid = self._next_id
        self._next_id += 1
        self._send_text(json.dumps({"id": cid, "method": method, "params": params or {}}))
        while True:
            msg = self._recv_message()
            if msg.get("id") == cid:
                if "error" in msg:
                    raise RuntimeError(f"CDP 错误 {method}: {msg['error']}")
                return msg.get("result", {})

    def eval(self, expression: str) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS 求值异常: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")

    def wait_for(self, expression: str, timeout: float = 10.0) -> bool:
        import time

        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if self.eval(expression):
                    return True
            except Exception:
                pass
            time.sleep(0.15)
        return False

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass
