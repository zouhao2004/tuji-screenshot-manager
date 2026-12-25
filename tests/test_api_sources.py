import http.cookiejar
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest
from PIL import Image

from tuji.runtime import AppRuntime


@pytest.fixture
def env(tmp_path: Path) -> Iterator[tuple[AppRuntime, urllib.request.OpenerDirector]]:
    rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False).start()
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    opener.open(rt.token_url, timeout=5).read()
    yield rt, opener
    rt.stop()


def api_json(opener: urllib.request.OpenerDirector, method: str, url: str, body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"} if data else {}, method=method
    )
    with opener.open(req, timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_sources_api_pagination_thumb_auth_and_cache(env) -> None:
    rt, opener = env
    src = rt.paths.data_dir.parent / "分页样本来源"
    src.mkdir()
    for i in range(11):
        Image.new("RGB", (400 + i, 300), (20 * i + 10, 100, 180)).save(src / f"page_{i:02d}.png", "PNG")
    (src / "坏图.jpg").write_bytes(b"bad")

    base = rt.url.rstrip("/")
    st, created = api_json(
        opener,
        "POST",
        f"{base}/api/sources",
        {"kind": "snipaste", "root_path": str(src), "label": "分页测试源"},
    )
    assert st == 200 and created["ok"] is True and created["data"]["task_id"]
    sid = created["data"]["source"]["id"]
    assert rt.scanner.wait_idle(20)

    st, lst = api_json(opener, "GET", f"{base}/api/sources")
    assert lst["data"]["sources"][0]["image_count"] == 11
    assert lst["data"]["sources"][0]["label"] == "分页测试源"

    # 游标分页逐页取，页大小 3，验证不重复不漏
    seen = []
    cursor = None
    while True:
        q = f"limit=3&source_id={sid}" + (f"&cursor={urllib.parse.quote(cursor)}" if cursor else "")
        st, page = api_json(opener, "GET", f"{base}/api/images?{q}")
        assert st == 200 and page["data"]["total"] == 11
        seen.extend(it["location_id"] for it in page["data"]["items"])
        cursor = page["data"]["next_cursor"]
        if not cursor:
            break
    assert len(seen) == 11 and len(set(seen)) == 11

    # 缩略图无会话 Cookie 直接请求 401（用 Token 头或非会话 opener）
    loc_id = seen[0]
    plain = urllib.request.build_opener()  # 不带 Cookie 也不带 Token
    with pytest.raises(urllib.error.HTTPError) as ei:
        plain.open(f"{base}/img/{loc_id}/thumb?size=256")
    assert ei.value.code == 401

    r = opener.open(f"{base}/img/{loc_id}/thumb?size=256", timeout=10)
    body = r.read()
    assert r.status == 200 and r.headers.get_content_type() in {"image/jpeg", "image/png"} and len(body) > 100

    # 改名与启用开关 PATCH
    st, patched = api_json(
        opener, "PATCH", f"{base}/api/sources/{sid}", {"label": "改名后的来源", "watch_enabled": False}
    )
    assert (
        st == 200 and patched["data"]["label"] == "改名后的来源" and patched["data"]["watch_enabled"] is False
    )

    # 清理缩略图缓存：释放字节数非负且原图一张不少
    before_orig = len(list(src.glob("*.png")))
    st, cleared = api_json(opener, "POST", f"{base}/api/cache/clear", {})
    assert st == 200 and cleared["data"]["freed_bytes"] >= 0
    assert len(list(src.glob("*.png"))) == before_orig

    # 移除来源后原图仍在磁盘上
    st, removed = api_json(opener, "DELETE", f"{base}/api/sources/{sid}")
    assert st == 200 and removed["data"]["removed"] is True
    assert src.is_dir() and len(list(src.glob("*.png"))) == before_orig
