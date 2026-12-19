# DiskLens 软件资源知识库

> 知识库回答：「这个目录是哪款软件的什么资源？它有什么用？删掉会怎样？能恢复吗？」
> 正本在 `src/disklens/kb/rules/*.json`（内置 28 条），本文件是给人读的说明与清单；两者不一致时以规则文件为准。

## 1. 一条规则长什么样

`schema: disklens.rule/v1`，一份 JSON 文件一条规则，文件名 = `<id>.json`。

| 字段 | 必填 | 说明 |
|---|---|---|
| `schema` | ✅ | 固定 `disklens.rule/v1` |
| `id` | ✅ | 小写点分段稳定标识（如 `pip.cache`）；与文件名一致；全库唯一 |
| `software_id` | ✅ | 软件稳定标识（如 `python-pip`）；用于按软件汇总 |
| `software_name` | ✅ | 软件显示名（如 `Python / pip`） |
| `title` | ✅ | 资源显示名（如「pip 下载缓存」） |
| `resource_type` | ✅ | 资源类别（「软件包下载缓存」等） |
| `purpose` | ✅ | 这份资源是做什么用的 |
| `regenerability` | ✅ | 清理后能否再生 / 如何再生 |
| `cleanup_impact` | ✅ | 清理后会发生什么（要不要重新下载、是否影响已安装软件） |
| `recommended_action` | ✅ | 推荐做法（如 `python -m pip cache purge`） |
| `risk` | ✅ | `R0`–`R5`，见下表 |
| `patterns` | ✅ | 非空绝对路径模板数组；支持 `%VAR%` 环境变量与 `*` glob 通配；指向「资源根」目录或文件 |
| `cleanup_method` | ✅ | `quarantine` / `trash` / `delete` / `native_cli` / `informational` |
| `confidence` | ✅ | `high` / `medium` / `low` |
| `auto_clean` | 推荐 | 是否允许配置自动清理；**内置 28 条全部 `false`**，v1.0 不做自动清理 |
| `native_command` | 可选 | 仅 `cleanup_method=native_cli` 时给出建议命令**展示用**；执行器按规则 id 走白名单适配器，不按此字段任意执行 |
| `verify` | 推荐 | 清理后如何确认已再生 / 无副作用 |
| `references` | 推荐 | 官方文档优先；社区/Q&A 来源时 `confidence` 应为 `medium` 并在 `notes` 说明 |
| `notes` | 可选 | 不确定性说明、路径差异、边界 |

### 风险等级

| 等级 | 含义 | 允许清理 |
|---|---|---|
| R0 | 明确可再生的临时资源 | ✅（保守档） |
| R1 | 可重新下载或重建的缓存 | ✅（均衡档起） |
| R2 | 重复副本（由查重产生，非规则） | ✅（均衡档起） |
| R3 | 需逐项审核（超大文件、崩溃转储等） | ⚠ 仅深度档且必须逐项审核 |
| R4 | 信息类：个人数据或官方不建议手删 | ❌ 仅 `informational` 展示 |
| R5 | 不建议触碰 | ❌ |

### 校验（`kb/schema.py: validate_rule`）

- 必填字段齐全且非空、类型正确；`risk` / `cleanup_method` / `confidence` 枚举合法；`patterns` 非空。
- `cleanup_method=informational` 时 `risk` 必须是 R4/R5；反过来 R4/R5 只允许 `informational`（不会被任何方案选中）。
- `native_cli` 目前仅白名单规则有意义（执行层按 id 分发）。
- **安全**：禁止把 `%WINDIR%`（含 `%SystemRoot%`）、Program Files / Program Files (x86)、盘符根、UNC 根、设备命名空间、`%ProgramData%` 根、`%USERPROFILE%` 根或用户 Shell 目录根（Documents / Desktop / Pictures / Videos / Music / Downloads 及其 OneDrive 对应目录）、`C:\Users` 这类上级目录写成 pattern；pattern 展开后必须是绝对路径、且不能以 `..` 逃出。
- `disklens rules validate <文件>` 对单条规则或规则包（`{"schema":"disklens.rulepack/v1","rules":[...]}`）做同样校验，并检查包内重复 id。

## 2. 内置规则清单（28 条）

置信度合计：high 13 · medium 15 · low 0。风险：R0 11 · R1 13 · R3 2 · R4 2。清理方式：quarantine 22 · native_cli 4 · informational 2。

| 规则 id | 风险 | 置信度 | 方式 | 匹配路径（`%VAR%` 按本机环境展开） | 标题 |
|---|---|---|---|---|---|
| `windows.temp` | R0 | high | quarantine | `%LOCALAPPDATA%\Temp` | 用户临时文件（Temp） |
| `windows.thumbnails` | R0 | medium | quarantine | `%LOCALAPPDATA%\Microsoft\Windows\Explorer\thumbcache_*.db` | 缩略图缓存 |
| `windows.inetcache` | R0 | medium | quarantine | `%LOCALAPPDATA%\Microsoft\Windows\INetCache` | WinINet 互联网缓存 |
| `windows.crashdumps` | R3 | high | quarantine | `%LOCALAPPDATA%\CrashDumps` | 用户态崩溃转储 |
| `windows.wer` | R3 | medium | quarantine | `%LOCALAPPDATA%\Microsoft\Windows\WER\ReportArchive`、`…\WER\ReportQueue` | Windows 错误报告 |
| `browser.chrome.cache` | R0 | medium | quarantine | `%LOCALAPPDATA%\Google\Chrome\User Data\*\Cache` | Chrome 浏览器缓存 |
| `browser.edge.cache` | R0 | medium | quarantine | `%LOCALAPPDATA%\Microsoft\Edge\User Data\*\Cache` | Edge 浏览器缓存 |
| `browser.firefox.cache` | R0 | medium | quarantine | `%LOCALAPPDATA%\Mozilla\Firefox\Profiles\*\cache2` | Firefox 网络缓存 |
| `pip.cache` | R1 | high | **native_cli** | `%LOCALAPPDATA%\pip\cache` | pip 下载缓存（`pip cache purge`） |
| `uv.cache` | R1 | high | **native_cli** | `%LOCALAPPDATA%\uv\cache` | uv 依赖缓存（`uv cache clean`） |
| `npm.cache` | R1 | high | **native_cli** | `%LOCALAPPDATA%\npm-cache` | npm 包缓存（`npm cache clean --force`） |
| `pnpm.store` | R1 | high | **native_cli** | `%LOCALAPPDATA%\pnpm\store` | pnpm 内容寻址存储（`pnpm store prune`） |
| `cargo.registry-cache` | R1 | high | quarantine | `%USERPROFILE%\.cargo\registry\cache` | Cargo 注册表下载缓存 |
| `gradle.caches` | R1 | high | quarantine | `%USERPROFILE%\.gradle\caches` | Gradle 依赖与构建缓存 |
| `yarn.cache` | R1 | medium | quarantine | `%LOCALAPPDATA%\Yarn\Cache` | Yarn 全局包缓存 |
| `conda.pkgs` | R1 | medium | quarantine | `%USERPROFILE%\.conda\pkgs` | Conda 包缓存 |
| `huggingface.hub` | R1 | high | quarantine | `%USERPROFILE%\.cache\huggingface\hub` | Hugging Face 模型与数据集缓存 |
| `ollama.models` | R1 | high | quarantine | `%USERPROFILE%\.ollama\models` | Ollama 本地模型库 |
| `lmstudio.models` | R1 | high | quarantine | `%USERPROFILE%\.lmstudio\models` | LM Studio 模型目录 |
| `lmstudio.legacy-models` | R1 | medium | quarantine | `%USERPROFILE%\.cache\lm-studio\models` | LM Studio 旧版模型目录 |
| `torch.hub` | R1 | high | quarantine | `%USERPROFILE%\.cache\torch\hub` | PyTorch Hub 模型缓存 |
| `discord.cache` | R0 | medium | quarantine | `%APPDATA%\discord\Cache` | Discord 桌面客户端缓存 |
| `wechat.files` | R4 | medium | **informational** | `%USERPROFILE%\Documents\WeChat Files`、`…\Documents\xwechat_files` | 微信本地文件与聊天记录目录（**不建议删除**，仅展示占用） |
| `steam.htmlcache` | R0 | medium | quarantine | `%LOCALAPPDATA%\Steam\htmlcache` | Steam 内置浏览器缓存 |
| `adobe.media-cache` | R0 | medium | quarantine | `%APPDATA%\Adobe\Common\Media Cache Files` | Adobe 媒体缓存文件 |
| `nvidia.shader-cache` | R0 | medium | quarantine | `%LOCALAPPDATA%\NVIDIA\DXCache`、`%LOCALAPPDATA%\NVIDIA\GLCache` | NVIDIA 着色器缓存 |
| `amd.dxcache` | R0 | medium | quarantine | `%LOCALAPPDATA%\AMD\DxCache` | AMD DirectX 着色器缓存 |
| `office.filecache` | R4 | high | **informational** | `%LOCALAPPDATA%\Microsoft\Office\16.0\OfficeFileCache` | Office 文档缓存（**微软支持文档警告手删可能导致客户端崩溃或数据不可恢复**，仅展示） |

每条规则的完整 `purpose` / `regenerability` / `cleanup_impact` / `recommended_action` / `verify` / `references` / `notes` 见对应 JSON 文件（`src/disklens/kb/rules/`）。

### 置信度怎么定的

- **high（13）**：路径与语义有官方文档逐字依据（Microsoft Learn、pip、uv、npm、pnpm、Cargo Book、Gradle、Hugging Face、Ollama、LM Studio、PyTorch、Office 支持文档）。
- **medium（15）**：路径或语义来自社区、Microsoft Q&A、厂商排障资料或可靠的间接推断，官方没有逐字文档；每条都在 `notes` 里写明原因并附 `references`。
- **low（0）**：没有收录依据不足的规则。

### 两条值得单独说明的取舍

- **OfficeFileCache 是 R4 informational**：微软支持文档明确警告手动删除 Office 文件缓存可能导致 Office 客户端崩溃或不可恢复的数据丢失——知识库只告诉你它占了多少，不提供清理。
- **Windows Update 下载缓存未收录**：它位于 `%WINDIR%\SoftwareDistribution\Download`，与「任何清理目标都不得位于 `%WINDIR%` 之下」的安全约束冲突。Windows 类别改由 Temp、缩略图、CrashDumps、WER、INetCache 五条覆盖。
- **pip/uv/npm/pnpm 是 `native_cli` 而不是 `quarantine`**：这四类缓存有各自工具的官方清理命令，走白名单适配器；适配器不可用或命令失败时执行器自动回退到隔离区并记录原因。其余可直接搬走的缓存全部默认 `quarantine`（可恢复）。

## 3. 规则怎么匹配到空间

`kb/matcher.py: match_rules(store, snapshot_id, rules) -> list[Claim]`：

1. 对每条规则的每个 `pattern`：`os.path.expandvars` 展开 `%VAR%` → `glob.glob` 展开通配 → 对每个存在的绝对路径，转成相对快照根目录的 `rel_path`（不区分大小写；不在该快照根内则跳过——所以扫描 `C:\` 能匹配用户目录规则，扫描 `E:\` 不会误匹配 C 盘缓存）。
2. 用 SQL 统计该 `rel_path` 子树：`bytes = SUM(CASE WHEN is_dir=0 THEN charge_bytes ELSE 0 END)`，`file_count = SUM(CASE WHEN is_dir=0 THEN 1 ELSE 0 END)`。**只累加文件行**：目录行的 `charge_bytes` 已经是子树和，再加会重复计；硬链接副本行 `charge_bytes=0`，对字节无贡献（仍计入 `file_count`）。
3. `bytes=0` 的命中跳过。
4. **嵌套去重**：若命中 A 的子树包含命中 B（A 是 B 的严格路径前缀），从 A 的 `bytes` / `file_count` 里扣除 B 的部分（父项是容器，子项是更具体的资源）；同路径只保留先出现的一条。
5. 结果写回 `claims` 表（`replace_claims`：先删该快照旧命中再插）。

`software_summary(claims, rules_by_id)` 按 `software_id` 汇总，输出每款软件的 `total_bytes` 与资源条目列表，按占用降序。`disklens software <snapshot_id>` 在命令行打印；界面「软件资源」页展示同一份数据。未命中任何规则的目录不会消失——它们仍出现在空间分析的树图与 Top 文件里，只是没有软件归属。

## 4. 用户规则包

- 导出：`disklens rules export --out pack.json`（含全部生效规则：内置 + 用户覆盖）或界面「导出」。
- 导入：`disklens rules import pack.json` 或界面「导入规则包」。接受单条规则 JSON 或 `{"schema":"disklens.rulepack/v1","rules":[...]}`。
- **全量校验**：任一规则非法或包内重复 id → 整包拒绝（`RulePackError`，`.errors` 列出全部问题），磁盘不变。
- **导入前自动备份**当前用户规则（即使为空也写一份空基线，保证可回滚）。备份存于 `<数据目录>\kb\backups\<版本号>.json`，版本号形如 `YYYYMMDD-HHMMSS-NNN`。
- 同 id 的用户规则覆盖内置规则；其余用户规则追加。
- 版本：`disklens rules versions` 列出备份（新→旧）；`disklens rules rollback <版本号>` 先校验备份再整体替换用户规则目录，不新增备份。`<数据目录>\kb\history.jsonl` 逐行记录每次导入/回滚（time、action、rules、version_id、detail）。
- 库损坏或备份损坏会响亮报错，不静默跳过。

想支持一款新软件：复制一条相近规则 → 改 `id` / `software_id` / `patterns` / 各说明字段 → 查证来源填 `references` 与 `confidence` → `disklens rules validate myrule.json` → 放进规则包导入。请保持「不确定就不要写 high」与「危险目录只做 informational」两条纪律。
