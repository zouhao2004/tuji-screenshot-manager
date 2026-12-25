"""本地回环 HTTP 服务（统一承载前端页面、JSON API 与受控缩略图图片流）。

安全约束：仅绑 127.0.0.1；严格 Host 校验；会话 Cookie（HttpOnly+SameSite=Strict）
或 X-Tuji-Token 头鉴权；静态目录 commonpath 防穿越；图片按受控位置 ID 查询并校验 realpath 在来源根内。
"""

import hmac
import json
import logging
import mimetypes
import os
import secrets
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import APP_NAME, __version__
from .config import AppPaths
from .db import Database
from .errors import AppError, NotFoundError, UnauthorizedError, ValidationError
from .imaging import ImageRejectError
from .settings import SettingsService
from .sources import is_within, real_path
from .tasks import TaskRegistry
from .trash_guard import (
    get_location_context,
    open_with_default_app,
    reveal_in_explorer,
)


def web_root_dir() -> Path:
    return Path(__file__).resolve().parent / "web"


def dir_size_bytes(folder: Path) -> int:
    total = 0
    if not folder.exists():
        return 0
    for root, dirs, files in os.walk(folder, followlinks=False):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
        for name in files:
            fp = os.path.join(root, name)
            try:
                if not os.path.islink(fp):
                    total += os.path.getsize(fp)
            except OSError:
                continue
    return total


@dataclass
class AppContext:
    paths: AppPaths
    db: Database
    settings: SettingsService
    tasks: TaskRegistry
    logger: logging.Logger
    sources: Any = None
    scanner: Any = None
    thumbs: Any = None
    games: Any = None
    discovery: Any = None
    trash: Any = None
    dedup: Any = None
    backup: Any = None
    sync_watches_fn: Any = None
    remove_source_safe_fn: Any = None
    choose_folder_fn: Any = None
    watching_map_fn: Any = None
    startup_token: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    session_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    started_at: float = field(default_factory=time.time)
    stop_callback: Any = None
    bootstrap_hits: int = 0
    settings_read_hits: int = 0

    def storage_summary(self) -> dict[str, Any]:
        db_bytes = self.db.path.stat().st_size if self.db.path.exists() else 0
        cache_bytes = self.thumbs.cache_bytes() if self.thumbs else dir_size_bytes(self.paths.cache_dir)
        free_bytes = shutil.disk_usage(str(self.paths.data_dir)).free
        return {
            "data_dir": str(self.paths.data_dir),
            "data_dir_mode": self.paths.data_dir_mode,
            "data_dir_notice": self.paths.data_dir_notice,
            "db_file_bytes": db_bytes,
            "cache_dir": str(self.paths.cache_dir),
            "cache_bytes": cache_bytes,
            "cache_limit_mb": int(self.settings.get_all()["cache_limit_mb"]),
            "disk_free_bytes": free_bytes,
        }

    def bootstrap(self) -> dict[str, Any]:
        settings = self.settings.get_all()
        with self.db.connect() as conn:
            lib_count = int(
                conn.execute(
                    "SELECT COUNT(*) AS n FROM file_location fl JOIN image im ON im.id=fl.image_id "
                    "WHERE fl.online=1 AND im.status='active'"
                ).fetchone()[0]
            )
        srcs = self.sources.list_all(self.watching_map()) if self.sources else []
        return {
            "app_name": APP_NAME,
            "version": __version__,
            "pid": os.getpid(),
            "settings": settings,
            "data_dir_mode": self.paths.data_dir_mode,
            "data_dir": str(self.paths.data_dir),
            "data_dir_notice": self.paths.data_dir_notice,
            "db_ok": self.db.check_health(),
            "source_count": len(srcs),
            "library_count": lib_count,
        }

    def watching_map(self) -> dict[int, bool]:
        if callable(self.watching_map_fn):
            return self.watching_map_fn()
        return {}


class TujiHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, addr: tuple[str, int], ctx: AppContext) -> None:
        self.ctx = ctx
        self.app_name = APP_NAME
        self.startup_token = ctx.startup_token
        self.session_token = ctx.session_token
        super().__init__(addr, RequestHandler)
        port = self.server_address[1]
        self.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.web_root = web_root_dir()

    def handle_error(self, request: Any, client_address: Any) -> None:
        self.ctx.logger.warning("HTTP 连接处理异常（来源 %s）", client_address[0])


class RequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "TujiLocal/0.1"

    @property
    def srv(self) -> TujiHTTPServer:
        return self.server  # type: ignore[return-value]

    def log_message(self, format: str, *args: Any) -> None:
        self.srv.ctx.logger.debug("HTTP %s %s", self.command, self.path.split("?")[0])

    def _send_bytes(
        self, status: int, body: bytes, content_type: str, extra_headers: dict[str, str] | None = None
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Connection", "close")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; "
            "frame-ancestors 'none'; base-uri 'none'",
        )
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.close_connection = True
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any], extra: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Cache-Control": "no-store"}
        if extra:
            headers.update(extra)
        self._send_bytes(status, body, "application/json; charset=utf-8", headers)

    def _host_ok(self) -> bool:
        return self.headers.get("Host", "") in self.srv.allowed_hosts

    def _cookie_session_ok(self) -> bool:
        raw = self.headers.get("Cookie", "")
        if not raw:
            return False
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except Exception:
            return False
        morsel = jar.get("tuji_session")
        if not morsel:
            return False
        return hmac.compare_digest(morsel.value, self.srv.session_token)

    def _api_authorized(self) -> bool:
        hdr = self.headers.get("X-Tuji-Token", "")
        header_ok = bool(hdr) and hmac.compare_digest(hdr, self.srv.startup_token)
        return header_ok or self._cookie_session_ok()

    def _read_json_body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as e:
            raise ValidationError("Content-Length 无效") from e
        if length <= 0:
            raise ValidationError("请求体不能为空")
        if length > 64 * 1024:
            raise AppError("PAYLOAD_TOO_LARGE", "请求体过大（上限 64KB）", status=413)
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            raise ValidationError("请求体必须是合法 UTF-8 JSON", code="INVALID_JSON") from e
        if not isinstance(data, dict):
            raise ValidationError("请求 JSON 必须是对象", code="INVALID_JSON")
        return data

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_HEAD(self) -> None:
        self._dispatch("GET")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        try:
            if not self._host_ok():
                raise UnauthorizedError("非法 Host 头访问已被拒绝")
            parsed = urlparse(self.path)
            path = parsed.path

            if path.startswith("/api/"):
                self._handle_api(method, path, parse_qs(parsed.query))
                return
            if path.startswith("/img/"):
                if method != "GET":
                    raise AppError("METHOD_NOT_ALLOWED", "图片接口只支持 GET", status=405)
                if not self._api_authorized():
                    raise UnauthorizedError()
                self._serve_thumb(path, parse_qs(parsed.query))
                return

            if method != "GET":
                raise AppError("METHOD_NOT_ALLOWED", "该页面路径不支持此方法", status=405)

            if path in {"/", "/index.html"}:
                qs = parse_qs(parsed.query)
                token_values = qs.get("token", [])
                if token_values and hmac.compare_digest(token_values[0], self.srv.startup_token):
                    cookie = f"tuji_session={self.srv.session_token}; HttpOnly; SameSite=Strict; Path=/"
                    self._send_bytes(302, b"", "text/plain", {"Location": "/", "Set-Cookie": cookie})
                    return
                if not self._cookie_session_ok():
                    raise UnauthorizedError()
                self._serve_static("index.html")
                return

            if path.startswith(("/css/", "/js/")) or path == "/favicon.ico":
                if not self._cookie_session_ok():
                    raise UnauthorizedError()
                if path == "/favicon.ico":
                    self._send_bytes(204, b"", "image/x-icon", {"Cache-Control": "private, max-age=3600"})
                    return
                self._serve_static(path.lstrip("/"))
                return

            raise NotFoundError()

        except AppError as e:
            try:
                self._send_json(e.status, e.to_dict())
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        except Exception:
            self.srv.ctx.logger.error("未处理的服务端异常", exc_info=True)
            err = AppError("INTERNAL_ERROR", "服务器内部错误，请稍后重试", status=500, retryable=True)
            try:
                self._send_json(500, err.to_dict())
            except Exception:
                self.close_connection = True

    # ---------------- 图片流 ----------------
    def _serve_thumb(self, path: str, qs: dict[str, list[str]]) -> None:
        if path.startswith("/img/game/"):
            self._serve_game_cover(path)
            return
        if path.startswith("/img/relink/"):
            ctx = self.srv.ctx
            token = path[len("/img/relink/") :].strip("/")
            if not ctx.dedup or not token:
                raise NotFoundError("候选缩略图凭证不存在")
            entry = ctx.dedup.get_relink_candidate(token)
            cand_abs = str(entry["abs_path"])
            with ctx.db.connect() as conn:
                srow = conn.execute(
                    "SELECT root_path FROM source WHERE id=(SELECT source_id FROM file_location WHERE id=?)",
                    (int(entry["location_id"]),),
                ).fetchone()
            root_real = real_path(str(srow["root_path"])) if srow else ""
            if not root_real or not is_within(cand_abs, root_real):
                raise UnauthorizedError("候选路径超出授权来源目录范围")
            if not os.path.isfile(cand_abs):
                raise AppError("FILE_MISSING", "候选文件已不在磁盘上", status=410)
            st_c = os.stat(cand_abs)
            try:
                thumb_file, mime = ctx.thumbs.for_location_path(cand_abs, int(st_c.st_mtime_ns), 256)
            except ImageRejectError as e:
                raise AppError("THUMB_DECODE_FAILED", e.detail, status=422) from e
            self._send_bytes(
                200,
                thumb_file.read_bytes(),
                mime,
                {"Cache-Control": "private, max-age=120"},
            )
            return
        parts = path.strip("/").split("/")
        if (
            len(parts) != 3
            or parts[0] != "img"
            or not parts[1].isdigit()
            or parts[2] not in ("thumb", "full")
        ):
            raise NotFoundError("图片地址格式不正确")
        loc_id = int(parts[1])
        is_full = parts[2] == "full"
        try:
            size = int(qs.get("size", ["256"])[0])
        except ValueError as e:
            raise ValidationError("缩略图尺寸参数非法") from e
        if not is_full and size not in (256, 1024):
            raise ValidationError("缩略图尺寸只支持 256 或 1024")

        ctx = self.srv.ctx
        with ctx.db.connect() as conn:
            row = conn.execute(
                "SELECT fl.abs_path, fl.mtime_ns, fl.online, s.status AS source_status, s.root_path "
                "FROM file_location fl JOIN image im ON im.id=fl.image_id "
                "JOIN source s ON s.id=fl.source_id WHERE fl.id=? AND im.status='active'",
                (loc_id,),
            ).fetchone()
        if row is None:
            raise NotFoundError("该图片索引不存在或已移除")
        abs_path = str(row["abs_path"])
        if not is_within(abs_path, real_path(str(row["root_path"]))):
            raise UnauthorizedError("文件路径超出授权来源目录范围")
        if is_full:
            if not os.path.isfile(abs_path):
                raise AppError("FILE_MISSING", "原文件已被移动或删除", status=410)
            try:
                st_full = os.stat(abs_path)
            except OSError as e:
                raise AppError("SOURCE_OFFLINE", "原图暂时无法读取", status=503, retryable=True) from e
            if st_full.st_size <= 0 or st_full.st_size > 120 * 1024 * 1024:
                raise AppError("IMAGE_TOO_LARGE_STREAM", "原图文件为空或超过 120MB 流式保护上限", status=413)
            ext = os.path.splitext(abs_path)[1].lower()
            full_mime = "image/png" if ext == ".png" else "image/jpeg"
            f_etag = f'"full_{int(st_full.st_mtime_ns)}_{st_full.st_size}"'
            if self.headers.get("If-None-Match", "") == f_etag:
                self._send_bytes(
                    304, b"", full_mime, {"ETag": f_etag, "Cache-Control": "private, max-age=300"}
                )
                return
            try:
                full_bytes = Path(abs_path).read_bytes()
            except OSError as e:
                raise AppError(
                    "SOURCE_OFFLINE", "原图读取失败或磁盘暂时离线", status=503, retryable=True
                ) from e
            self._send_bytes(
                200, full_bytes, full_mime, {"Cache-Control": "private, max-age=300", "ETag": f_etag}
            )
            return
        if int(row["online"]) != 1 or str(row["source_status"]) in {"offline", "missing"}:
            raise AppError(
                "SOURCE_OFFLINE", "原图所在位置或磁盘暂时离线，稍后可刷新重试", status=503, retryable=True
            )

        try:
            thumb_file, mime = ctx.thumbs.for_location_path(abs_path, int(row["mtime_ns"]), size)
        except ImageRejectError as e:
            raise AppError("THUMB_DECODE_FAILED", e.detail, status=422) from e

        etag = f'"{abs_path.__hash__() & 0xFFFFFFFF:x}_{int(row["mtime_ns"])}_{size}"'
        if self.headers.get("If-None-Match", "") == etag:
            self._send_bytes(304, b"", mime, {"ETag": etag, "Cache-Control": "private, max-age=3600"})
            return
        self._send_bytes(
            200,
            thumb_file.read_bytes(),
            mime,
            {"Cache-Control": "private, max-age=3600", "ETag": etag},
        )

    def _serve_game_cover(self, path: str) -> None:
        parts = path.strip("/").split("/")
        if (
            len(parts) != 4
            or parts[0] != "img"
            or parts[1] != "game"
            or not parts[2].isdigit()
            or parts[3] != "cover"
        ):
            raise NotFoundError("游戏封面地址格式不正确")
        ctx = self.srv.ctx
        if ctx.games is None:
            raise NotFoundError("游戏服务未就绪")
        cover = ctx.games.cover_path_for_game(int(parts[2]))
        if cover is None:
            raise NotFoundError("该游戏暂无本地封面缓存")
        try:
            st = cover.stat()
            data = cover.read_bytes()
        except OSError as e:
            raise AppError("COVER_UNAVAILABLE", "本地封面暂时无法读取", status=503) from e
        etag = f'"cov_{int(st.st_mtime_ns)}_{st.st_size}"'
        if self.headers.get("If-None-Match", "") == etag:
            self._send_bytes(304, b"", "image/jpeg", {"ETag": etag, "Cache-Control": "private, max-age=3600"})
            return
        self._send_bytes(
            200,
            data,
            "image/jpeg",
            {"Cache-Control": "private, max-age=3600", "ETag": etag},
        )

    # ---------------- JSON API ----------------
    def _handle_api(self, method: str, path: str, qs: dict[str, list[str]]) -> None:
        if not self._api_authorized():
            raise UnauthorizedError()
        ctx = self.srv.ctx

        if path == "/api/health" and method == "GET":
            self._send_json(
                200,
                {
                    "ok": True,
                    "data": {
                        "status": "ok",
                        "app_name": APP_NAME,
                        "version": __version__,
                        "pid": os.getpid(),
                        "uptime_sec": round(time.time() - ctx.started_at, 2),
                        "db_ok": ctx.db.check_health(),
                    },
                },
            )
            return
        if path == "/api/bootstrap" and method == "GET":
            ctx.bootstrap_hits += 1
            self._send_json(200, {"ok": True, "data": ctx.bootstrap()})
            return
        if path == "/api/settings" and method == "GET":
            ctx.settings_read_hits += 1
            self._send_json(200, {"ok": True, "data": ctx.settings.get_all()})
            return
        if path == "/api/settings" and method == "PATCH":
            body = self._read_json_body()
            if ctx.backup is not None and "backup_dir" in body:
                bd_val = body["backup_dir"]
                if isinstance(bd_val, str) and bd_val.strip():
                    ctx.backup.ensure_writable_dir(bd_val.strip())
            updated = ctx.settings.update(body)
            # DEC-037：缓存上限调小后立即执行 LRU 淘汰，不等下一次扫描批次
            if "cache_limit_mb" in body and ctx.thumbs is not None:
                try:
                    ctx.thumbs.enforce_budget()
                except Exception as e:
                    ctx.logger.warning("保存缓存上限后立即执行 LRU 淘汰失败：%s", type(e).__name__)
            self._send_json(200, {"ok": True, "data": updated})
            return
        if path == "/api/settings/reset" and method == "POST":
            self._send_json(200, {"ok": True, "data": ctx.settings.reset()})
            return
        if path == "/api/storage" and method == "GET":
            self._send_json(200, {"ok": True, "data": ctx.storage_summary()})
            return
        if path == "/api/cache/clear" and method == "POST":
            freed = ctx.thumbs.clear_cache() if ctx.thumbs else 0
            self._send_json(
                200,
                {
                    "ok": True,
                    "data": {
                        "freed_bytes": freed,
                        "cache_bytes": ctx.thumbs.cache_bytes() if ctx.thumbs else 0,
                    },
                },
            )
            return

        if path == "/api/scan" and method == "POST":
            cl = int(self.headers.get("Content-Length", "0") or 0)
            body = self._read_json_body() if cl > 0 else {}
            src_id = body.get("source_id")
            if src_id is not None and (type(src_id) is not int):
                raise ValidationError("source_id 必须为整数或 null")
            tid = ctx.scanner.schedule(source_id=src_id, kind="manual")
            self._send_json(200, {"ok": True, "data": {"task_id": tid}})
            return

        # ---------- 来源目录管理 ----------
        if path == "/api/sources" and method == "GET":
            self._send_json(200, {"ok": True, "data": {"sources": ctx.sources.list_all(ctx.watching_map())}})
            return
        if path == "/api/sources" and method == "POST":
            body = self._read_json_body()
            if not isinstance(body.get("kind"), str) or not isinstance(body.get("root_path"), str):
                raise ValidationError("必须提供 kind（snipaste/steam）与 root_path 字符串")
            s = ctx.sources.add_source(
                body["kind"],
                body["root_path"],
                body.get("label") if isinstance(body.get("label"), str) else None,
            )
            if body.get("manifest_dirs") and ctx.games is not None:
                ctx.games.add_manifest_dirs(body["manifest_dirs"])
            if callable(ctx.sync_watches_fn):
                ctx.sync_watches_fn()
            task_id = ctx.scanner.schedule(source_id=int(s["id"]), kind="add_source") if ctx.scanner else None
            self._send_json(200, {"ok": True, "data": {"source": s, "task_id": task_id}})
            return
        if path == "/api/sources/choose-directory" and method == "POST":
            # 弹出系统原生文件夹选择器（由用户现场点击）；取消返回 path=null 供手输兜底
            chosen = ctx.choose_folder_fn() if callable(ctx.choose_folder_fn) else None
            self._send_json(200, {"ok": True, "data": {"path": chosen}})
            return

        if path == "/api/sources/discover" and method == "POST":
            if ctx.discovery is None:
                raise AppError("INTERNAL_ERROR", "来源发现服务未就绪", status=500)
            res = ctx.discovery.discover()
            self._send_json(200, {"ok": True, "data": res})
            return

        if path.startswith("/api/sources/"):
            rest = path[len("/api/sources/") :].strip("/")
            seg = rest.split("/")
            if seg[0].isdigit():
                sid = int(seg[0])
                if len(seg) == 1 and method == "PATCH":
                    s = ctx.sources.update_source(sid, self._read_json_body())
                    if callable(ctx.sync_watches_fn):
                        ctx.sync_watches_fn()
                    self._send_json(200, {"ok": True, "data": s})
                    return
                if len(seg) == 1 and method == "DELETE":
                    if not callable(ctx.remove_source_safe_fn):
                        raise AppError("INTERNAL_ERROR", "来源移除服务未就绪", status=500)
                    res = ctx.remove_source_safe_fn(sid)
                    self._send_json(200, {"ok": True, "data": res})
                    return
                if len(seg) == 2 and seg[1] == "scan" and method == "POST":
                    tid = ctx.scanner.schedule(source_id=sid, kind="manual")
                    self._send_json(200, {"ok": True, "data": {"task_id": tid}})
                    return
                if len(seg) == 2 and seg[1] == "binding" and method == "POST":
                    if ctx.games is None:
                        raise AppError("INTERNAL_ERROR", "游戏归属服务未就绪", status=500)
                    body = self._read_json_body()
                    ctx.games.set_source_binding(sid, body.get("steam_appid"), body.get("custom_game_name"))
                    if callable(ctx.sync_watches_fn):
                        ctx.sync_watches_fn()
                    updated_s = ctx.sources.get(sid)
                    # 归属变更后主动触发一次轻量增量（补齐可能尚未入库的新绑定目录文件）
                    tid = ctx.scanner.schedule(source_id=sid, kind="manual") if ctx.scanner else None
                    self._send_json(200, {"ok": True, "data": {"source": updated_s, "task_id": tid}})
                    return

        # ---------- 游戏聚合与别名（P06） ----------
        if path == "/api/games" and method == "GET":
            if ctx.games is None:
                raise AppError("INTERNAL_ERROR", "游戏服务未就绪", status=500)
            self._send_json(200, {"ok": True, "data": {"games": ctx.games.list_games()}})
            return
        if path.startswith("/api/games/") and method == "PATCH":
            rest_g = path[len("/api/games/") :].strip("/")
            if not rest_g.isdigit():
                raise NotFoundError("游戏地址格式不正确")
            if ctx.games is None:
                raise AppError("INTERNAL_ERROR", "游戏服务未就绪", status=500)
            body = self._read_json_body()
            if "custom_alias" not in body:
                raise ValidationError("必须提供 custom_alias 字段（空字符串表示清除别名）")
            g = ctx.games.set_alias(int(rest_g), body.get("custom_alias"))
            self._send_json(200, {"ok": True, "data": g})
            return

        # ---------- 图库查询（游标分页） ----------
        if path == "/api/images" and method == "GET":
            try:
                limit = min(200, max(1, int(qs.get("limit", ["100"])[0])))
            except ValueError as e:
                raise ValidationError("limit 参数必须是整数") from e
            base_clauses = ["fl.online=1", "im.status='active'", "s.enabled=1"]
            base_params: list[Any] = []
            src_filter = qs.get("source_id", [None])[0]
            if src_filter is not None:
                if not str(src_filter).isdigit():
                    raise ValidationError("source_id 必须是整数")
                base_clauses.append("fl.source_id=?")
                base_params.append(int(str(src_filter)))
            game_filter = qs.get("game_id", [None])[0]
            if game_filter is not None:
                if not str(game_filter).isdigit():
                    raise ValidationError("game_id 必须是整数")
                base_clauses.append("im.game_id=?")
                base_params.append(int(str(game_filter)))
            kind_filter = qs.get("kind", [None])[0]
            if kind_filter is not None:
                if kind_filter not in {"snipaste", "steam"}:
                    raise ValidationError("kind 参数只能是 snipaste 或 steam")
                base_clauses.append("s.kind=?")
                base_params.append(kind_filter)
            fav_filter = qs.get("favorite", [None])[0]
            if fav_filter is not None:
                if fav_filter in ("1", "true"):
                    base_clauses.append("im.is_favorite=1")
                elif fav_filter in ("0", "false"):
                    base_clauses.append("im.is_favorite=0")
                else:
                    raise ValidationError("favorite 参数只能是 1 或 0")
            # P09 简单搜索：关键词（文件名/游戏名/别名，LIKE 通配符转义防误配）与日期范围（YYYY-MM-DD 本地日）
            q_raw = qs.get("q", [None])[0]
            if q_raw is not None:
                q_clean = str(q_raw).strip()[:100]
                if q_clean:
                    escaped = q_clean.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    like_pat = f"%{escaped}%"
                    like_sqls = [
                        "fl.abs_path LIKE ? ESCAPE '\\'",
                        "g.custom_alias LIKE ? ESCAPE '\\'",
                        "g.resolved_name LIKE ? ESCAPE '\\'",
                    ]
                    like_params: list[Any] = [like_pat, like_pat, like_pat]
                    if q_clean.isdigit():
                        like_sqls.append("g.appid = ?")
                        like_params.append(int(q_clean))
                    base_clauses.append("(" + " OR ".join(like_sqls) + ")")
                    base_params.extend(like_params)
            df_raw = qs.get("date_from", [None])[0]
            dt_raw = qs.get("date_to", [None])[0]
            if df_raw or dt_raw:
                ts_from = None
                ts_to_excl = None
                try:
                    if df_raw:
                        ts_from = int(time.mktime(datetime.strptime(df_raw[:10], "%Y-%m-%d").timetuple()))
                    if dt_raw:
                        next_day = datetime.strptime(dt_raw[:10], "%Y-%m-%d").timestamp() + 86400
                        ts_to_excl = int(next_day)
                except ValueError as e:
                    raise ValidationError("日期范围格式必须是 YYYY-MM-DD", code="INVALID_DATE_FILTER") from e
                if ts_from is not None:
                    base_clauses.append("im.sort_time >= ?")
                    base_params.append(ts_from)
                if ts_to_excl is not None:
                    base_clauses.append("im.sort_time < ?")
                    base_params.append(ts_to_excl)
            base_where = " AND ".join(base_clauses)
            from_sql = (
                "FROM file_location fl JOIN image im ON im.id=fl.image_id JOIN source s ON s.id=fl.source_id "
                "LEFT JOIN game g ON g.id=im.game_id"
            )

            page_clauses = list(base_clauses)
            page_params: list[Any] = list(base_params)
            cursor = qs.get("cursor", [None])[0]
            if cursor:
                try:
                    st_part, id_part = cursor.split("_", 1)
                    cursor_pair = (int(st_part), int(id_part))
                except ValueError as e:
                    raise ValidationError("分页游标格式无效") from e
                page_clauses.append("(im.sort_time < ? OR (im.sort_time = ? AND fl.id < ?))")
                page_params.extend([cursor_pair[0], cursor_pair[0], cursor_pair[1]])

            with ctx.db.connect() as conn:
                agg_row = conn.execute(
                    f"SELECT COUNT(*) AS n, COALESCE(SUM(fl.file_size), 0) AS b {from_sql} WHERE {base_where}",
                    base_params,
                ).fetchone()
                total = int(agg_row["n"])
                total_bytes = int(agg_row["b"] or 0)
                rows = conn.execute(
                    f"SELECT fl.id AS loc_id, fl.abs_path, fl.file_size, fl.mtime_ns, "
                    f"im.id AS image_id, im.width, im.height, im.format, im.sort_time, im.time_source, im.ctime, im.is_favorite, im.thumb_stamp, im.game_id, "
                    f"g.appid AS game_appid, g.resolved_name AS game_resolved_name, g.custom_alias AS game_custom_alias, fl.steam_account_id, "
                    f"s.id AS source_id, s.label AS source_label, s.kind AS source_kind "
                    f"{from_sql} WHERE {' AND '.join(page_clauses)} "
                    f"ORDER BY im.sort_time DESC, fl.id DESC LIMIT ?",
                    [*page_params, limit + 1],
                ).fetchall()

            items = []
            for r in rows[:limit]:
                stamp = int(r["thumb_stamp"] or int(r["mtime_ns"]) // 1_000_000)
                items.append(
                    {
                        "location_id": int(r["loc_id"]),
                        "image_id": int(r["image_id"]),
                        "title": os.path.basename(str(r["abs_path"])),
                        "source_id": int(r["source_id"]),
                        "source_label": str(r["source_label"]),
                        "source_kind": str(r["source_kind"]),
                        "width": int(r["width"]),
                        "height": int(r["height"]),
                        "format": str(r["format"]),
                        "sort_time": int(r["sort_time"]),
                        "time_source": str(r["time_source"]),
                        "ctime": r["ctime"],
                        "file_size": int(r["file_size"]),
                        "is_favorite": bool(r["is_favorite"]),
                        "game_id": int(r["game_id"]) if r["game_id"] is not None else None,
                        "game_name": (
                            r["game_custom_alias"]
                            or r["game_resolved_name"]
                            or (f"未知游戏 ({r['game_appid']})" if r["game_appid"] is not None else None)
                        ),
                        "steam_account_id": r["steam_account_id"],
                        "thumb_url": f"/img/{int(r['loc_id'])}/thumb?size=256&v={stamp}",
                    }
                )
            next_cursor = None
            if len(rows) > limit and items:
                last = items[-1]
                next_cursor = f"{last['sort_time']}_{last['location_id']}"
            self._send_json(
                200,
                {
                    "ok": True,
                    "data": {
                        "items": items,
                        "next_cursor": next_cursor,
                        "total": total,
                        "total_bytes": total_bytes,
                    },
                },
            )
            return

        if path.startswith("/api/images/") and path.endswith("/favorite") and method == "POST":
            loc_part = path[len("/api/images/") : -len("/favorite")].strip("/")
            if not loc_part.isdigit():
                raise NotFoundError("图片位置 ID 不合法")
            body = self._read_json_body()
            fav = body.get("is_favorite")
            if type(fav) is not bool:
                raise ValidationError("is_favorite 必须为布尔值 true/false", code="INVALID_FAVORITE_FLAG")
            with ctx.db.connect() as conn:
                row = conn.execute(
                    "SELECT fl.image_id AS image_id FROM file_location fl JOIN image im ON im.id=fl.image_id "
                    "WHERE fl.id=? AND im.status='active'",
                    (int(loc_part),),
                ).fetchone()
                if row is None:
                    raise NotFoundError("该图片索引不存在或已移除")
                iid = int(row["image_id"])
                conn.execute(
                    "UPDATE image SET is_favorite=?, updated_at=? WHERE id=?",
                    (1 if fav else 0, int(time.time()), iid),
                )
            self._send_json(
                200,
                {"ok": True, "data": {"location_id": int(loc_part), "image_id": iid, "is_favorite": fav}},
            )
            return

        # ---------- 图片详情、安全删除与系统集成（P08 / P09） ----------
        if path.startswith("/api/images/") and path.endswith("/detail") and method == "GET":
            loc_part = path[len("/api/images/") : -len("/detail")].strip("/")
            if not loc_part.isdigit():
                raise NotFoundError("图片位置 ID 不合法")
            row = get_location_context(ctx.db, int(loc_part))
            if row is None or str(row["image_status"]) != "active":
                raise NotFoundError("该图片索引不存在或已移除")
            game_name = (
                row["game_custom_alias"]
                or row["game_resolved_name"]
                or (f"未知游戏 ({row['game_appid']})" if row["game_appid"] is not None else None)
            )
            self._send_json(
                200,
                {
                    "ok": True,
                    "data": {
                        "location_id": int(row["location_id"]),
                        "image_id": int(row["image_id"]),
                        "title": os.path.basename(str(row["abs_path"])),
                        "abs_path": str(row["abs_path"]),
                        "width": int(row["width"]),
                        "height": int(row["height"]),
                        "format": str(row["format"]),
                        "file_size": int(row["file_size"] or 0),
                        "sort_time": int(row["sort_time"]),
                        "time_source": str(row["time_source"]),
                        "ctime": row["ctime"],
                        "is_favorite": bool(row["is_favorite"]),
                        "source_id": int(row["source_id"]),
                        "source_label": str(row["source_label"]),
                        "source_kind": str(row["source_kind"]),
                        "source_status": str(row["source_status"]),
                        "game_id": int(row["game_id"]) if row["game_id"] is not None else None,
                        "game_name": game_name,
                        "online": bool(row["online"]),
                        "thumb_url": f"/img/{int(row['location_id'])}/thumb?size=256",
                        "full_url": f"/img/{int(row['location_id'])}/full",
                    },
                },
            )
            return

        if path.startswith("/api/images/") and path.endswith("/delete/preflight") and method == "POST":
            if ctx.trash is None:
                raise AppError("INTERNAL_ERROR", "删除守卫服务未就绪", status=500)
            loc_part = path[len("/api/images/") : -len("/delete/preflight")].strip("/")
            if not loc_part.isdigit():
                raise NotFoundError("图片位置 ID 不合法")
            pf = ctx.trash.preflight(int(loc_part))
            self._send_json(200, {"ok": True, "data": pf})
            return

        if path.startswith("/api/images/") and path.endswith("/delete/confirm") and method == "POST":
            if ctx.trash is None:
                raise AppError("INTERNAL_ERROR", "删除守卫服务未就绪", status=500)
            loc_part = path[len("/api/images/") : -len("/delete/confirm")].strip("/")
            if not loc_part.isdigit():
                raise NotFoundError("图片位置 ID 不合法")
            body = self._read_json_body()
            res = ctx.trash.execute(
                loc_part and int(loc_part), body.get("delete_token"), body.get("confirmed")
            )
            self._send_json(200, {"ok": True, "data": res})
            return

        if (
            path in ("/api/actions/reveal", "/api/actions/open", "/api/actions/copy-image")
            and method == "POST"
        ):
            body = self._read_json_body()
            loc_id = body.get("location_id")
            if type(loc_id) is not int:
                raise ValidationError("location_id 必须为整数")
            if path.endswith("/reveal"):
                res = reveal_in_explorer(ctx.db, loc_id)
            elif path.endswith("/copy-image"):
                from .clipboard_image import copy_image_to_clipboard

                res = copy_image_to_clipboard(ctx.db, int(loc_id))
            else:
                res = open_with_default_app(ctx.db, loc_id)
            self._send_json(200, {"ok": True, "data": res})
            return

        # ---------- P11 备份恢复、后台重建缩略图与关于/诊断（DEC-037） ----------
        if path == "/api/cache/rebuild-thumbs" and method == "POST":
            if ctx.backup is None:
                raise AppError("INTERNAL_ERROR", "数据保护服务未就绪", status=500)
            self._send_json(200, {"ok": True, "data": ctx.backup.start_rebuild_thumbs()})
            return

        if path == "/api/backups" and method == "GET":
            if ctx.backup is None:
                raise AppError("INTERNAL_ERROR", "数据保护服务未就绪", status=500)
            self._send_json(200, {"ok": True, "data": ctx.backup.list_backups()})
            return

        if path == "/api/backups/create" and method == "POST":
            if ctx.backup is None:
                raise AppError("INTERNAL_ERROR", "数据保护服务未就绪", status=500)
            self._send_json(200, {"ok": True, "data": ctx.backup.create_backup("manual")})
            return

        if path == "/api/backups/export-metadata" and method == "POST":
            if ctx.backup is None:
                raise AppError("INTERNAL_ERROR", "数据保护服务未就绪", status=500)
            self._send_json(200, {"ok": True, "data": ctx.backup.export_metadata()})
            return

        if path == "/api/backups/reveal" and method == "POST":
            if ctx.backup is None:
                raise AppError("INTERNAL_ERROR", "数据保护服务未就绪", status=500)
            body = self._read_json_body()
            name = body.get("name")
            cat = body.get("category")
            if not isinstance(name, str) or not isinstance(cat, str):
                raise ValidationError("name 与 category 必须为字符串")
            self._send_json(200, {"ok": True, "data": ctx.backup.reveal_artifact(name, cat)})
            return

        if path == "/api/backups/preview-restore" and method == "POST":
            if ctx.backup is None:
                raise AppError("INTERNAL_ERROR", "数据保护服务未就绪", status=500)
            body = self._read_json_body()
            name = body.get("name")
            if not isinstance(name, str):
                raise ValidationError("name 必须为备份文件名")
            self._send_json(200, {"ok": True, "data": ctx.backup.preview_restore(name)})
            return

        if path == "/api/backups/restore" and method == "POST":
            if ctx.backup is None:
                raise AppError("INTERNAL_ERROR", "数据保护服务未就绪", status=500)
            body = self._read_json_body()
            name = body.get("name")
            if not isinstance(name, str):
                raise ValidationError("name 必须为备份文件名")
            if body.get("confirmed") is not True:
                raise AppError(
                    "RESTORE_NOT_CONFIRMED", "恢复数据库需要明确确认（confirmed=true），已取消", status=400
                )
            self._send_json(200, {"ok": True, "data": ctx.backup.restore_backup(name)})
            return

        if path == "/api/about" and method == "GET":
            from .about import get_about_info

            self._send_json(200, {"ok": True, "data": get_about_info()})
            return

        if path == "/api/diagnostics" and method == "GET":
            from .about import build_diagnostics

            self._send_json(
                200, {"ok": True, "data": build_diagnostics(ctx.db, ctx.paths, ctx.thumbs, ctx.tasks)}
            )
            return

        if path == "/api/diagnostics/export" and method == "POST":
            from .about import build_diagnostics

            diag = build_diagnostics(ctx.db, ctx.paths, ctx.thumbs, ctx.tasks)
            d = ctx.backup.export_dir() if ctx.backup is not None else (ctx.paths.data_dir / "exports")
            d.mkdir(parents=True, exist_ok=True)
            fname = f"tuji_diagnostics_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
            out = d / fname
            out.write_text(json.dumps(diag, ensure_ascii=False, indent=2), encoding="utf-8")
            self._send_json(
                200,
                {
                    "ok": True,
                    "data": {
                        "filename": fname,
                        "path": str(out),
                        "size_bytes": int(out.stat().st_size),
                    },
                },
            )
            return

        # ---------- P10 完全重复整理、空间统计与失效重关联（DEC-035） ----------
        if path == "/api/dedup/scan" and method == "POST":
            if ctx.dedup is None:
                raise AppError("INTERNAL_ERROR", "整理服务未就绪", status=500)
            self._send_json(200, {"ok": True, "data": ctx.dedup.start_scan()})
            return

        if path == "/api/dedup/report" and method == "GET":
            if ctx.dedup is None:
                raise AppError("INTERNAL_ERROR", "整理服务未就绪", status=500)
            self._send_json(200, {"ok": True, "data": ctx.dedup.get_report()})
            return

        if path == "/api/dedup/preflight" and method == "POST":
            if ctx.dedup is None:
                raise AppError("INTERNAL_ERROR", "整理服务未就绪", status=500)
            body = self._read_json_body()
            self._send_json(200, {"ok": True, "data": ctx.dedup.preflight_batch(body.get("selections"))})
            return

        if path == "/api/dedup/confirm" and method == "POST":
            if ctx.dedup is None:
                raise AppError("INTERNAL_ERROR", "整理服务未就绪", status=500)
            body = self._read_json_body()
            self._send_json(
                200,
                {
                    "ok": True,
                    "data": ctx.dedup.confirm_batch(body.get("items"), body.get("confirmed")),
                },
            )
            return

        if path == "/api/maintenance/stats" and method == "GET":
            if ctx.dedup is None:
                raise AppError("INTERNAL_ERROR", "整理服务未就绪", status=500)
            self._send_json(200, {"ok": True, "data": ctx.dedup.space_stats(ctx.storage_summary())})
            return

        if path == "/api/maintenance/missing" and method == "GET":
            if ctx.dedup is None:
                raise AppError("INTERNAL_ERROR", "整理服务未就绪", status=500)
            self._send_json(200, {"ok": True, "data": ctx.dedup.get_missing()})
            return

        if path == "/api/maintenance/relink/preview" and method == "POST":
            if ctx.dedup is None:
                raise AppError("INTERNAL_ERROR", "整理服务未就绪", status=500)
            body = self._read_json_body()
            loc_id = body.get("location_id")
            if type(loc_id) is not int:
                raise ValidationError("location_id 必须为整数")
            self._send_json(200, {"ok": True, "data": ctx.dedup.preview_relink(int(loc_id))})
            return

        if path == "/api/maintenance/relink/confirm" and method == "POST":
            if ctx.dedup is None:
                raise AppError("INTERNAL_ERROR", "整理服务未就绪", status=500)
            body = self._read_json_body()
            loc_id = body.get("location_id")
            tok = body.get("candidate_token")
            if type(loc_id) is not int or not isinstance(tok, str) or not tok:
                raise ValidationError("location_id 必须为整数，candidate_token 必须为非空字符串")
            self._send_json(200, {"ok": True, "data": ctx.dedup.confirm_relink(int(loc_id), tok)})
            return

        # ---------- 任务进度与取消 ----------
        if path == "/api/tasks/active" and method == "GET":
            rev = int(getattr(ctx.scanner, "library_rev", 0)) if ctx.scanner is not None else 0
            self._send_json(
                200,
                {
                    "ok": True,
                    "data": {
                        "tasks": ctx.tasks.list_active(),
                        "recent_finished": ctx.tasks.list_recent_finished(),
                        "library_rev": rev,
                    },
                },
            )
            return
        if path.startswith("/api/tasks/"):
            rest = path[len("/api/tasks/") :].strip("/")
            seg = rest.split("/")
            tid = seg[0]
            if len(seg) == 1 and method == "GET":
                t = ctx.tasks.get(tid)
                with ctx.db.connect() as conn:
                    issues = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT file_name, reason_code, detail FROM scan_issue WHERE task_id=? ORDER BY id LIMIT 50",
                            (tid,),
                        ).fetchall()
                    ]
                self._send_json(200, {"ok": True, "data": {**t, "issues": issues}})
                return
            if len(seg) == 2 and seg[1] == "cancel" and method == "POST":
                self._send_json(200, {"ok": True, "data": ctx.scanner.cancel(tid)})
                return

        if path == "/api/issues" and method == "GET":
            with ctx.db.connect() as conn:
                issues = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT task_id, file_name, reason_code, detail, created_at FROM scan_issue ORDER BY id DESC LIMIT 30"
                    ).fetchall()
                ]
            self._send_json(200, {"ok": True, "data": {"issues": issues}})
            return

        if path == "/api/shutdown" and method == "POST":
            hdr = self.headers.get("X-Tuji-Token", "")
            if not hdr or not hmac.compare_digest(hdr, self.srv.startup_token):
                raise UnauthorizedError("停止服务需要有效的控制令牌")
            cb = ctx.stop_callback
            self._send_json(200, {"ok": True, "data": {"stopping": True}})
            if callable(cb):
                threading.Thread(target=cb, daemon=True).start()
            return

        if path.split("/")[2] in {
            "health",
            "bootstrap",
            "settings",
            "storage",
            "shutdown",
            "sources",
            "images",
            "tasks",
            "issues",
            "cache",
        }:
            raise AppError("METHOD_NOT_ALLOWED", "接口不支持此请求方法", status=405)

        raise NotFoundError()

    def _serve_static(self, rel: str) -> None:
        root = self.srv.web_root.resolve()
        target = (root / rel).resolve()
        try:
            if os.path.commonpath([str(root), str(target)]) != str(root):
                raise NotFoundError()
        except ValueError as e:
            raise NotFoundError() from e
        if not target.is_file():
            raise NotFoundError()
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if target.suffix in {".html", ".css", ".js", ".svg"}:
            ctype = f"{ctype}; charset=utf-8"
        cache = "no-cache" if target.suffix == ".html" else "private, max-age=60"
        self._send_bytes(HTTPStatus.OK, target.read_bytes(), ctype, {"Cache-Control": cache})


class AppServer:
    def __init__(self, ctx: AppContext, port: int = 0) -> None:
        self.ctx = ctx
        self.httpd = TujiHTTPServer(("127.0.0.1", port), ctx)
        self._thread: threading.Thread | None = None
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/"
        self.token_url = f"{self.url}?token={ctx.startup_token}"
        ctx.stop_callback = self.stop

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self.httpd.serve_forever, name="tuji-http", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        if self._thread and self._thread.is_alive() and threading.current_thread() != self._thread:
            self._thread.join(timeout=3.0)
