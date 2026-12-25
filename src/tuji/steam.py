"""Steam 目录结构识别、Valve KeyValues (VDF/ACF) 只读解析与截图 AppID/账号提取。

纯本地只读、零网络；坏文件或编码异常一律由调用方按回退规则处理，不阻断索引。
"""

import os
from pathlib import Path
from typing import Any

MAX_VDF_BYTES = 4 * 1024 * 1024


class VDFParseError(ValueError):
    """VDF/ACF 文本结构损坏或超限。"""


def _tokenize(text: str) -> list[tuple[str, str]]:
    toks: list[tuple[str, str]] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] not in ("\n", "\r"):
                i += 1
            continue
        if ch in "{}":
            toks.append((ch, ch))
            i += 1
            continue
        if ch == '"':
            i += 1
            buf: list[str] = []
            closed = False
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n and text[i + 1] in ('"', "\\"):
                    buf.append(text[i + 1])
                    i += 2
                    continue
                if c == '"':
                    i += 1
                    closed = True
                    break
                buf.append(c)
                i += 1
            if not closed:
                raise VDFParseError("字符串引号未闭合")
            toks.append(("str", "".join(buf)))
            continue
        # 非引号 token（部分 VDF 允许不带引号的值或键）
        start = i
        while i < n and not text[i].isspace() and text[i] not in '{}"':
            if text[i] == "/" and i + 1 < n and text[i + 1] == "/":
                break
            i += 1
        if i == start:
            raise VDFParseError(f"无法解析位置 {i} 附近的字符")
        toks.append(("str", text[start:i]))
    return toks


def _parse_block(
    toks: list[tuple[str, str]], pos: int, depth: int, closed_required: bool
) -> tuple[dict[str, Any], int]:
    if depth > 64:
        raise VDFParseError("大括号嵌套层级超过上限")
    out: dict[str, Any] = {}
    n = len(toks)
    while pos < n:
        kind, val = toks[pos]
        if kind == "}":
            if closed_required:
                return out, pos + 1
            raise VDFParseError("多余的右大括号")
        if kind == "{":
            if closed_required or pos != 0:
                raise VDFParseError("意外的大括号位置")
            return _parse_block(toks, pos + 1, depth + 1, True)
        pos += 1
        if pos >= n:
            raise VDFParseError("键名后缺少对应的值")
        k2, v2 = toks[pos]
        if k2 == "{":
            sub, pos = _parse_block(toks, pos + 1, depth + 1, True)
            if val in out and isinstance(out[val], dict):
                out[val].update(sub)
            else:
                out[val] = sub
        elif k2 == "str":
            out[val] = v2
            pos += 1
        else:
            raise VDFParseError("键名后紧跟右大括号")
    if closed_required:
        raise VDFParseError("大括号未闭合")
    return out, pos


def parse_vdf(text: str) -> dict[str, Any]:
    toks = _tokenize(text)
    result, _ = _parse_block(toks, 0, 0, False)
    return result


def _get_ci(mapping: dict[str, Any], key: str) -> Any:
    target = key.lower()
    for k, v in mapping.items():
        if str(k).lower() == target:
            return v
    return None


def _read_text_capped(path: Path) -> str:
    st = path.stat()
    if st.st_size > MAX_VDF_BYTES:
        raise VDFParseError("VDF 文件超过 4 MB 上限，跳过解析")
    raw = path.read_bytes()
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def read_appmanifest(path_str: str) -> tuple[int | None, str | None]:
    """读取单个 appmanifest_<AppID>.acf，返回 (appid, name)；失败返回 (None, None)。"""
    try:
        p = Path(path_str)
        if not p.is_file():
            return None, None
        text = _read_text_capped(p)
        root = parse_vdf(text)
        state = _get_ci(root, "AppState")
        if not isinstance(state, dict):
            return None, None
        raw_appid = _get_ci(state, "appid")
        appid: int | None = None
        if raw_appid is not None:
            digits = str(raw_appid).strip()
            if digits.isdigit() and 0 < int(digits) < 10_000_000_000:
                appid = int(digits)
        raw_name = _get_ci(state, "name")
        name = raw_name.strip()[:200] if isinstance(raw_name, str) and raw_name.strip() else None
        return appid, name
    except (OSError, VDFParseError, ValueError):
        return None, None


def parse_libraryfolders_paths(text: str) -> list[str]:
    """从 libraryfolders.vdf 文本提取库目录路径（兼容新旧两种格式）。"""
    root = parse_vdf(text)
    lf = _get_ci(root, "libraryfolders")
    if not isinstance(lf, dict):
        return []
    found: list[str] = []
    for k, v in lf.items():
        candidate: str | None = None
        if isinstance(v, dict):
            pval = _get_ci(v, "path")
            if isinstance(pval, str):
                candidate = pval.strip()
        elif isinstance(v, str) and str(k).isdigit():
            # 老版本格式："1" "D:\\SteamLibrary"
            candidate = v.strip()
        if candidate and (":" in candidate or candidate.startswith("/")):
            norm = os.path.normpath(candidate)
            if norm not in [os.path.normpath(x) for x in found]:
                found.append(norm)
    return found


def read_libraryfolders(vdf_path: str) -> list[str]:
    try:
        return parse_libraryfolders_paths(_read_text_capped(Path(vdf_path)))
    except (OSError, VDFParseError):
        return []


# 布局代码 → 界面展示用的中文标签
LAYOUT_LABELS = {
    "steam_root": "Steam 安装根（仅扫描 userdata）",
    "steam_userdata": "Steam userdata",
    "steam_account_dir": "Steam 单账号目录",
    "steam_appid_dir": "Steam AppID 目录",
    "steam_screenshots_dir": "Steam screenshots 目录",
    "steam_custom": "Steam 自定义目录",
    "snipaste_folder": "Snipaste 截图目录",
}

LAYOUT_HINTS = {
    "steam_root": "已识别为 Steam 安装根目录：只扫描其 userdata 下的游戏截图，不会扫入游戏库素材图。",
    "steam_userdata": "已识别为 Steam userdata 目录：自动按 AppID 识别游戏并合并多账号截图。",
    "steam_account_dir": "已识别为某个 Steam 账号目录：仅统计该账号下的游戏截图。",
    "steam_appid_dir": "已识别为指定 AppID 的目录。",
    "steam_screenshots_dir": "已识别为具体 AppID 的 screenshots 目录。",
    "steam_custom": "这是自定义 Steam 目录，路径不含标准 userdata 结构；可在「归属设置」中绑定 AppID 或游戏备注名。",
    "snipaste_folder": "Snipaste 截图目录：按来源时间浏览，不按 Steam 游戏归类。",
}


def classify_steam_layout(root_path: str) -> tuple[str, str]:
    """返回 (布局代码, 界面中文提示说明)。仅做有限存在性判断，不递归遍历。"""
    p = Path(root_path)
    name = p.name.lower()
    if name == "userdata" and p.is_dir():
        return "steam_userdata", LAYOUT_HINTS["steam_userdata"]
    if (p / "userdata").is_dir():
        return "steam_root", LAYOUT_HINTS["steam_root"]
    if (p / "760" / "remote").is_dir():
        return "steam_account_dir", LAYOUT_HINTS["steam_account_dir"]
    if name == "screenshots" and p.parent.name.isdigit() and p.parent.parent.name.lower() == "remote":
        return "steam_screenshots_dir", LAYOUT_HINTS["steam_screenshots_dir"]
    if name.isdigit() and p.parent.name.lower() == "remote" and p.parent.parent.name == "760":
        return "steam_appid_dir", LAYOUT_HINTS["steam_appid_dir"]
    return "steam_custom", LAYOUT_HINTS["steam_custom"]


def extract_appid_account(abs_path: str) -> tuple[int | None, str | None]:
    """从标准路径 .../<账号目录>/760/remote/<AppID>/screenshots/... 提取 AppID 与账号目录名。

    不匹配标准结构时返回 (None, None)，绝不根据文件名或普通目录名猜测游戏。
    """
    parts = abs_path.replace("\\", "/").split("/")
    n = len(parts)
    for i in range(n - 4):
        if parts[i].lower() != "760" or parts[i + 1].lower() != "remote":
            continue
        appid_str = parts[i + 2]
        if not appid_str.isdigit() or int(appid_str) <= 0:
            continue
        if parts[i + 3].lower() != "screenshots":
            continue
        if i < 1:
            continue
        account = parts[i - 1]
        if not account or account.lower() == "userdata":
            continue
        return int(appid_str), account
    return None, None
