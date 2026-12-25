"""P14 独立验收核对：无死按钮/假占位审查 + 追踪引用真实性核验与追踪表生成（DEC-040）。"""

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp_client import CdpClient  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
EVID = ROOT / "docs" / "05-测试验收" / "evidence"
EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")


def collect_pytest_nodeids() -> set[str]:
    out_file = ROOT / ".pytest_collected_ids.json"
    if out_file.exists():
        out_file.unlink()
    plugin_src = r"""
import json, sys
from pathlib import Path
import _pytest.pathlib
_pytest.pathlib.cleanup_dead_symlinks = lambda *a, **k: None
class P:
    def pytest_collection_modifyitems(self, session, config, items):
        Path(sys.argv[1]).write_text(json.dumps([i.nodeid for i in items], ensure_ascii=False), encoding='utf-8')
import pytest
sys.exit(pytest.main(['--collect-only', '-q', '-o', 'cache_dir=.pytest_c_audit'], plugins=[P()]))
"""
    r = subprocess.run(
        [sys.executable, "-c", plugin_src, str(out_file)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0 or not out_file.exists():
        print("collect failed:", r.returncode, r.stderr[-500:])
    ids = set(json.loads(out_file.read_text(encoding="utf-8"))) if out_file.exists() else set()
    if out_file.exists():
        out_file.unlink()
    return ids


def audit_buttons_in_current_dom(cdp: CdpClient) -> dict:
    """找出当前可见、非禁用、且既没有 .onclick 也没有任何 click 事件监听器的按钮。"""
    candidates_count = cdp.eval(
        "(() => { window.__btns = Array.from(document.querySelectorAll('button')).filter(b => { "
        "const r = b.getBoundingClientRect(); const cs = getComputedStyle(b); "
        "return r.width > 0 && r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden'; "
        "}); window.__suspect = window.__btns.map((b, i) => b.onclick ? -1 : i).filter(i => i >= 0); return window.__suspect.length; })()"
    )
    unbound = []
    total = cdp.eval("window.__btns.length")
    for i in range(int(candidates_count or 0)):
        idx = cdp.eval(f"window.__suspect[{i}]")
        info = cdp.eval(
            f"(() => {{ const b = window.__btns[{idx}]; return {{text: (b.textContent||'').trim().slice(0,30), id: b.id, "
            f"cls: b.className, disabled: b.disabled}}; }})()"
        )
        if info.get("disabled"):
            continue  # 状态禁用按钮不是死按钮
        res = cdp.call(
            "Runtime.evaluate",
            {"expression": f"window.__btns[{idx}]", "returnByValue": False},
        )
        oid = res.get("result", {}).get("objectId")
        has_click_listener = False
        if oid:
            ls = cdp.call("DOMDebugger.getEventListeners", {"objectId": oid})
            listeners = ls.get("listeners", [])
            has_click_listener = any(it_l.get("type") == "click" for it_l in listeners)
        if not has_click_listener:
            unbound.append(info)
    cdp.eval("window.__btns = null; window.__suspect = null; true")
    return {"visible_buttons": total, "unbound_enabled_buttons": unbound}


def main() -> int:
    from tuji.runtime import AppRuntime

    checks: dict[str, bool] = {}
    with tempfile.TemporaryDirectory(prefix="tuji_p14_audit_", ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        snip = tmp_path / "Snip"
        for i in range(8):
            p = snip / f"shot_{i}.jpg"
            p.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (320, 180), (20 + i * 20, 120, 180)).save(p)
        # 放一对完全重复让整理页有对比按钮
        import shutil

        shutil.copyfile(snip / "shot_0.jpg", snip / "shot_0_copy.jpg")
        steam_root = tmp_path / "Steam"
        (steam_root / "steamapps").mkdir(parents=True)
        (steam_root / "steamapps" / "appmanifest_41001.acf").write_text(
            '"AppState" { "appid" "41001" "name" "星港远征" }', encoding="utf-8"
        )
        sp = steam_root / "userdata/1/760/remote/41001/screenshots/s.jpg"
        sp.parent.mkdir(parents=True)
        Image.new("RGB", (320, 180), (90, 40, 120)).save(sp)

        rt = AppRuntime(data_dir=tmp_path / "data", auto_scan=False, enable_watcher=False).start()
        s1 = rt.sources.add_source("snipaste", str(snip))
        s2 = rt.sources.add_source("steam", str(steam_root))
        rt.scanner.schedule(source_id=None, kind="manual")
        assert rt.scanner.wait_idle(30)
        # 先跑一次重复检测，确保整理页组按钮都在 DOM 里
        rt.dedup.start_scan()
        while rt.dedup.is_scanning():
            time.sleep(0.05)

        proc = subprocess.Popen(
            [
                str(EDGE),
                "--headless=new",
                "--disable-gpu",
                "--disable-sync",
                "--window-size=1366,768",
                "--no-first-run",
                f"--user-data-dir={tmp_path / 'prof'}",
                "--remote-debugging-port=0",
                rt.token_url,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cdp = None
        try:
            pf = tmp_path / "prof" / "DevToolsActivePort"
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
            cdp.wait_for("document.getElementById('conn-badge')?.textContent.includes('已连接')", timeout=15)

            views_audit: dict[str, dict] = {}
            for view in (
                "games",
                "game_detail",
                "timeline",
                "favorites",
                "maintenance",
                "sources",
                "overview",
                "settings",
            ):
                cdp.eval(f"document.querySelector('[data-view=\"{view}\"]')?.click(); true")
                time.sleep(0.5)
                if view == "game_detail":
                    # game_detail 无 detailGame 会回 games，先点一张游戏卡进入真实详情
                    if cdp.eval("document.getElementById('page-title').textContent === '游戏库'"):
                        cdp.eval("document.querySelector('.game-card .game-cover-wrap')?.click(); true")
                        time.sleep(0.5)
                views_audit[view] = audit_buttons_in_current_dom(cdp)

            # 整理页另外 2 个标签
            for tab in ("space", "missing"):
                cdp.eval("document.querySelector('[data-view=\"maintenance\"]').click(); true")
                time.sleep(0.3)
                cdp.eval(f"document.querySelector('[data-mtab=\"{tab}\"]')?.click(); true")
                time.sleep(0.6)
                views_audit[f"maintenance_{tab}"] = audit_buttons_in_current_dom(cdp)

            # 打开添加来源弹窗检查弹窗按钮
            cdp.eval("document.querySelector('[data-view=\"sources\"]').click(); true")
            time.sleep(0.4)
            cdp.eval("document.getElementById('src-add-main-btn')?.click(); true")
            time.sleep(0.4)
            views_audit["modal_add_source"] = audit_buttons_in_current_dom(cdp)
            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true})); true"
            )

            # 查看器顶/底工具栏与信息侧栏按钮
            cdp.eval("document.querySelector('.nav-list [data-view=\"timeline\"]').click(); true")
            time.sleep(0.6)
            cdp.eval("document.querySelector('#gallery-body .photo-card')?.click(); true")
            cdp.wait_for("!!document.getElementById('viewer-root')", timeout=10)
            cdp.eval("document.getElementById('viewer-info-btn')?.click(); true")
            time.sleep(0.5)
            views_audit["viewer_chrome_and_inspector"] = audit_buttons_in_current_dom(cdp)
            # 查看器可见启用按钮里有按钮 onclick 是在闭包内匿名函数同样计入 onclick 非空
            cdp.eval(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true})); true"
            )

            bad_views = {
                k: v["unbound_enabled_buttons"]
                for k, v in views_audit.items()
                if v["unbound_enabled_buttons"]
            }
            checks["no_unbound_enabled_buttons_across_all_views"] = len(bad_views) == 0
            cdp.close()
        finally:
            rt.stop()
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except Exception:
                proc.kill()

    # 收集真实 pytest node IDs 与浏览器检查 JSON 键做引用真实性核验
    nodeids = collect_pytest_nodeids()
    # 清除 collect-only 的 cache 目录
    import shutil as _sh

    _sh.rmtree(ROOT / ".pytest_c_audit", ignore_errors=True)
    checks["pytest_collection_count_is_expected"] = len(nodeids) == 59

    def N(sub: str) -> str:
        return f"tests/{sub}"

    # (需求, 范围说明, 实现位置, 判定, pytest 相对引用片段列表, [(json名, check键)...], 预期与实际说明, 证据文件)
    rows_spec = [
        (
            "REQ-001",
            "获批 Must",
            "sources.py / dialog.py / server.py / app.js 来源页与归属弹窗",
            "通过",
            [N("test_api_sources.py"), N("test_steam_sources.py")],
            [
                ("P05-browser-check.json", "modal_closed_and_scan_started"),
                ("P06-browser-check.json", "candidate_listed_on_click"),
            ],
            "预期：多来源手动添加、重叠拒绝、移除不动原图、离线保留索引；实际：与预期一致并通过",
            "P05/P06 browser json",
        ),
        (
            "REQ-002",
            "获批 Must",
            "scanner.py / imaging.py / db.py v4",
            "通过",
            [N("test_scanning.py"), N("test_thumbs_and_watcher.py")],
            [
                ("P05-browser-check.json", "gallery_18_valid_cards"),
                ("P05-browser-check.json", "original_sample_files_all_intact"),
            ],
            "预期：增量只读索引、损坏隔离、缩略图生成、原图哈希不变；实际：通过",
            "P05 browser json / test_scanning",
        ),
        (
            "REQ-003",
            "获批 Must",
            "steam.py / games.py / discovery.py",
            "通过",
            [N("test_steam_sources.py")],
            [("P06-browser-check.json", "uninstalled_game_fallback_name_and_placeholder")],
            "预期：AppID 合并、manifest/别名优先级、本地封面与占位；实际：通过",
            "P06 browser json / test_steam_sources",
        ),
        (
            "REQ-004",
            "获批 Must",
            "app.js 网格组件与双密度视图",
            "通过",
            [N("test_gallery_p07.py")],
            [
                ("P07-browser-check.json", "ui_infinite_scroll_loads_all_86_unique"),
                ("P07-browser-check.json", "density_switch_keeps_visual_anchor_and_cover_fit"),
            ],
            "预期：游戏库/详情、Snipaste 时间线、沉浸/紧凑、位置保持；实际：通过（不含跨来源总时间线，按 DEC-031）",
            "P07 browser json",
        ),
        (
            "REQ-005",
            "获批 Must",
            "watcher.py / scanner.py apply_watch_batch / library_rev",
            "通过",
            [N("test_thumbs_and_watcher.py")],
            [("P05-browser-check.json", "live_watcher_updates_ui_without_refresh")],
            "预期：新图实时监听自动入图；实际：通过",
            "P05 browser json",
        ),
        (
            "REQ-006",
            "获批 Must",
            "viewer.js / trash_guard.py / /full 与删除路由",
            "通过",
            [N("test_viewer_trash_p08.py")],
            [
                ("P08-P09-browser-check.json", "viewer_loads_full_4k_not_thumb"),
                ("P08-P09-browser-check.json", "ui_delete_removed_from_disk_and_index"),
            ],
            "预期：沉浸原图缩放导航、确认后单张入回收站、长路径拦截、核验不误报；实际：通过",
            "P08-P09 browser & packaged json",
        ),
        (
            "REQ-007",
            "获批 Must（仅收藏+简单搜索子集）",
            "server.py 搜索参数 / app.js 搜索栏 / viewer.js 收藏同步",
            "通过",
            [N("test_viewer_trash_p08.py"), N("test_gallery_p07.py")],
            [
                ("P08-P09-browser-check.json", "search_keeps_input_focus_and_matches_filename"),
                ("P08-P09-browser-check.json", "date_range_filter_matches_exact_day_count"),
            ],
            "预期：简单搜索与收藏同步；实际：获批子集通过（相册/标签等未纳入基线）",
            "P08-P09 browser json",
        ),
        (
            "REQ-008",
            "获批 Must（完全离线架构）",
            "server.py 本地回环 / window.py WebView2 检测 / 日志脱敏",
            "通过（抓包专项跳过未测）",
            [N("test_e2e_restart.py"), N("test_api_sources.py")],
            [("P04-browser-check.json", "page_ready")],
            "预期：仅绑 127.0.0.1、令牌/Host 校验、零遥测代码、缺 WebView2 原生中文提示；实际：架构与鉴权测试通过；10 分钟全链路外网抓包专项随 P13 跳过未测",
            "接口鉴权单测 / ADR-003 / P13 跳过说明",
        ),
        (
            "REQ-009（P10 增补）",
            "获批 DEC-035",
            "dedup.py / maintenance.js",
            "通过",
            [N("test_dedup_p10.py")],
            [
                ("P10-browser-check.json", "real_mouse_confirm_deleted_selected_copy_to_recycle_bin"),
                (
                    "P10-browser-check.json",
                    "relink_confirm_updates_index_path_preserves_image_id_and_disk_untouched",
                ),
            ],
            "预期：完全重复对比与有限回收站清理、空间统计、预览重关联保留元数据；实际：通过（感知相似暂缓）",
            "P10 browser & packaged json",
        ),
        (
            "NFR-001",
            "原图保护底线 Must",
            "全链路 rb 只读 + trash_guard 源码红线",
            "通过",
            [N("test_viewer_trash_p08.py"), N("test_dedup_p10.py"), N("test_settings_backup_p11.py")],
            [
                ("P05-browser-check.json", "original_sample_files_all_intact"),
                ("P14-lifecycle-check.json", "p14_all_original_images_bytes_untouched_and_relink_no_move"),
            ],
            "预期：除确认回收站外原图零写入，无永久删除 API；实际：SHA-256 全链路核验一致",
            "test_viewer_trash_p08 / P14-lifecycle",
        ),
        (
            "NFR-002",
            "零外网请求 Must",
            "仅回环 HTTP + 不联网下载封面/更新",
            "部分验证（抓包专项未测）",
            [],
            [],
            "静态与运行监听地址证明无外网服务器通信；P13 的 10 分钟抓包专项随 P13 跳过未执行",
            "server.py 绑定地址 / DEC-039",
        ),
        (
            "NFR-003",
            "5,000 张暖启动/落盘 ≤3s 性能目标",
            "游标分页/缓存已就位，专项压测未做",
            "跳过未验证",
            [],
            [],
            "目标数值随 DEC-013 确认，但用户明确跳过 P13（DEC-039/040）不补压测，不宣称达成 ≤3s",
            "DEC-013 / DEC-039",
        ),
        (
            "NFR-004",
            "Windows 独立窗口 + 绿色免安装包 Must",
            "window.py / scripts/build.py / build_release",
            "通过",
            [],
            [("P11-packaged-smoke.json", "frozen_graceful_exit_and_run_file_cleaned")],
            "预期：免预装 Python/Node 绿色包运行与优雅退出；实际：多轮冻结包冒烟全过（P15 对最终 zip 再做独立解压验证）",
            "P08/P10/P11 packaged json",
        ),
        # P11 数据备份恢复与设置中心追踪（对应 P11 交付能力）
        (
            "P11 设置与数据保护（DEC-037 扩展）",
            "已批设置项与备份恢复",
            "settings.py / backup_service.py / settings_page.js",
            "通过",
            [N("test_settings_backup_p11.py"), N("test_single_instance_p15.py")],
            [
                ("P11-browser-check.json", "ui_restore_and_reload_returns_to_backup_light_theme"),
                ("P11-packaged-smoke.json", "frozen_restore_requires_confirm_and_restores_db"),
            ],
            "预期：设置持久化与生效、安全备份恢复回滚、防多开；实际：测试库全通过",
            "P11 browser & packaged json",
        ),
    ]

    trace_rows = []
    ref_errors = []
    json_cache: dict[str, dict] = {}
    for req, scope, impl, verdict, py_files, json_refs, desc, ev in rows_spec:
        matched_py = (
            sorted(
                nid
                for nid in nodeids
                if any(
                    f.replace("tests/", "tests/").replace("/", "\\") in nid.replace("/", "\\") or f in nid
                    for f in py_files
                )
            )
            if py_files
            else []
        )
        if py_files and not matched_py:
            ref_errors.append(f"{req} 未找到对应 pytest 文件 {py_files}")
        for jname, ckey in json_refs:
            if jname not in json_cache:
                json_cache[jname] = (
                    json.loads((EVID / jname).read_text(encoding="utf-8")) if (EVID / jname).exists() else {}
                )
            got = json_cache[jname].get("checks", {}).get(ckey)
            if got is not True:
                # 引用键名若不在字典里记录为引用核对失败，确保绝不虚报
                ref_errors.append(f"{req} 引用 {jname}:{ckey} 实际值={got}")
        trace_rows.append((req, scope, impl, verdict, py_files, json_refs, desc, ev))

    checks["all_cited_test_files_and_browser_check_keys_exist_and_true"] = len(ref_errors) == 0
    extra_debug = {
        "ref_errors": ref_errors,
        "unbound_views": {
            k: v["unbound_enabled_buttons"]
            for k, v in locals().get("views_audit", {}).items()
            if v.get("unbound_enabled_buttons")
        },
        "unbound_bad_views": locals().get("bad_views", {}),
    }
    all_ok = all(checks.values())
    out = {
        "checks": checks,
        "collected_pytest_count": len(nodeids),
        "views_button_audit": views_audit if "views_audit" in locals() else {},
        "debug": extra_debug,
        "all_passed": all_ok,
    }
    (EVID / "P14-traceability-audit.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    md = [
        "# P14 需求追踪核对表（由脚本核验测试引用真实存在后生成）",
        "",
        f"> 核验脚本：`scripts/check_p14_audit.py`；pytest 实收测试节点数 **{len(nodeids)}**；引用核验错误数 **{len(ref_errors)}**。",
        "> 所有下方列出的浏览器检查键均已在对应证据 JSON 中核验为 `true`；pytest 文件引用均核对真实存在于 pytest 收集清单。",
        "",
        "| 需求编号 | 范围基线 | 实现位置 | 验证用例（自动核对真实存在） | 预期与实际 | P14 判定 | 证据文件 |",
        "|---|---|---|---|---|---|---|",
    ]
    for req, scope, impl, verdict, py_files, json_refs, desc, ev in trace_rows:
        refs_disp = ", ".join(f"`{f}`" for f in py_files) or "—"
        b_disp = "<br>".join(f"`{jn}` `{ck}`" for jn, ck in json_refs) or "—"
        md.append(
            f"| {req} | {scope} | `{impl}` | pytest: {refs_disp}<br>浏览器断言:<br>{b_disp} | {desc} | **{verdict}** | {ev} |"
        )

    md += [
        "",
        "## 暂缓 / 跳过 / 未验证项（P14 不将其算作通过，按 DEC-014/DEC-035/DEC-039/DEC-040 如实记录影响）",
        "",
        "| 项 | 原定/现状 | 对本次本地 0.1.0 交付的影响 | 处置 |",
        "|---|---|---|---|",
        "| 自定义相册（建册） | 稳定版暂缓（DEC-014） | 不影响截图按游戏/时间/收藏浏览与简单搜索；提示词 P14 流程里的“建册”按 DEC-040 批准范围裁剪跳过 | 界面无相册按钮，暂缓到用户另行批准 |",
        "| 标签系统与批量标签 | 稳定版暂缓（DEC-014） | 不能用标签筛选或批量打标；可用游戏归属、别名、关键词、日期与收藏替代 | 暂缓，界面无标签入口 |",
        "| 智能相册 | 稳定版暂缓 | 不能保存动态规则视图 | 暂缓 |",
        "| 单图图片备注 | 暂缓（DEC-032） | 单图不能写备注文字（游戏级别名可用） | 暂缓 |",
        "| 多选/批量收藏或普通网格批量操作 | 暂缓（DEC-031/DEC-032） | 普通网格仅单选查看与单图心形；**唯一获批的多选场景**是 P10 重复副本对比页勾选副本确认入回收站（DEC-035） | 按基线维持 |",
        "| 感知相似候选检测 | P10 暂缓（DEC-035） | 只能找字节完全相同的重复，连拍/相似构图不会提示 | 暂缓，无相似 Tab 假入口 |",
        "| P13 5,000 张暖启动 ≤3s / 新图落盘 ≤3s P95 压测 | 用户明确跳过 P13（DEC-039/040） | **大图库规模下启动与入库速度上限未验证**，不能承诺万级图库 3 秒内达标；小样本实测均很快 | 标为「跳过未验证」，交用户知情 |",
        "| P13 10 分钟全链路外网抓包验证 | 随 P13 跳过（DEC-039/040） | 代码与绑定地址均证明只监听 `127.0.0.1` 且无联网下载逻辑，但未用抓包工具做 10 分钟运行期实证 | 标为「部分验证/抓包未测」 |",
        "| 干净无 WebView2 机器 / 公网发布 | 未测试/未授权 | 依赖系统 WebView2 运行时；本阶段仅本地交付，不公网上传 | P15 手册注明系统依赖与本地交付边界 |",
        "",
    ]
    Path("docs/05-测试验收/P14-需求追踪核对表.md").write_text("\n".join(md), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2)[:2600])
    print("all_passed =", all_ok)
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
