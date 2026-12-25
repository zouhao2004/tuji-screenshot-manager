"""P15 正式绿色免安装 zip 构建脚本（DEC-013、DEC-040）。

产出：
- release/Tuji-0.1.0-win-x64.zip（顶层单一目录 Tuji/，含 Tuji.exe、_internal 与三份说明/许可文本）
- release/Tuji-0.1.0-win-x64.zip.sha256（SHA-256 校验文件）
- release/Tuji-0.1.0-win-x64-manifest.json（交付清单与哈希信息）
本脚本只写本地文件，不上传公网、不 git 提交。
"""

import hashlib
import importlib.metadata
import json
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "0.2.0"
ZIP_NAME = f"Tuji-{VERSION}-win-x64.zip"
RELEASE_DIR = ROOT / "release"
STAGE = RELEASE_DIR / "stage" / "Tuji"


def collect_third_party_licenses() -> str:
    parts = [
        "图迹（Tuji）第三方软件组件许可证声明\n"
        "========================================\n"
        "本交付包使用 PyInstaller 将下列开源组件打包到本地绿色目录中。各组件版权归其原作者所有，按其各自许可证授权。\n"
        "下面许可证正文提取自当前构建环境 site-packages 中各分发包自带的真实 LICENSE/COPYING 文件及 Python 解释器 LICENSE.txt。\n",
    ]
    seen_files: set[str] = set()
    for dist_name in ("pywebview", "Pillow", "watchdog", "Send2Trash", "pywin32", "PyInstaller"):
        try:
            dist = importlib.metadata.distribution(dist_name)
            md = dist.metadata
            info_dir = Path(dist._path)  # type: ignore[attr-defined]
            lic_files = []
            for cand in (
                sorted(info_dir.glob("*LICENSE*"))
                + sorted(info_dir.glob("*COPYING*"))
                + sorted((info_dir / "licenses").glob("*"))
            ):
                if cand.is_file() and str(cand.resolve()) not in seen_files:
                    seen_files.add(str(cand.resolve()))
                    lic_files.append(cand)
            header = f"\n\n----- {md.get('Name', dist_name)} {dist.version} (License: {md.get('License-Expression') or md.get('License') or '见正文'}) -----\n"
            parts.append(header)
            if lic_files:
                for lf in lic_files[:2]:
                    txt = lf.read_text(encoding="utf-8", errors="replace")
                    parts.append(f"[来源文件: {lf.name}]\n{txt[:40000]}\n")
            else:
                parts.append(
                    "该分发包目录未单独附 LICENSE 文件，许可证元数据标识如上；完整许可文本见该组件官方发布页。\n"
                )
        except Exception as e:
            parts.append(f"\n[{dist_name} 元数据读取异常: {type(e).__name__}]\n")

    py_lic = Path(sys.base_prefix) / "LICENSE.txt"
    parts.append("\n\n----- Python 解释器运行时（PSF License） -----\n")
    if py_lic.is_file():
        parts.append(py_lic.read_text(encoding="utf-8", errors="replace"))
    else:
        parts.append(f"未在 {py_lic} 找到 LICENSE.txt，请参见 Python 官方许可证。\n")
    parts.append(
        "\n\n----- PyInstaller Bootloader 许可补充说明 -----\n"
        "PyInstaller 本身采用 GNU General Public License v2 (or later) 并附带特殊的 Bootloader Exception：\n"
        "使用该引导器打包生成的可执行程序（含其中嵌入的本项目代码）不受 GPL 传染约束，可按自有条款分发。\n"
        "Windows 系统所需的 WebView2 Runtime（Microsoft Edge WebView2）由 Microsoft 单独许可，未被打包进本 zip；"
        "目标机器须自行具备 WebView2 运行时（Windows 11 通常已内置）。\n"
    )
    return "".join(parts)


def user_manual_text() -> str:
    return f"""图迹（Tuji）使用说明 —— 版本 {VERSION}（Windows 10/11 x64 绿色免安装版）
====================================================================

一、这是什么形态、需要什么环境
--------------------------------
1. 本软件是「绿色免安装压缩包（zip）」，不是安装程序，没有安装向导，也不会往 Windows 注册表写卸载项或自启动项。
2. 已内置 Python 运行环境与所有程序依赖，你的电脑【不需要】安装 Python、Node.js 或任何开发服务器。
3. 唯一的系统组件依赖：电脑需已安装 Microsoft Edge WebView2 Runtime（Windows 11 一般已自带，多数 Windows 10 也已具备）。程序完全离线，不会自动联网下载 WebView2；若缺失，启动时会弹出中文原生提示，请通过微软官方离线渠道安装后重试。
4. 本包与「网页服务模式」的区别：默认双击 Tuji.exe 打开的是独立桌面窗口（同时在本机 127.0.0.1 随机端口提供窗口内部通信服务），关窗即退出，不对外提供局域网网页访问。

二、快速开始与数据存放位置（便携 data/）
------------------------------------
1. 请把 zip 完整解压到一个普通有写权限的文件夹（例如 D:\\Apps\\ 或桌面），保持解压出的 Tuji 文件夹内部结构完整。
2. 双击 Tuji 文件夹里的 Tuji.exe，稍候片刻即出现名为「图迹」的独立桌面窗口。
3. 首次启动后程序会在解压的 Tuji 文件夹下自动创建 data 目录（便携模式），内部区分：
   - data\\app.db（及 WAL）：数据库（设置、索引、收藏、别名）；data\\cache\\thumbs：缩略图缓存；data\\logs：本地脱敏日志；data\\run：运行状态文件；data\\backups：默认数据库备份目录；data\\exports：元数据/诊断导出文件。
4. 如果解压到了只读目录（例如某些受限的系统盘目录）导致 data 不可写，程序会自动回退到系统 %LOCALAPPDATA%\\Tuji 目录，并在界面顶部显示回退提示横幅。
5. 关闭桌面窗口即完全退出程序并停止本地服务：不开机自启、不最小化到托盘后台常驻。
6. 重复双击拦截：同一数据目录已在运行时，再次双击 Tuji.exe 会弹出提示并安全退出（退出码 4），保护数据库和运行状态文件不被两个窗口互相覆盖。如要同时开第二套测试环境，请用快捷方式加参数 --data-dir "另一个目录路径"。

三、添加 Snipaste 与 Steam 截图来源
--------------------------------
1. 左侧底部「来源管理」→「添加来源目录」，可选择类型并粘贴目录路径，或点「系统选择窗口…」用系统对话框选文件夹。只索引你亲手添加的目录，程序不会自动扫全盘。
2. Snipaste：添加它的图片保存目录即可；「Snipaste 时间线」可按具体目录小片筛选。Snipaste 不自动读它的配置文件。
3. Steam：支持添加 Steam 安装根（自动收窄只扫描 userdata 子目录）、userdata 目录或自定义输出目录；统一排除官方 thumbnails 小图目录与 steamapps 游戏素材图。
   - 来源页「查找候选目录」按钮：只在你点击时只读探测 Steam 安装路径与库列表，列出候选由你点「确认添加」后才收录，绝不自动添加。
   - 游戏名称优先级：手动别名 > 本地 appmanifest 名称 > 未知游戏 (AppID)。同一 AppID 跨多个 Steam 账号合并到同一游戏（保留账号信息）；自定义目录可手动绑定 AppID 或备注名。
4. 移除来源：只删除该来源的索引记录，绝不删除磁盘上的原始图片文件。
5. 磁盘拔掉/目录离线：来源标为离线，图库索引保留，绝不把离线文件误标成已删除。

四、浏览、游戏别名、收藏与简单搜索（关于“相册”的说明）
----------------------------------------------------
1. 分栏骨架：默认「游戏库」（Steam 封面卡，点击卡片任意位置或键盘 Tab 选中按 Enter 进入「游戏详情」），「Snipaste 时间线」按日期分组，「收藏」页收藏心形图片。不设跨来源混合总时间线（既定 DEC-031）。
2. 网格提供「大图（完整比例）/ 紧凑（裁切带文件名）」切换与缩略图宽度滑块（140–360px），偏好持久保存；游标分页触底自动加载。
3. 收藏：缩略图右上角心形或右键「加入收藏」，查看器内也可点「收藏」；收藏数据存本地数据库。
4. 简单搜索：网格上方搜索栏支持关键词（文件名/所在路径、游戏原名、游戏别名；纯数字也可搜 AppID；% 等通配符按字面处理不会误配全表）与起止日期范围组合筛选；支持中文输入法组词不丢光标。日期固定按截图时间（EXIF 优先，否则文件修改时间）从新到旧分组。
5. 【关于相册的明确说明】自定义相册（建册）、标签系统、智能相册、单图备注、普通网格多选批量管理【未纳入当前批准范围，本版本没有这些功能】，界面也不会放假的相册按钮。请使用游戏分栏、时间线、收藏与简单搜索组合查找图片。

五、沉浸式图片查看器与单张安全删除
--------------------------------
1. 打开查看器：大图直接读取磁盘原图流（不是小缩略图），棋盘格衬底；滚轮以鼠标位置为中心缩放（0.2x–6x）、拖拽平移、双击在 Fit 适应与 100% 像素切换。
2. 顶部按钮含：关闭、适应、100%、缩放、全屏、信息侧栏、收藏、定位（在资源管理器选中该文件）、打开（用系统默认看图软件打开）、复制图片（复制图像内容到剪贴板，可直接粘贴进微信等聊天框）、复制路径（复制文件路径文字）、删除（红色文字）。在图片右键菜单里也有「复制图片」，与「查看大图与文件信息」「加入/取消收藏」并列。
3. 单张删除严格保护原图：点击删除后先由后端做预检（路径长度 <240 字符、单文件 ≤500MB、非网络 UNC、来源在线、路径在授权根内且回收站可访问）。预检不过只弹原因说明、没有执行删除按钮。预检通过再弹缩略图确认清单，必须点「确认移入回收站」后，文件才会被送到 Windows 系统回收站并核验；绝不永久直接删除。

六、「重复与空间」整理注意事项（必读）
----------------------------------
1. 「重复副本对比」只找字节内容完全相同的重复（大小预筛 + SHA-256 + 逐字节核对），不找相似构图截图（感知相似未启用，避免误删）。只读分析，可用「开始检测重复」与取消按钮。
2. 同一物理文件的硬链接/多路径别名与独立副本分开显示，不计入可释放空间；每组默认 1 个「保留项」（蓝框，不可勾选），可点「设为保留」换保留哪一张。
3. 只有在这个重复对比页允许勾选多张副本入回收站（单批最多 100 张），其它普通网格没有多选批量功能。确认清单会列出对应保留项；若保留项在执行前消失会自动跳过删除保护内容。
4. 【空间与恢复边界】移入 Windows 回收站后，文件【仍占磁盘空间】，只有你去系统回收站【清空回收站】后空间才真正释放。在清空之前可在回收站右键「还原」回原路径；一旦清空回收站，图迹无法找回。界面上的「估算可释放空间」是理论上限，不是点一下就立刻释放出来的空间。
5. 「空间与容量」展示逻辑容量与按物理文件去重的占用估算、来源/游戏/格式/最大文件、缓存与数据库占用。「失效位置与重关联」区分来源离线与单文件缺失：你自己在资源管理器移动/改名文件到【同一来源目录内】后，可预览候选缩略图并确认更新索引路径（软件绝不替你移动原图，保留原收藏与元数据）。

七、快捷键速查
--------------
Esc 关闭查看器（有弹窗时只关最上层弹窗） / ← → 上下张（首尾不循环，末页跨页加载） / Space 下一张、Shift+Space 上一张
双击图片 或 0：Fit 与 100% 切换/复位 / 滚轮、+、- 缩放 / 拖拽 平移 / F 全屏 / I 信息侧栏 / Delete 弹安全删除确认框
查看器内 Ctrl+C 复制当前图片像素到剪贴板（方便直接粘贴进微信）；网格右键菜单第一项旁有「复制图片」。网格卡片聚焦后 Enter 或 Space 打开查看器；搜索输入框内按键完全留给文本编辑；Tab 键盘导航焦点有蓝色轮廓；设置里可开启「减少动态效果」。

八、设置与性能维护三件事（别混用）
--------------------------------
设置页分日常与高级分组：外观、默认启动页（下次启动生效）、启动时自动增量同步开关（关闭后下次启动不自动全库扫，仍可手动扫）、查看器自动隐藏秒数、缓存预算上限（调小保存立即按 LRU 淘汰旧缓存）。所有开关都有真实效果，未做的功能不放开关。
三个性能动作互不等价：
1. 清缓存：只删除缩略图缓存副本，原图/索引/收藏不动。
2. 后台重建缩略图：先清空缩略图缓存再后台逐张重建 256px 小图，带进度条可取消。
3. 重新扫描全部来源：重新检查文件夹更新索引列表，保留收藏与别名。
设置页不提供「一键清空数据库」按钮。想要彻底清空本机便携数据，请在退出程序后手动删除解压目录下的 data 文件夹（这只删图迹自己的数据，不动你的原图目录）。

九、隐私与完全离线承诺
--------------------
本软件零遥测、零云同步、不上传任何截图或文件名。本地通信服务只绑定本机回环地址 127.0.0.1（外部电脑无法连接），并校验启动令牌、HttpOnly 会话 Cookie 与 Host 头。不联网抓游戏封面（只读本地 Steam librarycache）或联网更新。本地日志存放在 data\\logs 并脱敏处理令牌与路径片段。若未来你希望核验运行期网络，可在防火墙/抓包工具观察（开发方本次跳过了 10 分钟抓包专项测试）。

十、备份与恢复（分清三种数据！）
----------------------------
1. 元数据 JSON 导出：只是来源/别名/设置/索引/收藏的文本参考，不含图片，也不能直接作为恢复文件导入。
2. 数据库备份（.db）：备份的是图迹的元数据库（来源配置、索引、收藏、别名、设置）。默认保存在 data\\backups，可在设置里改成其它本机目录，保留份数可选 3/5/10 自动轮换（只删本程序命名规则的常规备份，safety 安全目录不参与轮换）。
3. 原始截图文件：数据库备份【不包含】你的截图原图！如果硬盘损坏丢了原图，恢复数据库也找不回图片像素。请务必自己另行保管重要截图的原文件夹。
【安全恢复流程】在备份列表点「预览恢复…」：程序先只读校验文件完整性与版本（损坏或版本过高直接不给恢复按钮）；确认恢复时自动把当前库存到 backups\\safety 安全目录，在临时副本升级迁移并校验，写回失败自动回滚到恢复前状态。恢复完成后点「重新加载界面」刷新页面。恢复只改数据库，绝不会去复制、覆盖或删除任何原始截图。

十一、常见故障排查
----------------
- 双击没反应/弹启动失败：查看弹窗给出的原因；确认解压目录有写权限（或允许回退 %LOCALAPPDATA%\\Tuji），磁盘剩余空间充足。
- 提示「已在运行」：已有一个图迹占用同一数据目录，请切到已打开的窗口使用，或先关闭它。
- 窗口白屏/显示异常：确认 WebView2 Runtime 正常；完全退出后重新打开（本地小服务每次启动自动分配空闲随机端口，一般不会有端口冲突）。
- 数据库升级问题：升级 schema 前程序自动在 app.db 旁生成 app.db.bak_v版本号 备份；如恢复备份出问题，可在设置里从数据库备份恢复，safety 目录里也有自动保存的安全备份。
- 反馈问题给开发者：在「设置 → 预览并导出脱敏诊断」先看预览再导出 JSON（已用 <DATA_DIR> 隐去你的路径和用户名），连同 data\\logs 里的脱敏日志一起提供，不要直接发你的私人截图文件夹。

十二、升级与卸载（绿色包专用说明，务必按此操作）
------------------------------------------
【覆盖升级、保留用户数据】
推荐做法（最稳妥）：
1. 完全关闭正在运行的图迹（任务管理器确认没有 Tuji.exe）。
2. 把旧目录里的整个 data 文件夹复制到安全位置先备份一份（含数据库、设置、收藏、别名、备份目录）。
3. 将新版 zip 解压到一个新的文件夹（例如桌面新文件夹 Tuji），然后把上一步备份的 data 文件夹完整复制进新文件夹里。
4. 双击新目录里的 Tuji.exe：所有来源配置、别名、收藏与设置都会保留；若新版升级了数据库版本会自动迁移并留下 .bak 备份。
若你习惯直接覆盖解压到旧文件夹：请务必【不要删除或替换掉旧 data 文件夹】（Windows 解压覆盖一般保留同名文件夹里的其他文件，但手动删除式替换会先清空目录，切勿先清空目录再解压）。

【卸载（不碰原图）】
1. 关闭图迹并确认没有残留 Tuji.exe 进程。
2. 直接删除解压出来的整个 Tuji 文件夹（里面包含程序、_internal、说明文档以及便携 data 数据目录）即可完成卸载，没有任何注册表残留或后台服务。
3. 【原图绝对不受影响】你的 Snipaste/Steam 截图原文件夹不会被删除或改动（只有你亲自确认放进 Windows 回收站的那部分文件需要你自己去回收站决定是否还原或清空）。
4. 两处「目录外数据」需要你手动决定是否清理（删除解压文件夹不会自动带走它们）：
   - 如果你在设置里把备份目录改到了解压目录以外的路径，请到那个自定义路径手动检查处理。
   - 如果曾因为程序目录只读回退到了 %LOCALAPPDATA%\\Tuji，请确认该目录内容后再手动删除。


十三、官方开源项目主页与反馈
--------------------------
本软件已按 MIT 开源许可证在 GitHub 公开发布（版权 Copyright (c) 2026 zouhao2004）：
- 项目主页与源码：https://github.com/zouhao2004/tuji-screenshot-manager
- 最新版本下载页（GitHub Releases）：https://github.com/zouhao2004/tuji-screenshot-manager/releases
- 问题反馈与建议（Issues）：https://github.com/zouhao2004/tuji-screenshot-manager/issues
"""


def release_notes_text(zip_sha256: str) -> str:
    return f"""图迹（Tuji）发布说明 —— 版本 {VERSION}
================================
版本规则：语义化版本 SemVer（MAJOR.MINOR.PATCH）；本版本为本地交付版本 {VERSION}（0.1.0 为首个本地交付版，0.2.0 新增「复制图片」像素剪贴板功能，DEC-041）。
构建日期：{datetime.now().strftime("%Y-%m-%d %H:%M")}
交付形态：Windows 10/11 x64 绿色免安装 zip（非安装程序，含 Python 运行时，不依赖 Node；依赖系统 WebView2 Runtime）。
开源协议：MIT License（Copyright (c) 2026 zouhao2004）。
项目主页：https://github.com/zouhao2004/tuji-screenshot-manager
问题反馈（Issues）：https://github.com/zouhao2004/tuji-screenshot-manager/issues
交付说明：绿色压缩包内不含任何原型数据或开发者测试数据。

整包 SHA-256 校验值
-------------------
文件：{ZIP_NAME}
SHA-256：{zip_sha256}
Windows PowerShell 校验命令：
  Get-FileHash -Algorithm SHA256 .\\{ZIP_NAME}

本次包含的主要能力（均已实现并通过自动化测试）
--------------------------------------------
· 多来源只读扫描与增量索引（Snipaste、Steam 根/userdata 布局识别、thumbnails 与游戏素材排除、损坏隔离、离线保护）
· 实时监听新图自动入库、来源手动管理与候选目录点击发现、按游戏别名与本地封面聚合
· 分栏浏览（游戏库→游戏详情、Snipaste 时间线、收藏页）、大图/紧凑双视图、缩略图滑块记忆、游标分页与锚点保持
· 关键词（文件名/游戏名/别名/AppID）与日期范围简单搜索（中文输入法保护、通配符字面转义）
· 沉浸式原图查看器（缩放平移、跨页翻图、自动隐藏工具栏、信息侧栏）与确认后单张移入 Windows 系统回收站
· 完全重复副本对比整理（硬链接区分、同步缩放、设为保留、每组保留 1 张的勾选确认入回收站）、空间容量统计、失效位置区分与预览重关联
· 设置中心（日常/高级真实设置、清缓存/后台重建缩略图/重扫索引三种维护动作、元数据导出、数据库在线备份/保留轮换与安全恢复、关于许可与脱敏诊断）
· 复制图片到剪贴板（0.2.0 新增，DEC-041）：图片右键菜单「复制图片」与查看器「复制图片」按钮（及 Ctrl+C 快捷键），把图像位图复制到系统剪贴板可直接粘贴到微信等聊天框（EXIF 方向自动校正、透明图白底合成），「复制路径」保留不变

已验证环境
----------
开发验证机：Windows 11 Home China (10.0.26200)、普通非管理员账户运行权限（自动化已核对 IsUserAnAdmin=0）、2560×1440 @ 100% DPI 屏幕。
测试方式：全部使用临时合成截图目录与独立测试数据目录；正式包从 zip 解压后实测（中文与空格路径、启动/扫描/设置/备份恢复、防多开、真实桌面窗口启动与关窗退出、只读回退或权限拦截、升级保留数据、卸载不碰原图）。

已知限制、暂缓与未验证项（请务必阅读）
------------------------------------
1. 【性能指标未专项验证】P13 性能与安全专项按你的指令跳过：未做 5,000 张规模暖启动 ≤3 秒与新图落盘 ≤3 秒 P95 专项压测，也未做 10 分钟运行期外网抓包专项测试（代码仅绑定 127.0.0.1 回环且无联网功能）。大图库实际流畅度请在人工试用中确认。
2. 【未获批暂缓功能】本版本【不包含】自定义相册（建册）、标签系统、智能相册、单图备注、感知相似图片检测，以及普通网格的多选/批量收藏/批量删除。唯一多选场景是「重复与空间」里的完全重复对比页勾选确认入回收站。
3. 【环境依赖】目标电脑需具备 WebView2 Runtime（Windows 11 一般已带）。未在完全没有安装 WebView2 的干净虚拟机上实测（程序本身有离线中文提示，不会自动联网下载），也未测试第三方杀毒软件对该未加代码签名绿色包的拦截率——首次在别的电脑运行若被 SmartScreen/杀软提示未知发布者，请核对上方 SHA-256 后自行决定是否信任运行。

数据回退与回滚方式
------------------
· 日常使用异常：优先在设置里从最近的数据库备份「预览恢复…」（会自动生成 safety 备份且失败自动回滚）。
· 覆盖升级异常：关闭程序，把升级前备份的旧 data 文件夹复制回程序目录覆盖恢复。
"""


def main() -> int:
    RELEASE_DIR.mkdir(parents=True, exist_ok=True)
    # 0. 确认版本元数据已刷新为 0.1.0
    import tuji

    meta_ver = importlib.metadata.version("tuji")
    assert tuji.__version__ == VERSION and meta_ver == VERSION, f"版本未对齐: {tuji.__version__}, {meta_ver}"

    # 对齐 src 下可能残留的 egg-info PKG-INFO 版本行，避免 PyInstaller 在 PYTHONPATH=src 下抓到旧版元数据
    import re as _re

    for egg_pkg in (ROOT / "src").glob("*.egg-info/PKG-INFO"):
        txt = egg_pkg.read_text(encoding="utf-8")
        txt = _re.sub(r"^Version: .*$", f"Version: {VERSION}", txt, count=1, flags=_re.M)
        egg_pkg.write_text(txt, encoding="utf-8")

    # 1. 执行 PyInstaller 正式构建
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "build.py")], cwd=str(ROOT))
    if r.returncode != 0:
        return r.returncode

    build_out = ROOT / "build" / "dist" / "Tuji"
    # 2. 交付包卫生审计：无 data 目录、无原型/测试目录、无私人日志或运行文件
    for top_banned in ("data", "prototype", "p00-sandbox"):
        if (build_out / top_banned).exists():
            raise RuntimeError(f"打包输出目录根部混入禁止项: {top_banned}")
    for p in build_out.rglob("*"):
        if p.is_file() and (
            p.suffix == ".log"
            or p.name == "server.json"
            or p.suffix in (".db", ".sqlite")
            or ".bak_v" in p.name
        ):
            raise RuntimeError(f"交付目录混入数据库/日志/运行残留文件: {p.relative_to(build_out)}")

    # 3. 准备干净的 staging 目录
    if (RELEASE_DIR / "stage").exists():
        shutil.rmtree(RELEASE_DIR / "stage")
    STAGE.mkdir(parents=True, exist_ok=True)
    shutil.copy2(str(build_out / "Tuji.exe"), str(STAGE / "Tuji.exe"))
    shutil.copytree(str(build_out / "_internal"), str(STAGE / "_internal"))

    (STAGE / "使用说明.txt").write_text(user_manual_text(), encoding="utf-8-sig")
    (STAGE / "第三方许可证.txt").write_text(collect_third_party_licenses(), encoding="utf-8-sig")

    # 先写占位发布说明（打包后哈希在下方 zip 内文件不变，发布说明里需要整 zip 哈希会形成自引用——因此发布说明内写校验文件说明，整 zip 真实哈希写外部 .sha256 与 manifest）
    notes = release_notes_text(
        "见同目录外部校验文件 Tuji-0.1.0-win-x64.zip.sha256 及下方发布说明外部 manifest"
    )
    # 修正文案：避免让人误以为包内自含整 zip 自身哈希（自引用哈希数学上不存在固定点）
    notes = notes.replace(
        f"文件：{ZIP_NAME}\nSHA-256：见同目录外部校验文件 Tuji-0.1.0-win-x64.zip.sha256 及下方发布说明外部 manifest",
        f"整压缩包文件：{ZIP_NAME}\n整包 SHA-256 值见 zip 同目录附带的 {ZIP_NAME}.sha256 文件（压缩包内部发布说明无法包含其外层压缩包自身哈希，属于正常密码学自引用约束）。",
    )
    (STAGE / "发布说明.txt").write_text(notes, encoding="utf-8-sig")

    # 4. 打 zip（单一顶层目录 Tuji/）
    zip_path = RELEASE_DIR / ZIP_NAME
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in sorted(STAGE.rglob("*")):
            if p.is_file():
                arc = Path("Tuji") / p.relative_to(STAGE)
                zf.write(str(p), arcname=str(arc).replace("\\", "/"))

    sha256 = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    sha_file = RELEASE_DIR / f"{ZIP_NAME}.sha256"
    sha_file.write_text(f"{sha256}  {ZIP_NAME}\n", encoding="utf-8")

    root_entries = sorted(x.name for x in STAGE.iterdir())
    assert root_entries == ["Tuji.exe", "_internal", "使用说明.txt", "发布说明.txt", "第三方许可证.txt"], (
        f"顶层清单不符: {root_entries}"
    )

    manifest = {
        "app": "图迹 (Tuji)",
        "version": VERSION,
        "versioning_rule": "SemVer",
        "zip_filename": ZIP_NAME,
        "zip_path_local": str(zip_path),
        "zip_size_bytes": int(zip_path.stat().st_size),
        "zip_size_mb": round(zip_path.stat().st_size / (1024 * 1024), 2),
        "zip_sha256": sha256,
        "zip_root_entries_under_Tuji": root_entries,
        "packaged_file_count": sum(1 for p in STAGE.rglob("*") if p.is_file()),
        "build_environment": {
            "python": sys.version.split()[0],
            "pyinstaller": importlib.metadata.version("pyinstaller"),
        },
        "delivery_scope": "GitHub public release asset (authorized by user, DEC-042)",
        "p13_status": "skipped by user (DEC-039): 5,000-image benchmark and 10-min packet capture NOT verified",
    }
    (RELEASE_DIR / f"Tuji-{VERSION}-win-x64-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (ROOT / "docs" / "05-测试验收" / "evidence" / "P15-release-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
