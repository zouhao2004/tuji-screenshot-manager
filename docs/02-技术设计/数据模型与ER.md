# 数据模型与 ER 设计

- 日期：2026-12-24
- 数据库：SQLite（Python `sqlite3`，WAL 模式），文件位于便携数据目录 `data/app.db`。
- 设计原则：逻辑整理（收藏、游戏归属与别名）与原图文件位置分离；原图只读（DEC-006），所有状态都在数据库中维护。

## 1. ER 图（MVP 实建表 + 稳定版预留表）

```mermaid
erDiagram
    SOURCE ||--o{ FILE_LOCATION : "收录位置(记录来自哪个来源根)"
    GAME ||--o{ IMAGE : "归属游戏(Steam图)"
    IMAGE ||--o{ FILE_LOCATION : "逻辑图片对应物理位置"
    SOURCE ||--o{ SCAN_TASK : "扫描任务关联(可空)"

    SOURCE {
        INTEGER id PK
        TEXT kind "snipaste | steam"
        TEXT root_path "用户添加的根路径(唯一,NOCASE)"
        TEXT label "展示名称"
        INTEGER enabled "1/0"
        INTEGER watch_enabled "默认1"
        TEXT status "ok|missing|denied|offline|invalid"
        TEXT last_error "脱敏错误说明"
        INTEGER last_scan_at "unix秒"
        INTEGER created_at
    }

    GAME {
        INTEGER id PK
        INTEGER appid UK "Steam AppID"
        TEXT resolved_name "本地 manifest 解析出的名称或回退名"
        TEXT custom_alias "用户手动别名(NULL则显示resolved_name)"
        INTEGER updated_at
    }

    IMAGE {
        INTEGER id PK "逻辑图片ID(接口主用资源ID)"
        TEXT sha256 "可空,内容哈希辅助判重/后台计算"
        INTEGER width
        INTEGER height
        INTEGER sort_time "排序时间(首版取mtime秒)"
        INTEGER is_favorite "逻辑收藏0/1,不改原图"
        INTEGER game_id FK "可空; Snipaste为NULL"
        TEXT status "active|offline|deleted_recycle"
        INTEGER first_seen_at
        INTEGER updated_at
    }

    FILE_LOCATION {
        INTEGER id PK
        INTEGER image_id FK
        INTEGER source_id FK
        TEXT abs_path UK "绝对路径 COLLATE NOCASE"
        INTEGER volume_serial "卷序列号(可空,辅助判硬链接)"
        INTEGER file_index "NTFS文件索引号(可空)"
        INTEGER file_size
        INTEGER mtime_ns
        INTEGER online "1在线/0缺失或离线"
        INTEGER last_scan_gen "最后见到它的扫描代数"
    }

    SCAN_TASK {
        TEXT task_id PK "UUID"
        TEXT kind "full_scan|inc_scan"
        INTEGER source_id FK "可空(空=全部来源)"
        TEXT state "queued|running|done|failed|cancelled"
        INTEGER processed
        INTEGER indexed
        INTEGER skipped
        INTEGER total_hint
        TEXT error_summary
        INTEGER created_at
        INTEGER updated_at
    }

    SETTING {
        TEXT key PK "如 view_mode / thumb_cache_dir / cache_limit_mb"
        TEXT value_json "JSON编码值"
    }

    TAG {
        INTEGER id PK
        TEXT name UK
    }

    IMAGE_TAG {
        INTEGER image_id FK
        INTEGER tag_id FK
    }
```

> 注：`TAG` 与 `IMAGE_TAG` 属**稳定版预留表**（标签与多选未纳入 MVP），MVP 迁移脚本不创建或在预留迁移版本中创建但不开放入口；`SETTING` 保存视图模式（DEC-012）与缓存配置。

> **P10 新增（schema v4，2026-12-25 已落地）**：新增子表 **`LOCATION_HASH`**（`location_id INTEGER PRIMARY KEY REFERENCES FILE_LOCATION(id) ON DELETE CASCADE, sha256 TEXT NOT NULL, file_size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, updated_at INTEGER NOT NULL`，索引 `idx_location_hash_sha(sha256)`）。作用：按 `(file_size, mtime_ns)` 缓存位置文件内容哈希，文件大小或修改时间一变即自动视为过期重算；位置删除时随外键级联清理。v3 → v4 为纯加表迁移（`_MIGRATION_V4`），升级前自动用 SQLite backup API 生成 `.bak_v3` 备份，`PRAGMA user_version` 升为 4。

## 2. 关键实体关系与业务规则

### 2.1 重叠来源与重复索引（RSK-03）
- **场景**：用户既添加了 `D:\截图` 又添加了 `D:\截图\Snipaste`，同一张磁盘图片被两个来源根扫到。
- **规则**：
  - `FILE_LOCATION.abs_path` 规范化（`os.path.normpath(os.path.abspath(...))` + 解析 realpath 校验后存规范绝对路径）并加 **`UNIQUE COLLATE NOCASE`**（Windows 路径大小写不敏感）：同一路径**绝不会出现两行物理位置记录**。
  - 记录位置归属时若已存在该 `abs_path`，仅合并关联或保留首次来源并标记重叠（MVP 实现为：每个文件位置归属主来源 `source_id`，扫描另一来源时发现已索引路径则跳过新增，`processed` 计数为已存在）。跨来源删除时只影响该来源视图过滤，不重复占行。
  - **同文件多路径（硬链接/复制副本）**：用 Windows 文件 ID（`volume_serial` + `file_index`，通过 `os.stat` 的 `st_dev`/`st_ino` 在 Windows Python 3.12 可对应卷与文件索引）辅助识别同一物理文件的不同路径——若 `file_index` 相同则挂到**同一个 `image_id`** 下（多条 `FILE_LOCATION`）。普通复制产生的两个独立文件（不同 `file_index`）MVP 默认各自成一条 `image`，待稳定版哈希去重再合并提示，避免误合并。

### 2.2 重命名与外部移动（P00 未覆盖复杂监听全场景，规则明确）
- `watchdog` 的 `on_moved` 事件同时给出旧路径与新路径：若旧路径在库且新路径仍在授权来源内，直接**更新 `FILE_LOCATION.abs_path`**，保留 `image.id`、收藏状态与 `game_id`，不生成重复新图，不重算 sha256（mtime 变了则更新字段并按需重建缩略图）。
- 若应用未运行时外部改名/移动：启动增量扫描发现旧 `abs_path` 不存在而新 `abs_path` 出现；MVP 安全处理为：新路径入库、旧位置标记 `online=0`（保留一段观察或显示在“已缺失”过滤），不擅自删除旧记录关联的逻辑收藏（若旧位置持续缺失，可提示清理失效索引，绝不动磁盘）。

### 2.3 离线、权限不足与文件缺失分离（RSK-04）
- 来源级 `SOURCE.status`：`ok` 正常、`missing` 目录路径不存在（如盘符未挂载）、`denied` 权限拒绝、`invalid` 目录结构不合法。其中“磁盘未挂载”结合 `volume_serial` 变化/盘符可写与可读探测判断为 `offline`（状态文案展示“离线/未挂载”）。
- 位置级 `FILE_LOCATION.online`：来源正常但单个文件消失时标 `0`；来源整体离线时**批量保留原 `online` 状态但查询层因 `SOURCE.status != 'ok'` 将原图标记为不可预览**，逻辑收藏与别名全部保留。恢复挂载后下次增量扫描自动恢复。

### 2.4 并发与事务策略
- 所有扫描写入以**单事务批次**（200–500 条）提交；同一批次内 `abs_path` UPSERT，批次结束更新 `SOURCE.last_scan_at`。
- `is_favorite`、`custom_alias` 等用户数据更新使用独立短事务，不被后台扫描长事务阻塞（WAL 模式读写不互斥）。
- 删除原图成功后，`FILE_LOCATION.online` 置 0 且对应 `IMAGE.status` 置 `deleted_recycle`，所有列表默认查询过滤 `IMAGE.status='active'`，避免幽灵项。

### 2.5 版本迁移
- 用 `PRAGMA user_version` 管理整数版本号（v1 = MVP 初始表）。升级前在 `data/` 下自动复制一份 `app.db.bak_v<n>`（仅备份元数据库，不含图片，体积小）再执行迁移脚本；迁移失败回滚并保留备份，提示用户，不静默清空数据库（符合 AGENTS 数据库保护规则）。
