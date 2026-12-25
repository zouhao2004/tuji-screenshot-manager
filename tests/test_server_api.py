import http.client
import http.cookiejar
import json
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tuji.runtime import AppRuntime


@pytest.fixture
def rt(tmp_path: Path) -> Iterator[AppRuntime]:
    runtime = AppRuntime(data_dir=tmp_path / "data", port=0).start()
    yield runtime
    runtime.stop()


def raw_request(
    port: int,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any], http.client.HTTPResponse]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    hdrs = dict(headers or {})
    payload = None
    if body is not None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
        hdrs["Content-Length"] = str(len(payload))
    conn.request(method, path, body=payload, headers=hdrs)
    resp = conn.getresponse()
    data = resp.read()
    ct = resp.getheader("Content-Type", "")
    parsed: dict[str, Any] = {}
    if "application/json" in ct and data:
        parsed = json.loads(data.decode("utf-8"))
    conn.close()
    return resp.status, parsed if parsed else {"_text": data.decode("utf-8", errors="replace")}, resp


def test_api_requires_token_and_valid_host(rt: AppRuntime) -> None:
    st, body, _ = raw_request(rt.port, "GET", "/api/health")
    assert st == 401 and body["ok"] is False and body["error"]["code"] == "UNAUTHORIZED"

    st, body, _ = raw_request(
        rt.port,
        "GET",
        "/api/settings",
        headers={"Host": "evil.example.com", "X-Tuji-Token": rt.startup_token},
    )
    assert st == 401

    st, body, _ = raw_request(rt.port, "GET", "/api/health", headers={"X-Tuji-Token": rt.startup_token})
    assert st == 200 and body["data"]["db_ok"] is True


def test_landing_sets_cookie_and_formal_mode_has_no_mock_library(rt: AppRuntime) -> None:
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    # 未授权直接访问首页拒绝
    with pytest.raises(urllib.error.HTTPError) as ei:
        opener.open(f"{rt.url}", timeout=5)
    assert ei.value.code == 401

    # 带 token 打开后种下 SameSite=Strict + HttpOnly Cookie 并跳转回干净根路径
    resp = opener.open(f"{rt.url}?token={rt.startup_token}", timeout=5)
    html = resp.read().decode("utf-8")
    cookies = list(jar)
    assert len(cookies) == 1 and cookies[0].name == "tuji_session"
    assert cookies[0]._rest.get("HttpOnly") is not None or cookies[0].has_nonstandard_attr("HttpOnly")
    assert cookies[0]._rest.get("SameSite") == "Strict" or cookies[0].has_nonstandard_attr(
        "SameSite", "Strict"
    )

    # 拉取全部正式静态 JS 检查不含模拟图库数据
    js_resp = opener.open(f"{rt.url}js/app.js", timeout=5)
    js_text = js_resp.read().decode("utf-8")
    for text in (html, js_text):
        assert "星港远征" not in text and "雾林回响" not in text and "SAMPLE_DATA" not in text
    assert "<title>图迹</title>" in html


def test_static_path_traversal_and_shutdown_csrf_blocked(rt: AppRuntime) -> None:
    st, _, _ = raw_request(rt.port, "GET", "/js/app.js")
    assert st == 401  # 无会话不能取静态文件

    st, body, _ = raw_request(
        rt.port,
        "GET",
        "/js/%2e%2e/%2e%2e/pyproject.toml",
        headers={"Cookie": f"tuji_session={rt.ctx.session_token}"},
    )
    assert st == 404

    # 使用合法 Cookie 会话但无 X-Tuji-Token 头调用关机接口应被拒绝（防跨站触发停机）
    rt.ctx.logger.info("start shutdown csrf test")
    st, _, _ = raw_request(
        rt.port, "POST", "/api/shutdown", headers={"Cookie": f"tuji_session={rt.ctx.session_token}"}
    )
    assert st == 401


def test_settings_api_crud_and_error_structure(rt: AppRuntime) -> None:
    h = {"X-Tuji-Token": rt.startup_token}
    st, body, _ = raw_request(rt.port, "GET", "/api/settings", headers=h)
    assert st == 200 and body["data"]["theme_choice"] == "light"

    st, body, _ = raw_request(rt.port, "PATCH", "/api/settings", {"theme_choice": "dark"}, h)
    assert st == 200 and body["ok"] is True and body["data"]["theme_choice"] == "dark"

    st, body, _ = raw_request(rt.port, "PATCH", "/api/settings", {"view_mode": "invalid"}, h)
    assert st == 400 and body["ok"] is False and body["error"]["code"] == "INVALID_SETTING"

    st, body, _ = raw_request(rt.port, "GET", "/api/nonexistent", headers=h)
    assert st == 404 and body["ok"] is False and body["error"]["code"] == "NOT_FOUND"

    # 模拟底层存储故障时统一返回 500 错误结构（不抛 HTML 堆栈）
    orig = rt.settings.update

    def boom(_patch: dict[str, Any]) -> dict[str, Any]:
        from tuji.errors import StorageError

        raise StorageError()

    rt.settings.update = boom  # type: ignore[method-assign]
    try:
        st, body, _ = raw_request(rt.port, "PATCH", "/api/settings", {"theme_choice": "dark"}, h)
        assert st == 500 and body["ok"] is False and body["error"]["code"] == "STORAGE_WRITE_FAILED"
    finally:
        rt.settings.update = orig  # type: ignore[method-assign]
