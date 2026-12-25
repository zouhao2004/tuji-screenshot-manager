![图迹 Tuji — Windows 本地截图聚合管理](docs/assets/banner.png)

# 图迹 Tuji

> 把散落在各处的 **Steam 游戏截图**与 **Snipaste 截图**，收进一个干净、顺手的 Windows 桌面窗口。

[![Release](https://img.shields.io/badge/release-v0.2.0-0071e3)](https://github.com/zouhao2004/tuji-screenshot-manager/releases/latest)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-555)](#下载与快速开始)
[![License](https://img.shields.io/badge/license-MIT-34a853)](LICENSE)
[![Offline](https://img.shields.io/badge/privacy-100%25%20offline-brightgreen)](#隐私与安全底线)

**核心承诺：完全离线零上传 · 原图默认只读 · 删除只进系统回收站（绝不静默永久删除）**

## 下载与快速开始

普通用户**不需要安装 Python 或 Node**，直接下载打包好的绿色免安装压缩包即可：

1. 前往 [**GitHub Releases 最新版页面**](https://github.com/zouhao2004/tuji-screenshot-manager/releases/latest)（或直接下载 [`Tuji-0.2.0-win-x64.zip`](https://github.com/zouhao2004/tuji-screenshot-manager/releases/download/v0.2.0/Tuji-0.2.0-win-x64.zip)）。
2. 把 zip **完整解压**到一个普通文件夹（例如 `D://Apps//` 或桌面），进入解压出的 `Tuji` 文件夹，双击 **`Tuji.exe`**。
3. 首次打开后点击左下角 **「来源管理」→「添加来源目录」**，添加你的 Snipaste 保存文件夹或 Steam 目录即可开始浏览。

**运行环境要求**：Windows 10 / Windows 11 64 位，且系统已安装 **Microsoft Edge WebView2 Runtime**（Windows 11 一般自带，多数 Windows 10 也已具备）。软件完全离线，若检测不到 WebView2 会给出中文提示，请通过微软官方离线渠道安装后重试。

**文件校验（可选但推荐）**：在 zip 所在目录用 PowerShell 运行：

```powershell
Get-FileHash -Algorithm SHA256 .\Tuji-0.2.0-win-x64.zip
# 应与下方 v0.2.0 正式包哈希一致：
# 449ae0c9f2fabe39abdeda2ecbb42d9201b3a8d969cc8b9d84d8206852b8f4d7
```

> 软件数据默认保存在解压目录的 `Tuji/data/` 文件夹（便携模式）；若解压目录只读会自动回退到 `%LOCALAPPDATA%\Tuji` 并在界面提示。升级与卸载方法见包内《使用说明.txt》或下方文档。

## 界面预览（全部为合成演示数据，不含任何真实用户截图）

| 游戏库封面聚合 | Snipaste 日期时间线 |
|---|---|
| ![游戏库](docs/assets/screenshot-games.png) | ![Snipaste 时间线](docs/assets/screenshot-timeline.png) |

| 沉浸式原图查看器 | 完全重复副本对比整理 |
|---|---|
| ![沉浸式查看器](docs/assets/screenshot-viewer.png) | ![重复与空间](docs/assets/screenshot-dedup.png) |

## 主要功能

- **来源聚合与游戏识别**
  - 手动添加多个 Snipaste 目录、Steam 根目录（自动只扫 `userdata` 子目录，排除 `thumbnails` 小图和游戏素材图）或自定义目录。
  - Steam 游戏按 `appmanifest` 本地离线解析名称（纯数字 AppID 自动识别为游戏名，缺清单时显示占位名称）；支持自定义显示别名，优先级：**手动别名 > 本地清单名 > 默认名称**。
  - 封面只读本地 Steam `librarycache`（不联网下载），无封面时提供干净的首字占位卡。支持一键点击查找 Steam 候选目录（只列候选，确认后才收录）。
- **浏览与查找**
  - 分栏骨架：「游戏库」封面墙 →「游戏详情」、「Snipaste 时间线」（按目录筛选）、「收藏」页；按日期分组（今天/昨天/具体日期）。
  - 大图沉浸与紧凑双视图切换、缩略图宽度滑块记忆、游标分页与滚动位置保持、新截图实时监听自动入库不跳屏。
  - **简单搜索**：按文件名/路径、游戏名/别名、数字 AppID 搜索 + 日期范围组合筛选（中文输入法组词保护、`%` 通配符字面转义）。
- **沉浸式查看器与「复制图片」**
  - 直接读取原图流（非缩略图），滚轮缩放、拖拽平移、双击 Fit/100% 切换、跨页翻图、自动隐藏悬浮工具栏与右侧信息侧栏。
  - **一键复制图片到剪贴板**（右键菜单「复制图片」或查看器「复制图片」按钮 / `Ctrl+C`）：写入系统位图，可直接 `Ctrl+V` 粘贴到微信等聊天框；另有「复制路径」「定位到资源管理器」「默认程序打开」。
- **安全回收站删除（绝不永久删除）**
  - 唯一删除方式为用户明确确认后移入 Windows 系统回收站（可在回收站「还原」），代码层面禁止任何永久删除回退。
  - 路径长度 ≥240 字符（防绕过回收站直删）、体积过大、网络路径、来源离线、文件快照变化或回收站不可用时**直接拒绝删除**，绝不硬删。
- **重复与空间整理**
  - 完全重复检测（大小预筛 + SHA-256 + 逐字节核对）：区分独立副本与同一物理文件的硬链接别名，支持并排缩略图同步缩放与「设为保留」；可勾选副本经清单确认后逐项入回收站（每组强制至少保留 1 张）。
  - 空间与容量分析（逻辑容量 vs 物理文件去重估算、来源/游戏/格式/大文件统计）、区分来源离线与文件缺失，支持预览候选缩略图确认后更新索引路径（不移动原图）。
- **设置中心与数据保护**
  - 日常/高级分组真实设置（主题、默认启动页、查看器自动隐藏秒数、启动增量同步开关、缩略图缓存预算即时淘汰）。
  - 元数据 JSON 导出、SQLite 数据库在线备份与保留份数自动轮换、带完整性预检与自动回滚的数据库安全恢复（只恢复元数据，绝不触碰原始截图文件）。

### 当前版本暂未包含（明确说明，界面无假按钮）

自定义相册（建册）、标签系统、智能相册、单图备注、感知相似图片检测（相似构图去重）、普通网格多选批量管理，以及 OCR。唯一的多选场景是「重复与空间」中完全重复副本页的勾选确认清理。这些是规划中的后续方向，欢迎通过 Issues 讨论优先级。

## 隐私与安全底线

- **100% 离线**：不联网上传截图、文件名或路径，无遥测、无云同步、无自动更新下载。程序内部通信服务只绑定本机回环地址 `127.0.0.1`（外部机器无法连接），并校验随机启动令牌、HttpOnly 会话 Cookie 与 `Host` 头。
- **原图零写入保护**：扫描与索引只读打开文件，不移动、不重命名、不覆盖；应用缓存与日志均存放在独立的 `data/` 数据目录（或回退目录），与来源文件夹严格分离。
- **删除与恢复边界提示**：移入回收站后，文件**仍占用磁盘空间**（清空回收站后才真正释放）；在清空回收站之前可以从系统回收站右键「还原」。一旦清空回收站，软件无法帮你找回。数据库备份备份的是索引/收藏/设置，**不备份原图像素**，重要截图请自行保管好原文件夹。

## 常用快捷键

| 按键 / 操作 | 作用 |
|---|---|
| `←` / `→`、`Space` | 上一张 / 下一张（首尾不循环，到末尾自动跨页加载） |
| 滚轮、`+` / `-`、拖拽 | 缩放（0.2x–6x）与平移；双击切换 Fit 适应与 100% 像素 |
| `Ctrl+C` | 查看器内复制当前图片到系统剪贴板（可粘贴进聊天框） |
| `F` / `I` / `Esc` | 全屏切换 / 信息侧栏开关 / 关闭查看器（有弹窗时只关弹窗） |
| `Enter` / `Space`（卡片聚焦时） | 从网格打开大图查看器；游戏卡支持整卡点击与键盘进入 |

## 从源码构建与开发

### 技术栈

- **后端与桌面壳**：Python 3.12 + `pywebview`（WebView2 桌面窗口）+ 纯标准库本地回环 HTTP 服务（`ThreadingHTTPServer`），前端为**零 Node 依赖**的原生 ES Modules（`fetch` + CSS 设计令牌）。
- **存储与图像**：SQLite（WAL、`PRAGMA user_version` 版本迁移 + 升级前 `.bak` 自动备份）、Pillow（EXIF 方向校正、缩略图生成、缓存淘汰）、watchdog（实时目录监听）。
- **系统交互与打包**：`Send2Trash`（`IFileOperation` 现代回收站接口）、`pywin32`（Shell COM 回收站核验与还原）、PyInstaller（`--onedir --windowed` 绿色目录打包）。

### 本地运行

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock
.\.venv\Scripts\python.exe -m pip install --no-deps -e .

# 方式一：直接启动桌面窗口
.\.venv\Scripts\python.exe -m tuji

# 方式二：仅启动本地服务供浏览器访问（命令行打印带令牌的 URL）
.\.venv\Scripts\python.exe -m tuji --no-window
```

### 测试与打包

```powershell
# 静态检查、类型检查与单元测试（当前 59 项单测）
.\.venv\Scripts\python.exe -m ruff check src tests scripts
.\.venv\Scripts\python.exe -m ruff format --check src tests scripts
.\.venv\Scripts\python.exe -m mypy src
.\.venv\Scripts\python.exe -m pytest

# PyInstaller 绿色目录构建（输出到 build/dist/Tuji）
.\.venv\Scripts\python.exe scripts/build.py

# 正式交付 zip 构建（含使用说明、发布说明与第三方许可证）
.\.venv\Scripts\python.exe scripts/build_release.py

# 重新生成 README 用的合成预览图（需先运行 scripts/check_visual_p12.py --mode before 准备合成样本）
.\.venv\Scripts\python.exe scripts/generate_readme_assets.py
```

仓库中还包含大量分阶段真实 Edge 浏览器端到端脚本（`scripts/check_browser_*.py`、`scripts/check_release_p15.py` 等），均只使用系统临时目录内的合成截图测试，不读取开发者真实图库。

### 目录结构

```text
src/tuji/            后端服务（扫描、来源识别、安全回收站、重复整理、备份恢复、查看器集成）与内置前端静态资源
src/tuji/web/        原生 ES Modules 前端（app.js、viewer.js、maintenance.js、settings_page.js 等）
tests/               pytest 单元与集成测试
scripts/             构建、测试、验收与预览图生成脚本
docs/                设计规范、接口契约、决策台账、使用指南与合成预览图（docs/assets/）
pyproject.toml       项目元数据与依赖声明（SemVer 版本管理）
requirements.lock    锁定版本的完整依赖清单
```

## 文档索引

- [使用指南（备份与恢复）](docs/06-发布交付/备份与恢复指南.md) · [安全整理指南](docs/06-发布交付/安全整理指南.md)
- [快捷键与交互规范](docs/03-产品设计/快捷键与交互规范.md) · [设计令牌与组件规范](docs/03-产品设计/设计令牌与组件页面规范.md)
- [接口契约](docs/02-技术设计/接口契约.md) · [安全隐私设计](docs/02-技术设计/安全隐私设计.md) · [PRD 与需求基线](docs/01-需求分析/PRD.md)
- [决策台账](docs/00-项目总览/决策台账.md) · [更新日志 CHANGELOG](CHANGELOG.md) · [贡献与安全规则 AGENTS](AGENTS.md)

## 许可证与第三方声明

- 本项目自有代码采用 [**MIT License**](LICENSE) 开源（Copyright © 2026 zouhao2004）。
- 第三方开源组件（pywebview、Pillow、watchdog、Send2Trash、pywin32 等）按各自原许可证授权，绿色发布包内已附带完整的《第三方许可证.txt》原文汇总。
- Windows、Microsoft Edge、WebView2、Steam、Snipaste 是其各自所有者的商标；本项目为独立的第三方本地工具，与 Valve 或 Snipaste 官方无隶属关系。
- 如果你在某个地区公开分发或二次修改，请保留版权与许可证声明，并遵循当地法律法规及商标规范。
