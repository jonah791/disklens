# DiskLens 工作记忆（项目域）

> 本文件是 DiskLens 这个项目的**工程现场手册**：坐标、命令、不变量、踩过的坑、当前状态。给人读的说明在 [README.md](README.md)，模块契约正本在 [docs/architecture.md](docs/architecture.md)。
> 准入：只写「下次动手前需要知道的事」。会变的状态写日期；参数与读数以实测为准。

## 坐标

- 项目根：`E:\alice\projects\disklens`（独立 git 仓 `main`，`jj git init --colocate`；外层 `E:\alice` 大仓不管这个目录）。
- Python：`.venv\Scripts\python.exe`（3.12.11）。只装了 `PySide6-Essentials`、`pytest`、`pyinstaller`；**不要**装全量 PySide6（带 WebEngine，667 MB，卸载后残留 DLL 曾导致 QtWidgets 导入失败，只能删 venv 重建）。
- 查重引擎：`vendor\czkawka\czkawka_cli.exe`（12.0.2，MIT，48.7 MB，sha256 `EB7C2009…88ED1A`，不入 git）。缺了运行 `.venv\Scripts\python.exe scripts\fetch_engines.py`。
- 构建产物：`dist\DiskLens\`（`DiskLens.exe` + `disklens-cli.exe` + `_internal\`），`dist\DiskLens-v<ver>-win-x64.zip`。`build/`、`dist/` 不入 git。
- 运行时数据默认 `%LOCALAPPDATA%\DiskLens`；测试/冒烟/基准一律用 `DISKLENS_DATA_DIR` 指到临时目录，绝不碰真实用户缓存做破坏性操作。

## 常用命令

```powershell
cd E:\alice\projects\disklens
$env:QT_QPA_PLATFORM = 'offscreen'            # UI 测试与离屏验证用；不加会尝试开真实窗口
.\.venv\Scripts\python.exe -m pytest tests -q
.\.venv\Scripts\python.exe -m disklens --help
.\.venv\Scripts\python.exe -m disklens gui --db E:\tmp\x.db
pwsh -File scripts\build.ps1                  # 约 1.5 分钟；-SkipZip 跳过压缩
pwsh -File scripts\smoke_built.ps1            # 成品黑盒冒烟（隔离临时目录）
```

## 不变量（动手前必须知道）

- **元数据用 `os.lstat(entry.path)`，不要用 `entry.stat()`**：Windows + Python 3.12.11 实测 DirEntry.stat 返回 `st_dev=0, st_ino=0, st_nlink=0`，会把所有文件算成同一硬链接（详见 architecture §6.1）。
- `file_key = f"{st_dev:x}:{st_ino}"`；同一物理文件首次出现记 `charge_bytes=logical`，其余硬链接 0；目录 `charge_bytes` = 子树和；根 `charge_bytes == unique_bytes`。三数（logical / charge / reclaimable）不可混。
- 重解析点（symlink/junction/0x400）一律不跟，计 `reparse_skipped`。显式指定的根总是进入。
- 子树求和的 SQL **只加文件行**：`SUM(CASE WHEN is_dir=0 THEN charge_bytes ELSE 0 END)`。目录行已含子树和，再加就重复计数。
- 快照不可变；`rel_path` 用 `/`、根 `""`；时间戳为带时区 ISO8601。
- 重复候选：每组保留 1 份（`(mtime_ns or 0, len(path), path)` 最小者），`paths` = 其余要移除的路径，`bytes = reclaimable_bytes`。
- 规则禁止 `%WINDIR%`、Program Files、盘符根、用户 Shell 目录根；R4/R5 只能 `informational`；内置规则全部 `auto_clean=false`。
- 执行默认 `quarantine`（`%LOCALAPPDATA%\DiskLens\quarantine\op-<id>\files\` + `manifest.json`）；永不调用 Czkawka 的删除参数（恒 `-D NONE`）；`delete` 只在显式强制时用。
- `freed_measured` 是卷空闲空间实测差：同卷隔离≈0 是正确读数，`purge` 才真正释放。`executed_bytes` 是已执行条目的计入字节。
- `mode="mixed"` 的操作若存在隔离 manifest 也可恢复（CLI `apply` 默认就是 mixed）。
- 原生命令只认 `execute/native.py` 白名单里的规则 id（`pip.cache`/`uv.cache`/`npm.cache`/`pnpm.store`）；`native_command` 字段只展示。失败/不可用自动回退隔离并记录。

## 踩过的坑 / 事实

- `os.DirEntry.stat()` 的零 inode 问题见上。
- Czkawka 12.0.2 CLI：`-d` / `-e` 每个目录都要重复写 flag；`-p` 的 pretty JSON 是按大小字符串作键的对象 → 值 = 组列表 → 文件记录（`path/modified_date(Unix 秒)/size/hash`）；带 `-W` 找重复退出码为 0；路径被转小写；无重复输出 `{}`。
- PowerShell 不支持 heredoc；多行脚本写成文件再执行。
- 基准/冒烟里从 PowerShell 启动带尾反斜杠引号的参数要小心转义（`"E:\"` 会把引号转义掉）；本项目 `smoke_built.ps1` 已用隔离临时目录且正常。
- `disklens --json` 的进度/错误走 stderr，JSON 只走 stdout；`plan` 文本表格里长候选 ID 可能截断，脚本用 `--json` 取。
- 界面离屏验证需要字体目录：`QT_QPA_FONTDIR=C:\Windows\Fonts`，否则字形是方块（仅 offscreen 现象）。
- 其他会话可能正在用 web 宿主；本项目完全独立，不需要也不应该重启任何宿主服务。
- **`_subtree_stats` 不能改回 `substr(...)=prefix` 或单条 `OR` 查询**（v1.0.1 实测）：307 万行 E: 快照上每条 claim 25 秒；SQLite 对 `OR` 还会选 `idx_entries_snap_charge` 全扫。必须是「精确行 + 前缀范围两查」（`matcher.py`）。改完用真实快照跑一次 `software 1`：应 <1 秒。
- **内置 28 条规则默认只展开到用户目录（本机 C:）**：扫 E:/D: 默认 `software`/`plan` 命中 0 条（不是坏了）。要给 E: 清自定义缓存，用 `rules import` 导入用户规则包（本机用户规则落在 `%LOCALAPPDATA%\DiskLens\kb\user-rules`，不入仓库）。
- **便携版放 `E:\alice\_tmp\` 下运行会被本机安全策略拒绝写 `%TEMP%`/用户目录**（`PermissionError`/`unable to open database file`）；放 `dist\`、项目目录或常规解压目录即可。

## 当前状态（2026-12-20 中午）

- 版本 **1.0.1**；249 条测试通过（约 25 秒）；成品冒烟 23/23；v1.0.0 的 E: 整盘基准（热缓存）217 秒 / 峰值工作集 911.8 MB / 库 1.29 GB；初版 437.8 秒。全部读数、保留与未验证边界见 [docs/acceptance.md](docs/acceptance.md)，原始摘要在 `docs/benchmarks/`。
- **2026-12-20 真机清理试验**（在真实默认数据目录 `%LOCALAPPDATA%\DiskLens` 上，不是临时隔离）：快照 #1 扫描 E: 2,738,378 文件/334,039 目录（本次 515.4 秒，DB 在 C:）；因内置规则不命中 E:，导入 4 条用户规则（`disklens-e.dsh-heap` / `.tmp-voice` / `.tmp-android-avd` / `.tmp-flutter-build`）。操作 #1 隔离 `alice/.tmp/passbook-build` 后 `ops restore` 验证 13,251 文件回原处；操作 #2 隔离 7 项（planned 45,558,220,238 B，`freed_measured` 45,607,387,136 B）并 `ops purge 2` 永久清除（62,355 文件，逻辑合计 48,699,869,419 B，实际 E: 空闲 199.25→244.84 GB）。详见 `docs/acceptance.md §8`。**不要把真实数据目录当测试夹具乱删**；该用户规则包暂留用于 E: 后续维护。
- 扫描性能要点：SQLite 默认 2 MB 页缓存会被 4 个二级索引的随机写打爆；`core/scan.py` 扫描期间临时设 `PRAGMA cache_size=-524288`（512 MB）并把批大小提到 10,000 行，结束后恢复。再调优前先看 `docs/benchmarks/` 的两个对照。
- v1.0.1 修复两处真机试验暴露的问题：规则子树统计走索引（`software 1` >120 秒 → 0.79 秒）；目录内硬链接在 `path_bytes` 只计一次（原先 `executed_bytes` 比 `planned_bytes` 多 3.14 GB）。历史操作 #2 台账保留旧口径值不改写。
- 已完成 v0.1 盘清 → v1.0.1 的全部规划功能；未做且不假装做了的：USN 增量索引、Everything 适配、定时/自动清理、安装包签名与自动更新、大盘深层 `tree` 性能。

## 这个文件是怎么长大的

- 触发点：① 踩了一个下次还会踩的坑（写事实 + 怎么绕）；② 契约发生变化（写新口径 + 指向 architecture §6）；③ 状态读数更新（带日期）。
- 准入：删得掉过时状态，删不掉不变量。不写教程、不抄 README、不抄整份规则清单。
- 健康读数：本文件应保持一屏左右；每次版本发布时顺手核对「当前状态」一节。
