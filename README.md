# DiskLens · 盘镜

**离线、开源、面向个人 Windows 用户的磁盘空间管理器。** 当前版本 **v1.0.1**。

它回答三个问题：

1. **空间被谁占用了？** 只读扫描任意卷或目录，得到每个目录、每个文件、每个软件资源各占多少字节。
2. **清理会发生什么？** 每条清理建议都带风险等级、可再生的代价、恢复方式；执行前可预览，执行默认进隔离区可恢复，每一步留痕。
3. **为什么磁盘一直在变小？** 两次快照对比，看新增、删除、增长最大的文件与目录。

设计取舍是**强引擎、薄管理层**：重复文件检测交给成熟的开源引擎 Czkawka，清理由软件原生机制或隔离区完成；DiskLens 自己负责统一的空间记账模型、软件资源知识库、清理决策、安全执行与历史台账。

完全离线运行，无网络请求、无遥测；启动后所有数据只留在本机。

**实测规模**（开发者本机，打包后的命令行程序）：整盘 E: 共 273.7 万文件 + 33.4 万目录，全量只读扫描并写库 217 秒（热缓存；初版未调优 437.8 秒），进程峰值工作集 911.8 MB，快照库 1.29 GB；跳过 31,025 个重解析点，错误 3 条。完整读数与保留见 [docs/acceptance.md](docs/acceptance.md)。

**真机清理试验**（2026-12-20，v1.0.1）：在 E: 上实际隔离 7 个已审核候选（旧 V8 堆快照 4 份、旧 `.tmp` 语音工具解包与 AVD/构建产物）——计入 45.56 GB，卷空闲空间实测 +45.6 GB；其中一项做了真实「隔离 → 恢复」演练，其余验证后永久清除。全部读数、候选清单与未做的事见 [docs/acceptance.md §8](docs/acceptance.md)。

---

## 功能一览

| 模块 | 做什么 | 关键实现 |
|---|---|---|
| 只读扫描与空间分析 | 扫描卷/目录；矩形树图下钻；Top 大文件；最大目录；按名搜索 | `core/scan.py`、`core/aggregate.py`，SQLite 快照不可变 |
| 重复文件 | 真正按内容（BLAKE3）查重；给出每组可释放字节；保留一份的候选 | 外调 **Czkawka CLI 12.0.2**（MIT），只读结果，永不调用其删除 |
| 软件资源知识库 | 28 条内置规则回答「这个目录属于哪个软件、有什么用、删了会怎样」；按软件汇总占用 | `kb/`，规则 schema `disklens.rule/v1`，支持用户规则包导入/导出/版本回滚 |
| 变化追踪 | 两次快照的净变化、新增/删除文件、增长最大的文件与目录 | `core/diff.py`，SQL 联接 |
| 清理决策 | 把规则命中与重复组变成候选；给出保守 / 均衡 / 深度三档方案达成目标释放量 | `decide/`，风险 R0–R5，可解释的候选说明 |
| 安全执行与台账 | 默认隔离区可恢复；可选回收站 / 显式删除 / 白名单原生命令；受保护路径拒绝；操作可恢复/永久清除 | `execute/`，`operations` 与 `operation_items` 台账，`freed_measured` 为卷空闲空间实测差 |
| 桌面界面 | 8 页：总览、空间分析、重复文件、软件资源、变化追踪、清理中心、操作记录、知识库 | PySide6（Essentials，仅 QtWidgets/QtGui/QtCore，无 WebEngine） |
| 命令行 | 13 个命令，全部支持 `--json` 机器可读输出 | `disklens-cli.exe` 或 `python -m disklens` |

### 三个数不混

- **逻辑大小**（`logical_bytes`）：每条路径的文件内容长度之和；硬链接的每个名字都各算一次。
- **计入大小 / 唯一占用**（`charge_bytes`）：同一物理文件（`st_dev:st_ino`）第一次出现时记逻辑大小，其余硬链接记 0；目录记子树之和。**根目录的计入大小才是这份数据真实占的字节数**。
- **可释放**（`reclaimable_bytes`）：只有删除后确实能被系统回收的字节才算——硬链接为 0；重复组保留一份，只算其余独立副本。

扫描**不跟随**符号链接与目录联接（junction / reparse point），计数并跳过，不会成环或重复计数。

---

## 快速开始

### 便携版（Windows 10/11 x64，免安装）

解压 `DiskLens-v1.0.1-win-x64.zip` 到任意目录（体积见 [docs/acceptance.md](docs/acceptance.md) 的实测读数）：

- `DiskLens.exe` —— 图形界面（窗口程序，无控制台）
- `disklens-cli.exe` —— 命令行（与图形界面共用同一份运行时、内置规则与查重引擎）

整个文件夹可放在 U 盘或任意盘符，完全离线可用。首次启动会在 `%LOCALAPPDATA%\DiskLens` 下自动建库。

> 便携包是 PyInstaller 目录式分发（`DiskLens.exe` + `_internal\`），不是单文件自解压；拷贝时请整体拷贝文件夹或使用 zip。

### 从源码运行（开发模式）

要求 Python 3.11+（开发与测试用 3.12）。在 Windows PowerShell 中：

```powershell
cd E:\alice\projects\disklens
python -m venv .venv
.\.venv\Scripts\python -m pip install -e .
.\.venv\Scripts\python scripts\fetch_engines.py   # 下载并校验 Czkawka CLI 12.0.2（MIT）
.\.venv\Scripts\python -m disklens gui            # 图形界面
.\.venv\Scripts\python -m disklens --help         # 命令行
```

依赖只有 PySide6-Essentials（界面）与测试用的 pytest；其余全部是 Python 标准库。

### 运行测试与重新打包

```powershell
.\.venv\Scripts\python -m pytest tests -q          # 全量测试（offline，只用临时目录）
pwsh -File scripts\build.ps1                      # PyInstaller 目录式构建 + 生成 zip
pwsh -File scripts\smoke_built.ps1                # 对 dist\DiskLens 的成品做黑盒冒烟
```

---

## 命令行用法

```text
disklens [--version] [--db PATH] <命令> ...
```

| 命令 | 说明 |
|---|---|
| `scan <root>` | 只读扫描目录/卷并保存快照（`--json` 输出 `snapshot_id`、文件数、逻辑/唯一字节等） |
| `snapshots` | 列出历史快照（可按 `--volume` 过滤） |
| `top <snapshot_id>` | 该快照中计入大小最大的文件（`--limit`、`--min-bytes`） |
| `tree <snapshot_id>` | 目录层级占用（`--rel` 下钻、`--depth`） |
| `diff <a> <b>` | 两次同根快照的差异 |
| `dupes <root>...` | 用 Czkawka 查找重复文件并存库（`--min-size`，默认 8192 字节） |
| `rules list\|validate\|import\|export\|versions\|rollback` | 查看 / 校验 / 导入 / 导出 / 版本 / 回滚规则库 |
| `software <snapshot_id>` | 按规则匹配并汇总软件资源占用 |
| `plan <snapshot_id> --target-gb N` | 生成三档清理方案（`--include-stat` 并入 ≥1 GB 超大文件 R3 候选） |
| `apply <snapshot_id> --candidate ID...` | 执行选中候选（默认按候选方式，通常是隔离区）；加 `--yes` 跳过交互确认 |
| `ops list\|show\|restore\|purge` | 操作台账：查看、从隔离区恢复、永久清除隔离文件 |
| `engines` | 查重引擎状态（Czkawka 版本与路径） |
| `gui` | 启动图形界面 |

一个典型的只读探索流程（实际输出示例见 [docs/acceptance.md](docs/acceptance.md)）：

```powershell
disklens scan E:\alice                          # → 快照 #1
disklens top 1 --limit 20
disklens tree 1 --depth 2
disklens dupes E:\Downloads --min-size 8192     # 真实 Czkawka 查重 → 运行记录入库
disklens software 1                             # 规则命中的软件资源
disklens plan 1 --target-gb 5                   # 三档方案；候选 ID 从输出/JSON 取
disklens apply 1 --candidate "<候选ID>" --yes   # 默认移入隔离区（可恢复）
disklens ops list                               # 每次执行的状态、计划/已执行/实测释放
disklens ops restore <操作ID>                   # 隔离项搬回原路径
disklens ops purge <操作ID>                     # 永久清除隔离区文件，释放字节入账
disklens diff 1 2                               # 两次扫描之间发生了什么
```

说明：

- 所有命令都支持 `--json`（进度与错误走标准错误，JSON 只走标准输出）。`--db PATH` 可写在主命令或子命令后。
- 退出码：`0` 成功；`1` 业务错误 / 校验失败 / 操作未完成；`2` 参数错误、未知候选 ID、非交互终端未加 `--yes`；`130` 中断。
- `apply` 没有 `--yes` 且不是交互终端会拒绝执行（防脚本误触）；交互终端下会要求输入 `yes`。
- `plan` 文本表格里长候选 ID 可能被截断，脚本里请用 `--json` 读取完整 `id`。
- 数据目录默认 `%LOCALAPPDATA%\DiskLens`，可用环境变量 `DISKLENS_DATA_DIR` 指向别处（测试与冒烟脚本正是这样隔离的）。

---

## 图形界面

`DiskLens.exe`（或 `python -m disklens gui`，可加 `--db PATH`）启动主窗口：左侧深色导航 8 页，右侧浅色内容区。

| 页面 | 你能做什么 |
|---|---|
| **总览** | 本机固定卷容量与使用率；引擎状态（Czkawka 是否可用）；最近快照摘要；数据目录与版本；「立即扫描」入口 |
| **空间分析** | 选卷或目录 → 后台扫描（进度、取消）→ 矩形树图（点击下钻、面包屑、悬停看路径与占比）+ Top 大文件 + 最大目录；可打开历史快照 |
| **重复文件** | 选范围与最小大小 → 后台调 Czkawka → 结果组、文件清单、可释放字节 → 一键把重复候选加入清理中心 |
| **软件资源** | 选快照 → 按软件汇总占用与资源条目；展开明细；未归属空间的提示 |
| **变化追踪** | 选同一卷的两次快照 → 净变化、时间线、增长最大的目录/文件、新增与删除文件 |
| **清理中心** | 输入目标释放量（GB）→ 生成保守 / 均衡 / 深度三档方案 → 勾选候选（R3 默认不勾并标「需审核」）、展开说明、预览、二次确认 → 执行（默认隔离区，可选回收站）→ 进度与结果 |
| **操作记录** | 操作列表与明细；对隔离项「恢复」或「永久清除隔离区」 |
| **知识库** | 内置 + 用户规则浏览；导入规则包（校验失败整包拒绝）、导出、查看版本并回滚 |

长任务（扫描、查重、生成方案、执行、恢复/清除）在后台线程执行，界面不阻塞；扫描、查重、方案生成、执行均可取消。界面使用微软雅黑，Fusion 风格自绘主题，不依赖 WebEngine。

---

## 清理安全模型

### 风险等级 R0–R5

| 等级 | 含义 | 典型 | 三档方案 |
|---|---|---|---|
| R0 | 明确可再生的临时资源 | 临时文件、浏览器/着色器/缩略图缓存、程序崩溃转储 | 保守 ✅ 均衡 ✅ 深度 ✅ |
| R1 | 可重新下载或重建的缓存 | pip/uv/npm/pnpm/cargo/gradle/conda 缓存、AI 模型缓存、Hugging Face 等 | 保守 ❌ 均衡 ✅ 深度 ✅ |
| R2 | 内容重复的副本 | 重复文件（保留一份，其余可移走） | 保守 ❌ 均衡 ✅ 深度 ✅ |
| R3 | 需逐项审核 | 超大文件（≥1 GB，仅 `--include-stat` / 界面手动加入）、Windows 错误报告/崩溃转储 | 仅深度，且标「需审核」，默认不勾选 |
| R4 | 信息类：涉及个人数据或官方明确不建议手删 | 微信数据目录、Office 文件缓存 | 永不可清理，仅展示说明 |
| R5 | 不建议触碰 | （保留档位） | 永不可清理 |

三档方案（`decide/planner.py`）：

- **保守**：只清 R0。
- **均衡**：R0 + R1 + R2。
- **深度**：R0–R3（R3 必须逐项审核）。

按风险权重从低到高贪心选取，累加到达目标释放量即停；某档全部可选还不够时如实标 `feasible=false`（附全选合计），不凑数。内置 28 条规则全部 `auto_clean=false`：**DiskLens v1.0 不做自动清理**，每次执行都需要你明确选择候选并确认。

重复组保留哪一份由确定性规则给出：修改时间最早 → 路径较短 → 字典序；候选 `paths` 只包含要移走的其余副本，可释放字节只算这些独立物理副本。

### 执行方式

- **隔离区（默认，`quarantine`）**：把文件移到 `%LOCALAPPDATA%\DiskLens\quarantine\op-<操作ID>\files\`，并写 `manifest.json`（原路径、隔离位置、大小、修改时间、状态）。可 `ops restore` 原路径搬回（目标已存在则该条失败、不覆盖）；`ops purge` 才真正永久删除。
- **回收站（`trash`）**：调用 Windows `SHFileOperationW` 进系统回收站，可在资源管理器里还原。
- **显式删除（`delete`）**：直接删除，**不可恢复**；只在你明确强制该模式时使用。
- **原生命令（`native_cli`）**：只对白名单四种缓存生效——`pip.cache` → `pip cache purge`；`uv.cache` → `uv cache clean`；`npm.cache` → `npm cache clean --force`；`pnpm.store` → `pnpm store prune`。规则文件里的 `native_command` 不能任意执行；适配器不可用或失败时自动回退到隔离区，并在台账里记录 fallback 原因。

### 受保护路径（fail-closed，任何模式都拒绝）

Windows 目录（`%WINDIR%` 本身、System32、WinSxS、Installer；`%WINDIR%\Temp` 例外放行）、Program Files / Program Files (x86)、ProgramData 的 Windows 开始菜单、`$RECYCLE.BIN`、System Volume Information、UNC 共享根、卷根目录本身、重解析点本身；用户重要目录 Documents / Desktop / Pictures / Videos / Music 及其 OneDrive 对应目录。路径检查会归一化大小写、斜杠、尾部空格与点，并剥离 `\\?\` 前缀；无法映射的 NT 命名空间一律拒绝。另外，*规则校验*（不是执行护栏）还拒绝把 Downloads 与各用户目录根本身写成规则的清理目标，所以内置与用户规则不会把整个下载文件夹当作可清理资源。

### 台账与读数

- 每次执行写 `operations`（模式、状态、开始/结束时间、计划/已执行/实测释放字节、清单路径、摘要）与 `operation_items`（每个路径的 done/skipped/failed、错误、规则、风险、验证标志）。
- **已执行字节**（`executed_bytes`）= 成功条目的计入字节；**实测释放**（`freed_measured`）= 执行前后卷空闲空间的真实差值。隔离到同一个卷里不会让卷空闲空间变多，所以此时实测释放为 0 是正确读数——只有 `purge`（或回收站清空/直接删除）才真正释放。
- 状态：全部成功 `done`；部分失败 `partial`；全部失败或跳过 `failed`；中途取消 `cancelled`。
- 意外异常会尽力把操作收尾为 `failed` 并记录摘要，不会留一个永远「运行中」的账。

---

## 数据放在哪里

默认数据目录 `%LOCALAPPDATA%\DiskLens`（可用 `DISKLENS_DATA_DIR` 覆盖）：

```text
disklens.db                          SQLite（WAL，user_version=1）：快照/条目/规则命中/重复组/操作
quarantine\op-<id>\files\...         隔离区文件
quarantine\op-<id>\manifest.json     隔离清单（恢复/清除依据）
kb\user-rules\*.json                 用户规则（同 id 覆盖内置）
kb\backups\*.json                    规则库导入前快照（可回滚）
kb\history.jsonl                     规则库变更历史
```

环境变量：

| 变量 | 作用 |
|---|---|
| `DISKLENS_DATA_DIR` | 覆盖应用数据目录（数据库、隔离区、用户规则） |
| `DISKLENS_CZKAWKA` | 指定 `czkawka_cli.exe` 路径 |
| `DISKLENS_VENDOR_DIR` | 指定 `vendor` 目录位置 |
| `DISKLENS_NATIVE_DRYRUN`（测试用） | 非空时原生命令适配器只解析不执行 |

快照是只读的：扫描写入后不再被分析修改；`diff`、`plan`、`software` 都只读快照。删除快照只删记录（界面在历史列表提供）。

---

## 知识库

内置 28 条规则（`src/disklens/kb/rules/*.json`），一规则一文件，schema `disklens.rule/v1`。当前分布：

| 分类 | 规则（风险 · 置信度 · 方式） |
|---|---|
| Windows（5） | `windows.temp` R0 high quarantine · `windows.thumbnails` R0 medium · `windows.inetcache` R0 medium · `windows.crashdumps` R3 high · `windows.wer` R3 medium |
| 浏览器（3） | `browser.edge.cache`、`browser.chrome.cache`、`browser.firefox.cache` — R0 medium quarantine |
| 开发缓存（8） | `pip.cache`、`uv.cache`、`npm.cache`、`pnpm.store` — R1 high **native_cli**；`cargo.registry-cache`、`gradle.caches` — R1 high quarantine；`yarn.cache`、`conda.pkgs` — R1 medium quarantine |
| AI（5） | `huggingface.hub`、`ollama.models`、`lmstudio.models`、`torch.hub` — R1 high quarantine；`lmstudio.legacy-models` R1 medium quarantine |
| 即时通信（2） | `discord.cache` R0 medium quarantine；`wechat.files` R4 medium **informational** |
| 游戏（1） | `steam.htmlcache` R0 medium quarantine |
| 创作（1） | `adobe.media-cache` R0 medium quarantine |
| 驱动（2） | `nvidia.shader-cache`、`amd.dxcache` — R0 medium quarantine |
| 办公（1） | `office.filecache` R4 high **informational** |

- 置信度 `high` 的 13 条均有官方文档引用；`medium` 的 15 条路径或语义来自社区/Q&A/厂商排障资料，每条在 `notes` 里说明原因并附 `references`；没有 `low`。
- 官方明确警告手删可能损坏应用的数据（`office.filecache`）或个人数据（`wechat.files`）只作 R4 信息展示，不可清理。
- 内置规则不触碰 `%WINDIR%`、Program Files、盘符根、用户目录根。原方案提到的「Windows Update 下载缓存」位于 `%WINDIR%\SoftwareDistribution\Download`，与本安全约束冲突，因此未收录。
- 规则命中按路径前缀 glob 展开（`%VAR%` 用本机环境变量展开）；同一快照内嵌套命中的子树不重复计字节（父项扣除子项）；只累加文件行（目录行已含子树和）。
- 自定义规则：照 schema 写 JSON，用 `disklens rules validate <文件>` 校验，`disklens rules import <文件>` 导入，或用界面知识库页导入规则包（`{ "rules": [...] }`）。导入前全量校验，任一非法整包拒绝；导入前自动备份当前用户规则，可 `rollback`。

详见 [docs/knowledge-base.md](docs/knowledge-base.md)。

---

## 已知边界与诚实声明

v1.0.1 是完整可用的稳定版；下面这些是**已知的**边界，不藏：

- **没有增量扫描 / USN 日志索引**：每次 `scan` 都是完整遍历（只读）。变化追踪基于两次完整快照的对比，不是实时文件系统监控。
- **没有实时防护、定时清理或自动清理**：内置规则全部 `auto_clean=false`，不做后台删除。
- **分配大小（allocated_bytes）在 Windows 上留空**：Python 的 Windows `stat` 没有 `st_blocks`，DiskLens 不假装知道簇对齐后的分配大小；用逻辑字节、计入字节与卷级实测空闲差代替。
- **便携包约 147 MB（文件夹），远大于最初构想的「安装包 ≤30 MB」**：这是 Python + Qt 运行时的成本，已在设计阶段如实放弃该指标；换来的好处是零安装、零联网、离线可用。可裁剪（如去掉软件 OpenGL 回退）但 v1.0 未做。
- **没做「Everything」集成**：Everything 不是开源软件且需常驻服务；BleachBit 的 GPL 规则未复用。查重来自 Czkawka（MIT，随包）。
- **原生命令只执行白名单四种**，且本机未实际执行真实 `pip/uv/npm/pnpm` 清理命令，只用干跑阀与单元测试验证了分发/回退逻辑（见验收文档）；它们的真实效果取决于你机器上这些工具是否存在。
- **回收站模式**走 `SHFileOperationW`，受 260 字符路径限制；超长路径会记为失败。该路径在测试中对临时文件真实验证过一次。
- **隔离是「搬移」不是「压缩」**：同一卷里隔离不会立即释放空间，`purge` 才释放；`freed_measured` 如实显示 0。隔离区仍在原卷上。
- **界面**：自动化测试全部在 Qt offscreen 平台运行（真实布局渲染截图 + 8 页数据填充 + 后台线程链路），**没有在真实桌面上弹窗做人工目视验收**；用真实 Windows 平台启动的成品只做过后台存活与建库检查。
- **界面两处小粗糙**：软件资源页的规则分析在主线程同步执行（超大快照可能短暂停顿）；恢复/永久清除不提供取消按钮（操作通常很短）。
- **内置规则的路径边界**：28 条内置规则按 Windows 默认用户目录（`%LOCALAPPDATA%`、`%APPDATA%`、`%USERPROFILE%`，本机在 C:）展开，因此扫描 E:/D: 等非系统盘时通常一条也不命中；自定义/迁移到其他盘的缓存需用 `rules import` 导入自己的规则包（本机 E: 清理即如此），或先用查重。磁盘根列表是只读的，规则只匹配其快照根内的路径。
- **大盘上的深层 `tree` 较慢**：本机 307 万行 E: 快照上，根级 `tree --depth 1` 很快，但 `tree --rel alice/.dsh --depth 2` 超过 120 秒未返回（被中止）；该子命令在大快照上的深浅层性能未优化。
- **取消语义**：扫描、查重、方案生成、执行可取消；取消扫描得到 `cancelled` 快照（已扫部分保留且自洽）；取消查重会终止 Czkawka 子进程并清理临时文件。
- **硬链接的计入归属**：同一物理文件的计入字节记在扫描中第一次遇到的名字上，其余名字为 0；若两次扫描遍历顺序变了，diff 按路径看可能出现「此消彼长」而物理净变化为 0——这是按路径记账的固有语义，总净变化仍正确。
- **`apply` 的候选集合在执行时重新构建**：`apply` 会根据当前快照、规则、最近一次查重记录重新生成候选再按 ID 匹配；快照或规则被删改后旧 ID 可能找不到（会列出未知 ID 并退出 2）。
- **未签名、无自动更新**：Windows SmartScreen 可能提示未知发布者；没有更新通道。
- **规则时效**：软件缓存路径会随版本变化（15 条 medium 已显式标注不确定性）；导入自己的规则或修正规则包即可扩展，不依赖发版。

---

## 文档

- [docs/architecture.md](docs/architecture.md) —— 架构契约（数据模型、SQLite 表、各模块接口）
- [docs/knowledge-base.md](docs/knowledge-base.md) —— 知识库 schema、内置规则清单与来源、扩展方式
- [docs/acceptance.md](docs/acceptance.md) —— v1.0 验收矩阵、实测读数、未验证边界
- [CHANGELOG.md](CHANGELOG.md) —— 版本记录
- [THIRD-PARTY.md](THIRD-PARTY.md) —— 第三方组件与许可

## 许可证

DiskLens 自身代码以 [PolyForm Noncommercial License 1.0.0](LICENSE) 发布（仅限非商业用途）。第三方组件见 [THIRD-PARTY.md](THIRD-PARTY.md)：Czkawka（MIT）、PySide6 / Qt（LGPL-3.0）、Python（PSF）、SQLite（公共领域）。
