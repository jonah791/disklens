# DiskLens 验收矩阵与实测读数（v1.0.0 + v1.0.1）

> 验收日期：2026-12-19（UTC+8）。所有读数来自本机真实运行；可复现的命令附在每节。
> 判据：**别人照着能复核**。凡是没验过的写在最后一节，不混进「通过」。

## 0. 总览

| 维度 | 结果 |
|---|---|
| 版本 | 1.0.1（`disklens.__version__` 单一真源；1.0.1 为真机清理试验后的补丁版） |
| 自动化测试 | **249 passed**（`pytest tests -q`，约 25 秒；1.0.0 时 247，1.0.1 在知识库与执行各 +1 回归测试；UI 冒烟在 `QT_QPA_PLATFORM=offscreen` 下运行） |
| 成品黑盒冒烟 | **23 / 23 项通过**（`pwsh -File scripts\smoke_built.ps1`，对 `dist\DiskLens` 两个 exe 在隔离临时目录跑完整链路；v1.0.1 重建后复核，见 §8）；v1.0.0 时另把 zip 解压到独立目录后再跑同一脚本同样 **23 / 23** |
| 便携分发 | 文件夹 **约 146.8 MB**（240 余个文件）；zip **约 57.4 MB**（约 60.2 MB 十进制；由 `scripts\build.ps1` 生成，含 `docs\`、README、CHANGELOG、LICENSE、THIRD-PARTY） |
| 全盘扫描（E:，3.07M 行） | **217.0 秒**（最终版，热缓存）；峰值工作集 **911.8 MB**；库 **1.294 GB**。初版无调优为 437.8 秒 / 342.8 MB 峰值（见 §4） |
| 平台 | Windows 11 x64 本机；Python 3.12.11；PySide6-Essentials 6.12.1；PyInstaller 6.22.3；Czkawka CLI 12.0.2 |

复现全量测试与成品冒烟：

```powershell
cd E:\alice\projects\disklens
$env:QT_QPA_PLATFORM = 'offscreen'
.\.venv\Scripts\python.exe -m pytest tests -q
pwsh -File scripts\build.ps1          # 重新生成 dist\DiskLens 与 zip（约 1.5–2 分钟）
pwsh -File scripts\smoke_built.ps1    # 隔离临时目录黑盒验收（约 20 秒）
```

## 1. 自动化测试明细（249 条；v1.0.0 为 247，v1.0.1 新增 2 条回归测试）

| 测试文件 | 条数 | 覆盖要点 |
|---|---|---|
| `tests/test_scan.py` | 18 | 扫描计数与三数口径、硬链接首个计账、junction/符号链接跳过计数、空/缺根/非目录 `ValueError`、根不可列目录 `failed`、子目录/条目错误计数、截断 `max_entries`、取消保留自洽、显式 id 不复用、**同目录 4 个不同文件 charge 各计自身**（回归 Windows `DirEntry.stat` 零 inode） |
| `tests/test_aggregate.py` | 10 | summary/children/top/largest_dirs/treemap（深度、溢出合并节点）/search（LIKE 转义、大小写） |
| `tests/test_diff.py` | 10 | 同根可比（大小写/尾分隔符归一）、跨根/跨卷拒绝、新增/删除/增长/缩减字节和只算文件、grew_files/grew_dirs/added/removed/top_dirs、limit 独立生效 |
| `tests/test_czkawka.py` | 14 | **真实 Czkawka 12.0.2**：status 版本、缺二进制降级、两组重复（含中文路径）组数/排序/可释放字节/digest/mtime、阈值/排除目录/多根、纯硬链接组缺席、真文件+硬链接+副本可释放仅 1 份、预置取消与运行中取消、进度行、解析器防御分支 |
| `tests/test_kb.py` | 104 | schema/validate 必填与安全禁令（%WINDIR%、Program Files、盘符根、用户目录根、UNC、`..`）、28 条内置规则加载与逐条合法、置信度/风险/方式分布、规则 id 唯一、matcher 子树计入（只加文件行）、嵌套扣减、跨根不误匹配、真实 `core.scan` 快照集成（含硬链接 charge=0）、software_summary、RuleStore 导入整包拒绝/自动备份/版本/回滚/损坏备份报错/导出；**v1.0.1：子树索引范围边界（不吞前缀兄弟 `Cache2` / `Cache-x`）** |
| `tests/test_decide.py` | 42 | 风险权重与标签、规则候选字段/说明/路径、重复候选 keeper 规则与 `paths`=其余副本、重叠丢弃与 meta、stat 候选过滤/limit、`build_candidates` 三来源与排序、native_cli 可用/不可用/抛错降级、三档方案、深度档 R3 标 `requires_review` 且不改输入、贪心到目标、不可达成全选、R4/R5/零字节永不入选、平局规则 |
| `tests/test_execute.py` | 37 | guards 保护路径（含尾空格点归一、`\\?\`、NT 命名空间、junction 拒绝）、隔离搬移/manifest/恢复冲突/重试/purge 幂等/已 purge 后恢复报错、`os.replace` 失败回退、取消、native 白名单与失败回退 quarantine、mixed 可恢复、状态判定、freed_measured 实测、记录与异常收尾；其中回收站 `SHFileOperationW` 在临时文件上真实成功过一次；**v1.0.1：目录内硬链接只计一次** |
| `tests/test_cli.py` | 10 | 全命令树文本与 JSON 双模式、rules 校验/导入导出/版本/回滚、用户规则→software→plan→apply（隔离）→ops show→restore→再 apply→purge、未知候选与未确认退出码、交互确认拒绝/接受、真实 Czkawka 查重进入 plan 成 `dup:` 候选、diff 语义 |
| `tests/test_ui_smoke.py` | 4 | offscreen：Treemap 布局/绘制/悬停/点击/聚合块；零快照启动 8 页切换与截图；夹具数据下 8 页全部真实填充（两快照、规则包、查重、手工台账）；真实 QThread 链路 PlanWorker → ExecuteWorker → RestoreWorker → 总览触发 ScanWorker；R3 默认不勾；规则导入/导出对话框与版本回滚 |

## 2. 里程碑对照（v0.1 → v1.0）

| 里程碑 | 交付 | 判据与读数 | 状态 |
|---|---|---|---|
| **v0.1 盘清** | `core/scan.py`、`core/aggregate.py`、快照不可变 | 18+10 条测试；成品冒烟：7 文件 5 目录，逻辑 56,356 字节，唯一占用 39,972 字节（硬链接只计一次、junction 不跟随）；真实目录 7 个大文件含硬链接实测口径一致 | ✅ |
| **v0.2 查重 / 预览 / 执行** | `engines/czkawka.py`、`execute/*` | 14 条真实引擎测试；36 条执行测试；成品冒烟：重复组 1 组可释放 16,384 字节，balanced 方案选中 `dup:` 候选 → 隔离 executed=16,384、freed_measured=0（同卷，正确）→ restore 文件回原处 → 再 apply + purge 释放 16,384 字节 → 台账保留 2 条记录 | ✅ |
| **v0.3 软件资源知识库** | `kb/*`、28 条内置规则 | 103 条测试；28 条全部通过校验；high 13 / medium 15；R0 11 / R1 13 / R3 2 / R4 2；quarantine 22 / native_cli 4 / informational 2；内置全 `auto_clean=false` | ✅ |
| **v0.4 变化追踪** | `core/diff.py`、界面变化追踪页 | 10 条测试；成品冒烟：新增 1 文件（5,000 B）+ 一个文件增长 952 B → delta 5,952 B 对账一致 | ✅ |
| **v0.5 软件聚合** | `matcher.software_summary`、`software` 命令、界面软件资源页 | 103 条知识库测试含真实扫描快照集成：TestCache 子树 1,368 B（含硬链接 0、无目录重复计），父目录剩余 50 B，合计 1,418 B 等于 Local 目录 charge | ✅ |
| **v0.6 目标空间优化** | `decide/candidates.py`、`planner.py`、清理中心页 | 42 条测试；成品冒烟：目标 10,000 B → 三档方案，balanced 选 1 项 16,384 B 可达成；保守档如实不可达成；R3 仅深度档且 `requires_review` | ✅ |
| **v0.7 性能 / 增量** | SQLite 页缓存调优（扫描期间 `cache_size=-524288` 即 512 MB，批大小 2,000 → 10,000 行/批）、基准 | 见 §4：全盘 2.737M 文件 **217.0 秒**、峰值 **911.8 MB**，达成「<5 分钟、<1.5 GB」目标；**增量索引（USN Journal）未实现** | ✅ / 缺口如实标注 |
| **v1.0 稳定 / 恢复 / 扩展接口** | 恢复/清除、规则包导入/导出/回滚、PyInstaller 分发、文档、许可证 | v1.0.0：247 测试全绿；成品冒烟 23/23；zip 可解压运行；MIT；文档六件 | ✅ |
| **v1.0.1 真机清理试验修复** | 规则子树索引查询；目录内硬链接计入去重 | 249 测试全绿；真实 307 万行快照 `software 1` **0.79 s**（原 >120 s 未返回）；真实 E: 清理 +45.6 GB（§8） | ✅ |

## 3. 成品（dist\DiskLens）黑盒验收读数

`scripts\smoke_built.ps1` 的实际输出（v1.0.0 重建后复核，23 项全 PASS；测试数据全在系统临时目录的隔离夹具中，`DISKLENS_DATA_DIR` 指向临时目录，不触及真实用户缓存）：

```text
PASS  version  disklens 1.0.0
PASS  bundled czkawka available  czkawka 12.0.2 ...\dist\DiskLens\_internal\vendor\czkawka\czkawka_cli.exe
PASS  engine path is inside dist
PASS  bundled rules loaded  count=28
PASS  rules validate bundled file  rc=0
PASS  rules export includes builtin pack  schema=disklens.rulepack/v1 rules=28
PASS  scan complete  snapshot #1 files=7 dirs=5 dur=0.002s
PASS  scan files=7 (junction not followed)  files=7
PASS  logical bytes counts every path  logical=56356
PASS  unique bytes charges hard link once  unique=39972
PASS  top files ordered  top3=media/one.bin, media/two.bin, cache/c.bin
PASS  tree root bytes  root=fx
PASS  dupes: one group, 16 KiB reclaimable  groups=1 reclaimable=16384
PASS  plan: three profiles  conservative, balanced, deep
PASS  plan: balanced feasible  total=16384 target=10000
PASS  apply done  op #1 mode=mixed executed=16384 freed_measured=0
PASS  quarantine removed only the duplicate copy
PASS  quarantine manifest written  <tmp>\data\quarantine\op-1\manifest.json
PASS  restore brings the file back  rc=0 restored=True
PASS  apply again + purge  op #2 purged freed=16384 files=1
PASS  operation ledger kept  operations=2
PASS  diff: added + grew  added=5000 grew=952 delta=5952
PASS  GUI stays alive offscreen  ws=69.5 MB db=True
== built smoke: 23 passed, 0 failed
```

说明：

- 夹具规模：docs/a.txt 960 B、docs/b.txt 2048 B、docs/nested/d.txt 100 B、cache/c.bin 4096 B、media/one.bin 与 media/two.bin 各 16384 B（同内容不同 mtime，后者为被移除副本）、media/one_hard.bin（one.bin 的硬链接）、media/junction_out → docs（junction，不跟随）。根目录本身另计 1 行。逻辑合计 = 960+2048+100+4096+16384×3 = 56,356；唯一占用 = 960+2048+100+4096+16384×2 = 39,972。
- `freed_measured=0` 是正确读数：文件只是从同一卷的 media 目录搬到同一卷数据目录的隔离区，卷空闲空间几乎不变；`purge` 永久删除隔离文件时才真正释放 16,384 字节并记入 quarantine 返回值。
- `GUI stays alive offscreen`：用 `QT_QPA_PLATFORM=offscreen` 启动打包后的 `DiskLens.exe --db <tmp>\gui.db`，8 秒后进程仍存活、数据库已创建、工作集约 69.5 MB；随后由脚本结束进程。没有在真实桌面弹窗。
- 源码方式运行的 CLI 端到端也实测过同一链路（`python -m disklens ...`），并与 `tests/test_cli.py` 相互独立。文本模式下 `apply` 输出「操作 #1 已结束：状态 done · 模式 mixed · 计划 16.0 KB · 已执行 16.0 KB · 实测释放 0 B」等可读摘要。
- 环境备注（与产品逻辑无关）：本次验收中观察到，把可执行副本放在 `E:\alice\_tmp\` 下运行时，本机安全策略会拒绝该副本向 `%TEMP%` 与 `C:\Users\...` 写入（报 PermissionError / `unable to open database file`）；同一份二进制在 `dist\`、项目常规目录或 `E:\alice\_tmp\` 之外运行，以及解压到项目常规目录后的整包冒烟，均 23/23 正常。交付物应解压到常规目录使用，不要放在 `_tmp` 类的临时工作目录里运行。

## 4. 性能基准：整盘 E: 扫描（真实数据）

环境：E: 为 952.9 GB 固定卷，扫描时已用 767.1 GB。被测对象是**打包后的 `disklens-cli.exe`**（与 `DiskLens.exe` 同一份 `_internal` 运行时）。只读扫描，写库位置为 `E:\alice\_tmp\dl_bench*\data`。计时包含进程启动、遍历、SQLite 写入、目录 charge 上卷与快照收尾（`duration_s` 为 scan() 内部计时，`elapsed_s` 为进程墙钟）。

| 指标 | 初版（缓存调优前） | 最终版（页缓存 512 MB + 批 10,000 行） |
|---|---|---|
| 墙钟耗时 `elapsed_s` | **437.84 秒**（7 分 17.8 秒） | **217.04 秒**（3 分 37.0 秒） |
| `scan()` 内部 `duration_s` | 437.08 秒 | 216.14 秒 |
| 扫描进程峰值工作集（0.5 秒采样） | 342.8 MB | **911.8 MB** |
| 平均工作集 | 221.8 MB | 694.8 MB |
| 结束状态 | `complete`，`errors=3`，`note=null` | `complete`，`errors=3`，`note=null` |
| 文件数 `files` | 2,736,700 | 2,736,732 |
| 目录数 `dirs` | 333,684 | 333,693 |
| 逻辑字节 `logical_bytes` | 840,383,576,475（782.7 GiB） | 840,448,284,252（782.7 GiB） |
| 唯一占用 `unique_bytes` | 815,969,710,881（760.0 GiB） | 816,034,418,658（760.0 GiB） |
| 多链接文件条目 `total_links` | 493,073 | 493,073 |
| 跳过的重解析点 `reparse_skipped` | 31,025 | 31,025 |
| 数据库文件 | 1,293,479,936 B（1.293 GB） | 1,294,942,784 B（1.295 GB） |
| 耗时构成（dbstat 表体 / 索引） | entries 647.8 MB；`idx_entries_snap_rel` 424.2 MB；`idx_entries_snap_key` 135.3 MB；`idx_entries_snap_parent` 45.4 MB；`idx_entries_snap_charge` 40.7 MB | entries 647.9 MB；424.5 / 135.4 / 45.4 / 40.7 MB（同上） |

对读数的诚实说明：

- 两次不是同一次快照：E: 是正在使用的活卷，两次运行之间（以及运行中）文件有增删（文件数 +32、目录 +9、逻辑字节 +64,707,777）。两份快照各自自洽：`unique_bytes == 根 charge_bytes`，`logical − unique = 24,413,865,594 B` 是硬链接重复计入被去重的部分（与 493,073 个多链接条目一致量级）。
- `errors=3` 是 3 个无法访问/已消失的条目（权限或瞬时状态），扫描按设计跳过并计数；未逐条打印路径。
- **归因保留**：最终版比初版快 2.02 倍、峰值内存多 569 MB。两次为连续运行，第二次的文件系统元数据缓存更暖——提速同时包含「页缓存调优」与「缓存变暖」两种因素，未做冷热分离的严格对照。可以确定的是：**最终版本机热缓存实测 217 秒，达成 <5 分钟；峰值 911.8 MB，达成 <1.5 GB**。初版 437.8 秒未达 5 分钟目标，这也是做这次调优的原因。
- 调优只改了扫描期间连接级 `PRAGMA cache_size=-524288`（512 MB，结束后恢复原值）与写批大小 2,000 → 10,000 行；记账语义、SQL schema、索引与接口均未变。调优后 247 条测试仍全绿；重建后的成品冒烟 23/23。
- 小样本对照（调优前成品、子树 `E:\alice\deepseek-harness`）：146,247 文件 + 20,657 目录，11.21 秒，峰值 50.2 MB，库 60.5 MB；三次重复扫描同一目录所得口径一致（tests 与冒烟也覆盖小目录）。
- 原始基准摘要存档在 [docs/benchmarks/2026-12-19-e-scan-baseline.json](benchmarks/2026-12-19-e-scan-baseline.json)（初版）与 [docs/benchmarks/2026-12-19-e-scan-tuned.json](benchmarks/2026-12-19-e-scan-tuned.json)（最终版）；后者由 `dl_bench.ps1` 每 0.5 秒采样进程工作集得到。首次基准的 stderr 进度行因过长在存档里替换为占位说明。
- 早先探针（非本产品管道，供量级参照）：纯遍历同盘 273 万条，热缓存下 Rust `os.scandir` 同口径 28.0 秒、Python `os.scandir` 43.5 秒；不跳过重解析点会多算 67% 文件与 495.8 GB——这就是「跳过 junction/符号链接并计数」以及「用 `os.lstat` 而非 `DirEntry.stat`」两条不变量的事实依据。
- 单线程；未使用 USN Journal、未做并行目录遍历。

## 5. 分发物体积

| 项 | 数值 |
|---|---|
| `dist\DiskLens\` 文件夹 | **约 146.8 MB**（240 余个文件；含随包的 README、CHANGELOG、LICENSE、THIRD-PARTY 与 `docs\` 全部文档），其中 `_internal\PySide6\opengl32sw.dll` 19.7 MB 为 Qt 软件 OpenGL 回退，未裁剪 |
| `dist\DiskLens\DiskLens.exe` | 约 1.9 MB（窗口程序；依赖 `_internal`） |
| `dist\DiskLens\disklens-cli.exe` | 约 2.0 MB（控制台程序；共享同一 `_internal`） |
| `dist\DiskLens-v1.0.0-win-x64.zip` | **约 57.4 MB**（约 60.2 MB 十进制）；解压到常规目录后对两个 exe 重跑 `scripts\smoke_built.ps1` → 23/23 PASS（说明压缩包自洽可移植） |
| `dist\DiskLens-v1.0.1-win-x64.zip` | 2026-12-20 由 `scripts\build.ps1` 重建；精确字节数 / SHA-256 见 GitHub Release `v1.0.1` 的资产与发布说明 |
| 与原始指标 | 原方案希望安装包 ≤30 MB —— **正式放弃并记入验收**：Python 3.12 + Qt6 运行时目录式分发最小可行约 147 MB；换取零安装、零联网、完全离线 |

构建产物不进 git（`.gitignore` 已排除 `dist/`、`build/`、`vendor/czkawka/*.exe`）。`scripts/fetch_engines.py` 下载 Czkawka CLI 12.0.2 并校验 sha256 `EB7C2009D2DD49CF5202ACBD65370CAECE0A3F819B9515E727CEDB1EC088ED1A`；`scripts/build.ps1` 缺引擎时会自动调用它。

## 6. 未验证 / 已知限制（不假装做过的事）

| 项 | 现状 | 不验的代价 / 说明 |
|---|---|---|
| USN Journal 增量索引 / 实时监控 | **未实现**。每次扫描全量遍历，变化追踪靠两次快照 diff | 大盘每次重扫约 3.6 分钟（E: 实测）；不是实时防护 |
| 自动/定时清理 | **未实现**。全部规则 `auto_clean=false`，v1.0.0 无后台删除 | 用户手动选候选并确认 |
| 分配大小 `allocated_bytes` | Windows 上恒为 NULL（无 `st_blocks`） | 无法显示簇对齐后物理占用；以逻辑/计入/卷实测差替代 |
| Everything 集成 | 未集成（非开源、需常驻服务）；Czkawka 为唯一外接引擎 | 文件按名秒搜没有；有快照内 `search` |
| 原生命令真实清理 | `pip/uv/npm/pnpm` 适配器只做了命令解析、干跑阀（`DISKLENS_NATIVE_DRYRUN`）、单元测试与失败回退验证；**没有在真实缓存上执行过一次真实清理** | 四个工具的真实行为/版本差异未端到端验证；失败会回退隔离并记录 |
| 回收站模式 | 真实 `SHFileOperationW` 对临时探针文件成功进回收站（一条测试）；成品冒烟走的是隔离区路径 | 260 字符以上路径返回失败；未对目录树、只读文件、跨卷做真实验收 |
| 直接删除 `delete` 模式 | 代码路径存在（仅显式强制时），测试中用临时目录验证 | 不可恢复；UI/CLI 默认不走它 |
| GUI 真机人工目视 | **没有在真实桌面上弹窗人工目视**；全部离屏（offscreen）渲染截图核对布局/配色/字体，加 offscreen 启动成品 8 秒存活与建库 | 真实 DPI 缩放、多显示器、输入法、屏读软件下的表现未人工确认；Windows 平台插件 `qwindows.dll` 已打包但未在真桌面渲染 |
| 界面小粗糙 | 软件资源页规则匹配在主线程同步；恢复/清除不可取消；方案 notes 里字节数为原始数字 | 超大快照（百万级）点「分析」可能停顿数秒 |
| 单文件自解压 / 安装器 / 签名 / 自动更新 | 均未做。分发形态为目录式 onedir + zip | SmartScreen 未知发布者提示；无更新通道 |
| 冷缓存性能 | 未做冷热受控对照；v1.0.0 基准 217 秒是热缓存读数。**2026-12-20 真机首次扫描实测 515.4 秒**（2,738,378 文件；调优后的成品、默认库落在 C: 而非 E:），已超过 5 分钟目标 | 5 分钟目标只在热缓存 + 库与扫描卷同盘的条件下成立；冷盘/跨盘首次扫描会明显更慢。见 §8 |
| 其他盘符（C:/D:）全盘扫描 | 仅 E: 跑了完整基准；C:/D: 未全盘扫描（避免占用用户工作盘与可能的权限噪声） | 权限错误路径由单元测试覆盖；C: 上规则命中由 kb 真实小样验证 |
| 非 ASCII 大小写折叠 | SQLite LIKE 仅 ASCII 折叠；`search` 对西里尔/带音符号不折叠大小写 | 中文无大小写问题；欧洲语言可能漏匹配 |
| 硬链接顺序效应 | 同一物理文件计入字节归扫描中先遇到的路径；两次扫描顺序变化可能让 diff 按路径看此消彼长 | 总量正确；单路径归属可能迁移 |
| 规则时效 | 15 条 medium 依据社区/排障资料；软件更新可能改路径 | 用规则包导入/覆盖更新，无需改代码 |

## 7. 结论

v1.0.0 的规划功能（盘清 → 查重 → 知识库 → 变化追踪 → 软件聚合 → 目标优化 → 安全执行/恢复 → 规则扩展）均已落地并有可复现的测试与成品黑盒读数；性能目标在最终版本机热缓存下达标；所有未做或只做了部分验证的项已在上表逐条列出。**验收：通过（带上述边界）。**

---

## 8. 真机清理试验：E: 盘（2026-12-20，v1.0.1）

目的：用 **v1.0.0 成品 exe** 在真实卷 E: 上走一遍「扫描 → 规则匹配/方案 → 隔离 → 恢复演练 → 永久清除」。数据目录用产品默认 `%LOCALAPPDATA%\DiskLens`（库与隔离区在 C:），**不是临时夹具**。所有被测路径先逐项核对（归属、大小、最后修改、进程引用），只动旧的诊断转储与明确临时残留。

### 8.1 测试前状态与扫描

- E: 总容量 1,023,158,513,664 B；试验前空闲 **199,249,293,312 B（≈199.25 GB）**。
- `disklens-cli.exe scan E:\ --json`（v1.0.0 成品）→ 快照 **#1**：`files=2,738,378`、`dirs=334,039`、`logical_bytes=840,523,396,376`、`unique_bytes=816,109,547,166`、`errors=3`、`duration_s=515.39`（墙钟 516.8 秒）。写库在 C:，非上一节 E: 同盘热缓存条件。
- 内置 28 条规则展开后全部落在本机用户目录（C:），在 E: 快照内一条也不命中：`software 1` → 未匹配到任何软件资源，`plan 1 --target-gb 10` → 0 候选。这是内置规则的默认路径边界，不是 matcher 失败。

### 8.2 用户规则包（真实数据目录）

通过 `rules validate` → `rules import` 导入 `%LOCALAPPDATA%\DiskLens\logs\disklens-e-trial-rules.json`（4 条，备份版本 `20261220-120148-001`）。规则留在 `kb/user-rules/`，不在仓库里。

| 规则 id | 目标路径（相对 E:） | 风险/方式 | 计入字节 | 文件数 | 最后修改 |
|---|---|---|---:|---:|---|
| `disklens-e.tmp-flutter-build` | `alice/.tmp/passbook-build` | R1 / quarantine | 3,564,661,259 | 13,251 | 2026-11-26 |
| `disklens-e.tmp-voice` | `alice/.tmp/voice` | R3 / quarantine | 21,019,872,534 | 49,071 | 2026-11-27 |
| `disklens-e.tmp-android-avd` | `alice/.tmp/android-home` | R3 / quarantine | 4,153,249,294 | 29 | 2026-11-26 |
| `disklens-e.dsh-heap` | `alice/.dsh/heap/Heap.*.heapsnapshot`（4 个文件） | R3 / quarantine | 16,820,437,151 | 4 | 2026-11-17～11-29 |
| **合计** | 7 个路径条目 | | **45,558,220,238** | **62,355** | |

逐项核对要点：4 个 `*.heapsnapshot` 是 V8 堆诊断转储（2026-11-24～11-29），进程仅把 `.dsh\heap` 当诊断输出目录，无进程打开旧文件；规则只匹配 4 个文件，保留 `heap` 目录本身。`.tmp/voice` 是 2026-11-27 的 GPT-SoVITS 便携包解包与 7z 分卷残留（`tools/neiroha-gpt-sovits` 下的工具副本未动）。`.tmp/android-home` 是 2026-11-26 的临时模拟器 HOME（29 个文件）；正式模拟器目录 `_tools/android-emulator-home` 未动。`.tmp/passbook-build` 是 2026-11-26 的 Flutter 构建中间产物；源码 `projects/passbook` 未动。检查进程命令行与文档引用，无活动引用。`.tmp` 与 `.dsh/heap` 目录保留；`.tmp` 其余旧脚本/截图不动。

方案读数：`plan 1 --target-gb 3` → balanced 与 deep 均可行（选 `tmp-flutter-build`，3.56 GB），conservative 不可行；`plan 1 --target-gb 45` → deep 可行，**7 项全选**，合计 45,558,220,238 B，conservative / balanced 不可达成（R0 为 0、R1 只有 3.56 GB）。

### 8.3 执行 1：隔离 → 恢复演练（真实目录）

- `apply 1 --candidate rule:disklens-e.tmp-flutter-build:alice/.tmp/passbook-build --yes --json` → 操作 **#1**，状态 `done`：planned = executed = 3,564,661,259 B，`freed_measured=3,587,362,816 B`，用时 49.1 秒；`.tmp/passbook-build` 消失，隔离区副本文件字节和 3,564,661,259 B、13,251 个文件，manifest 标 `is_dir=true`。
- `ops restore 1 --json` → `restored=1, failed=0, error=null`，用时 27.9 秒；原路径重新出现且文件数 **13,251**（与扫描一致），隔离副本移走；操作 #1 明细转 `restored`、summary 记 `restores`。恢复功能在真实目录树上验证通过（不是只靠单测）。

### 8.4 执行 2：隔离 7 项 → 永久清除

- 恢复后把 7 个候选放进同一操作再次 `apply --yes` → 操作 **#2**，12:12:11 开始、12:15:26 结束，墙钟 195.5 秒，状态 **done**，7/7 明细 `done`、0 failed / 0 skipped：
  - `planned_bytes=45,558,220,238`；
  - `freed_measured=45,607,387,136 B`（**卷级 E: 实测空闲差**；跨卷隔离到 C: 所以真实生效）；
  - `quarantine/op-2/manifest.json` 7 条 `done`，隔离目录 62,355 个文件、逻辑字节 48,699,869,419 B；7 个源路径逐一 `Test-Path=False`，`.dsh/heap` 与 `.tmp` 目录仍在；
  - 本行读数 `executed_bytes=48,699,869,419` 是修复前的旧口径（按逻辑大小重复计目录内硬链接：`.tmp/voice` 计入 21.02 GB、实际逻辑 24.16 GB，差 3.14 GB）。**该不一致即 §8.6 修复项 2；旧台账保留原值不改写。**
- `ops purge 2 --json` → `{"freed_bytes": 48699869419, "files": 62355, "error": null}`，用时 29.8 秒；隔离 `files/` 目录被删、manifest 保留作审计，summary 追加 `purges`/`purged`。C: 空闲由 29.22 GB 回到 **78.08 GB**（清理前 79.42 GB；差额约 1.34 GB 是本次扫描库 1.29 GB 与日志）。E: 空闲最终 **244,842,377,216 B（≈244.84 GB）**，较试验前 +45.59 GB。
- 清理后 `software 1` 返回「未匹配到任何软件资源」（7 个路径已不在）；`ops list` 保留 2 条操作记录：**#1** 状态 done（其唯一明细已被恢复，summary 记了 `restores`）；**#2** 状态 done（summary 记了 `purges`/`purged`）。**未做清理后的第二次整盘扫描**（8 分钟级），所以没有「清理后快照」diff 读数。

### 8.5 明确没有做的事

- 没有越过产品保护线：`$RECYCLE.BIN`（扫描约 3.4 GB）在 guards 保护名单，未动；`Program Files` 下某应用 3.1 GB 崩溃转储（2026-12-02）在保护路径，未动；`wsl/Ubuntu/ext4.vhdx` 27.2 GB 是虚拟磁盘，不属于缓存；`BaiduNetdiskDownload` 189.9 GB、`alice/workflows` 的模型、`alice/video` 产出等均未动。
- 没有清理活跃的 `E:\.pnpm-store`（v11 当前 store 7.3 GB，另有旧 v3/v10 约 0.86 GB 未处理）——`pnpm store prune` 原生命令路径**仍未在真实缓存上执行**；`pip/uv/npm` 同理。
- 没有动 `.tmp` 其余小文件、`_archive/tmp-junk`（13.9 GB，已是归档）、`.dsh/sessions*` 备份与当前会话数据、`_tmp_review`（仍在更新）。
- 没有在真实桌面打开 GUI；本次全部走 CLI。没有在 C:/D: 做全盘清理。

### 8.6 试验暴露并修复的产品问题（v1.0.1）

1. **规则子树统计慢到不可用**：v1.0.0 的 `_subtree_stats` 对每条 claim 执行 `substr(rel_path,1,n)=prefix`；在 307 万行真实快照上每条约 25 秒，`software 1` 超过 120 秒未返回；改写成单条 `OR` 后 SQLite 3.50.4 仍走 `idx_entries_snap_charge(snapshot_id)` 全扫（同样 25 秒/条）。改为「精确路径行 + 前缀范围」两条查询（`idx_entries_snap_rel`）后，真实快照 `software 1` **0.79 秒**、`plan`/`apply` 不再卡。回归测试 `test_subtree_stats_index_range_boundaries`。
2. **目录候选的执行字节重复计硬链接**：`path_bytes` 原把目录树内每个文件都加一遍，`.tmp/voice` 执行字节 24.16 GB 而计划 21.02 GB。v1.0.1 在目录遍历内用 `(st_dev, st_ino)` 去重（`st_nlink>1` 时），新增 `test_path_bytes_counts_hardlinked_content_once_in_dir`。单目录候选与规划口径一致；跨候选的同一物理文件仍各自计数（未改契约，架构 §6.6 已注明）。
3. **未修**：在 307 万行快照上 `tree 1 --rel alice/.dsh --depth 2` 超过 120 秒未返回（两次被中止；根级 `tree --depth 1` 正常）。已列入 README 已知边界，未在本版修复或定位。

### 8.7 验收（v1.0.1）

- 全量测试 **249 passed**（25.45 秒）；`scripts\build.ps1` 重新构建 v1.0.1；`scripts\smoke_built.ps1` 对重建成品 **23/23**（version 行 `disklens 1.0.1`）。
- 真机清理结论：**E: 清出 45.56 GB 计入字节，卷级实测释放 45.607 GB；7 条路径全部永久清除；恢复演练在真实目录树成功一次；其余数据保持不动。** 未验边界仍见 §6 与 §8.5。
