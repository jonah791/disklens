# DiskLens 架构契约（v1.0）

> 本文件是各模块之间的**契约正本**。子智能体按本文件实现；接口名、字段名、枚举值不得擅自改名。
> 语言：Python 3.12（首版）。桌面界面：PySide6（Essentials，只用 QtWidgets/QtGui/QtCore；不引入 WebEngine）。
> 数据库：SQLite（标准库 sqlite3）。测试：pytest。

## 1. 目录结构

```
projects/disklens/
  PURPOSE.md  README.md  AGENTS.md  LICENSE  pyproject.toml
  docs/architecture.md  docs/acceptance.md  docs/knowledge-base.md
  src/disklens/
    __init__.py  __main__.py  cli.py  paths.py
    core/    models.py  db.py  scan.py  aggregate.py  diff.py
    engines/ base.py  czkawka.py
    kb/      schema.py  loader.py  matcher.py  store.py  rules/*.json
    decide/  risk.py  candidates.py  planner.py
    execute/ guards.py  trash.py  quarantine.py  native.py  executor.py  ops.py
    ui/      app.py  theme.py  widgets.py  pages.py  workers.py
  tests/
  scripts/   build.ps1  fetch_engines.py
  vendor/czkawka/czkawka_cli.exe   (不入 git；由 scripts/fetch_engines.py 下载，sha256 记在脚本里)
```

## 2. 核心数据语义（所有模块共用的不变量）

1. **身份 = 物理身份**：文件键 `file_key = f"{st_dev:x}:{st_ino}"`（Windows 上 `st_dev` 是卷序列号哈希、`st_ino` 是文件索引）。同一物理文件的多个硬链接 → 同一个 `file_key`。
2. **重解析点一律不跟**：扫描遇到 symlink / junction（`entry.is_symlink()` 或 `os.path.isjunction(path)`，或属性含 `FILE_ATTRIBUTE_REPARSE_POINT=0x400`）→ 跳过并计入 `reparse_skipped`。绝不重复计数、绝不成环。
3. **三个数不能混**：
   - `logical_bytes`：文件自身内容长度（每条路径各记一次）。
   - `charge_bytes`（计入量）：同一 `file_key` **第一次出现**的文件记 `logical_bytes`，其余硬链接记 `0`；目录记「子树内全部 charge 之和」。**全局唯一占用 = 根目录的 charge_bytes**。
   - `reclaimable_bytes`（可释放）：只有删除后确实能被操作系统回收的字节才计入（硬链接为 0；重复组留一份）。规划与执行只用它。
   - 分配大小（allocated）v1 不强求；扫描表里 `allocated_bytes` 可为 NULL。执行后的 `freed_measured` 用卷空闲空间差实测。
4. **快照不可变**：一次扫描完成即固定；所有分析都是对快照的只读查询。
5. **相对路径 `rel_path`**：统一用 `/` 分隔、无前导/尾随斜杠；快照根为 `""`；绝对路径 = `os.path.join(snapshot.root_path, rel_path.replace("/", os.sep))`。
6. **所有写操作都带时间戳**：ISO8601 本地时间（带时区 `datetime.now().astimezone().isoformat(timespec="seconds")`）。

## 3. SQLite 表（`core/db.py` 创建；`PRAGMA user_version=1`）

```sql
snapshots(id INTEGER PK AUTOINCREMENT, volume_key TEXT, root_path TEXT, started_at TEXT,
          finished_at TEXT, status TEXT /*running|complete|cancelled|failed*/,
          engine TEXT DEFAULT 'native', total_files INT DEFAULT 0, total_dirs INT DEFAULT 0,
          total_links INT DEFAULT 0, logical_bytes INT DEFAULT 0, unique_bytes INT DEFAULT 0,
          allocated_bytes INT, error_count INT DEFAULT 0, reparse_skipped INT DEFAULT 0, note TEXT)

entries(id INTEGER PK AUTOINCREMENT, snapshot_id INT NOT NULL, parent_id INT,
        rel_path TEXT NOT NULL, name TEXT NOT NULL, is_dir INT NOT NULL,
        logical_bytes INT NOT NULL DEFAULT 0,   -- 文件自身大小；目录为 0
        charge_bytes INT NOT NULL DEFAULT 0,     -- 文件：首链接=logical 否则 0；目录：子树和
        mtime_ns INT, file_key TEXT, nlink INT DEFAULT 1, allocated_bytes INT)
-- 索引：(snapshot_id, parent_id) / (snapshot_id, rel_path) / (snapshot_id, file_key) / (snapshot_id, charge_bytes)

claims(id INTEGER PK AUTOINCREMENT, snapshot_id INT, rule_id TEXT, title TEXT, software_id TEXT,
       software_name TEXT, resource_type TEXT, root_rel_path TEXT, bytes INT, file_count INT,
       risk TEXT, confidence TEXT)

duplicate_groups(id INTEGER PK AUTOINCREMENT, run_id TEXT, digest TEXT, size_bytes INT,
                 files_json TEXT /*abs paths 数组*/, reclaimable_bytes INT, created_at TEXT, scope TEXT)

operations(id INTEGER PK AUTOINCREMENT, kind TEXT DEFAULT 'cleanup', mode TEXT /*quarantine|trash|delete|native_cli*/,
           status TEXT /*running|done|partial|failed|cancelled*/, started_at TEXT, finished_at TEXT,
           volume_key TEXT, free_before INT, free_after INT, planned_bytes INT, executed_bytes INT,
           freed_measured INT, manifest_path TEXT, summary TEXT /*JSON*/)

operation_items(id INTEGER PK AUTOINCREMENT, op_id INT, path TEXT, orig_path TEXT, bytes INT,
                status TEXT /*done|skipped|failed*/, error TEXT, rule_id TEXT, risk TEXT, verify_ok INT DEFAULT 0)
```

`core/db.py` 的 `Store` 接口（不得改名）：

```python
class Store:
    def __init__(self, db_path: str | Path): ...        # 建表、migrate；PRAGMA journal_mode=WAL, foreign_keys=ON
    def close(self) -> None
    # snapshots
    def create_snapshot(self, volume_key: str, root_path: str, engine: str = "native") -> int
    def finalize_snapshot(self, snapshot_id: int, **stats) -> None   # 写入 status/finished_at 等列（白名单列）
    def get_snapshot(self, snapshot_id: int) -> dict | None
    def list_snapshots(self, volume_key: str | None = None) -> list[dict]    # 新→旧
    # entries
    def insert_entries(self, rows: list[tuple]) -> None    # tuple: (snapshot_id,parent_id,rel_path,name,is_dir,logical_bytes,charge_bytes,mtime_ns,file_key,nlink,allocated_bytes)
    def update_charge(self, updates: list[tuple[int, int]]) -> None   # (charge_bytes, entry_id)
    def iter_entries(self, snapshot_id: int): ...          # iterate sqlite3.Row
    # claims
    def replace_claims(self, snapshot_id: int, claims: list) -> None  # list[Claim]，先删后插
    def list_claims(self, snapshot_id: int) -> list[dict]
    # duplicates
    def save_duplicate_groups(self, run: "DupRun") -> None
    def list_duplicate_runs(self) -> list[dict]            # [{run_id,created_at,scope,groups,total_reclaimable}]
    def list_duplicate_groups(self, run_id: str) -> list["DuplicateGroup"]
    # operations
    def create_operation(self, mode: str, planned_bytes: int = 0, volume_key: str = "") -> int
    def add_operation_item(self, op_id: int, **kw) -> None
    def update_operation(self, op_id: int, **cols) -> None
    def get_operation(self, op_id: int) -> dict | None
    def list_operations(self) -> list[dict]                # 新→旧
    def list_operation_items(self, op_id: int) -> list[dict]
    # misc
    def delete_snapshot(self, snapshot_id: int) -> None
    def setting_get(self, key: str, default: str | None = None) -> str | None
    def setting_set(self, key: str, value: str) -> None
```

## 4. 模块接口

### 4.1 `core/models.py`（lead 已写，只读契约）

含 `Snapshot / Claim / DuplicateFile / DuplicateGroup / DupRun / Candidate / CleanupPlan / Operation` 数据类与 `RISK_LABELS`。

### 4.2 `core/scan.py`

```python
@dataclass
class ScanProgress: files:int; dirs:int; bytes:int; current_path:str
@dataclass
class ScanResult: snapshot_id:int; files:int; dirs:int; logical_bytes:int; unique_bytes:int; errors:int; duration_s:float; status:str

def scan(store, root: str, engine: str = "native", progress=None, cancel=None, *, max_entries: int | None = None) -> ScanResult
```
- `root` 传 `C:\` 或任意绝对目录（如 `E:\alice`）。`store.create_snapshot(...)` 后递归 `os.scandir`（不排序，追求速度；名称按扫描序）。`progress(ScanProgress)` 每 2000 文件或 0.2 s 调一次（调用方据此更新界面/Qt 信号，回调不能阻塞）。
- 根目录本身一条 entry：`rel_path=""`, `name=root 名或盘符`, `is_dir=1`, `parent_id=NULL`。子目录 `is_dir=1, logical_bytes=0`；文件 `is_dir=0`。
- 遇到 `cancel`（`threading.Event`）→ 停止，`finalize_snapshot(status="cancelled")`，已写数据保留。
- 统计 `nlink = st_nlink`；`file_key = f"{st.st_dev:x}:{st.st_ino}"`（仅文件）。
- 扫描中按 `file_key` 字典去重：第一次见 → `charge_bytes=logical`；否则 0。字典占内存约 100 B/文件，可接受。
- 结束后回填目录 `charge_bytes`（自底向上），并 `finalize_snapshot`（status、finished_at、计数、logical_bytes、unique_bytes=根 charge、error_count、reparse_skipped、total_links= nlink>1 的文件条数）。
- SQLite 写入用批量 `executemany`，单事务或分批事务；扫描期 `PRAGMA synchronous=OFF` 可选（扫描完恢复）。性能目标：E 盘 270 万文件全程（含写库）< 5 分钟、进程内存 < 1.5 GB（v1 放宽）。
- 必须处理：权限错误、路径过长、文件扫描中被删（跳过并计数）。`max_entries` 作测试用上限。

### 4.3 `core/aggregate.py`

```python
def summary(store, snapshot_id:int) -> dict            # snapshot 行 + 顶层子项数
def children(store, snapshot_id:int, parent_id:int|None) -> list[dict]   # 按 charge_bytes DESC
def get_entry(store, snapshot_id:int, rel_path:str) -> dict | None
def top_files(store, snapshot_id:int, limit:int=100, min_bytes:int=0) -> list[dict]  # is_dir=0, charge_bytes DESC, 再 logical DESC
def treemap(store, snapshot_id:int, rel_path:str="", max_depth:int=3, max_children:int=40) -> dict
   # {"name","rel_path","bytes","is_dir","children":[...]}；只展开目录；超过 max_children 的合并为 {"name":"其他 N 项", "bytes":sum, "aggregated":True}
def search(store, snapshot_id:int, query:str, limit:int=200) -> list[dict]  # rel_path/name 包含，忽略大小写
def largest_dirs(store, snapshot_id:int, limit:int=50, min_bytes:int=0) -> list[dict]  # 全部目录按 charge DESC
```

### 4.4 `core/diff.py`

```python
def diff_snapshots(store, a_id:int, b_id:int, limit:int=50) -> dict
```
返回键：`a`、`b`（snapshot 行）、`delta_bytes`（b.unique − a.unique）、`added_bytes`、`removed_bytes`、`grew_bytes`（共同路径 charge 增量之和）、`shrank_bytes`、
`grew_dirs`: [{rel_path, before, after, delta}]、`grew_files`: 同形（仅文件，按 delta DESC）、`added_files`: [{rel_path, bytes, mtime_ns}]、`removed_files`: [{rel_path, bytes}]、`top_dirs`: [{name, before, after, delta}]（顶层目录增减）。
- 跨卷或不同根 → 抛 `ValueError("snapshots are not comparable")`。
- 用 SQL join 完成，不把全表拉进 Python。`limit` 控制每个列表长度。

### 4.5 `engines/base.py` 与 `engines/czkawka.py`

```python
@dataclass
class EngineStatus: name:str; available:bool; path:str|None; version:str|None; note:str=""

class CzkawkaEngine:
    def __init__(self, exe: str | None = None): ...   # 缺省 paths.find_czkawka()
    def status(self) -> EngineStatus
    def find_duplicates(self, roots: list[str], *, min_size_bytes: int = 8192,
                        excluded_dirs: list[str] | None = None,
                        progress=None, cancel=None) -> DupRun
```
- 调 `czkawka_cli.exe dup -d <roots...> -p <tmp.json> -N -M -W -m <min_bytes> -s HASH -t BLAKE3 -D NONE`（具体参数以实测为准；`-W` 防止"找到重复"退出码非零被误判）。临时文件建在 `tempfile.mkdtemp()` 内，读后删。`cancel` 时 terminate 子进程并抛 `EngineCancelled`（定义在 base.py）。
- 解析 JSON（实测其结构后写死解析；兼容顶层 `{"dup_files":[...]}` 等实测形状），产出 `DupRun(run_id=uuid4().hex, scope=roots, groups=[DuplicateGroup(digest=hash, size_bytes=size, files=[DuplicateFile(path,size,mtime_ns)], reclaimable_bytes=...)], created_at=..., engine="czkawka")`。
- `reclaimable_bytes` 必须自算：对组内每个文件 `os.stat` 得 `(st_dev, st_ino)`（缺失的文件剔除）；按物理身份去重后 `reclaimable = max(0, (distinct_phys - 1) * size_bytes)`。硬链接组 → 0。`size_bytes=0` 的组忽略。
- 不调用 Czkawka 的任何删除参数（永远 `-D NONE`）。子进程用 `subprocess.Popen(..., creationflags=CREATE_NO_WINDOW)`。
- `progress` 可传字符串回调（最好带百分比/行号解析，可选）。

### 4.6 `kb/`（软件资源知识库）

**规则文件 schema `disklens.rule/v1`**（一份 JSON 文件一条规则；`kb/rules/*.json`）：

```json
{
  "schema": "disklens.rule/v1",
  "id": "pip.cache",
  "software_id": "python-pip",
  "software_name": "Python / pip",
  "title": "pip 下载缓存",
  "resource_type": "软件包下载缓存",
  "purpose": "缓存已下载的 wheel/sdist，加速后续依赖安装",
  "regenerability": "可重新下载（受软件源可用性影响）",
  "cleanup_impact": "后续安装可能需要重新下载；不影响已安装的包",
  "recommended_action": "python -m pip cache purge",
  "risk": "R1",
  "auto_clean": false,
  "confidence": "high",
  "patterns": ["%LOCALAPPDATA%\\pip\\cache"],
  "cleanup_method": "quarantine",
  "native_command": ["{python}", "-m", "pip", "cache", "purge"],
  "verify": "再次运行 pip install 时能自动重建缓存",
  "references": ["https://pip.pypa.io/en/stable/topics/caching/"],
  "notes": ""
}
```
- 必填：`schema,id,software_id,software_name,title,resource_type,purpose,regenerability,cleanup_impact,recommended_action,risk,patterns,cleanup_method,confidence`。`risk ∈ R0..R5`；`cleanup_method ∈ quarantine|trash|delete|native_cli|informational`；`confidence ∈ high|medium|low`；`patterns` 非空。
- `patterns`：绝对路径模板（环境变量 `%VAR%` 用 `os.path.expandvars` 展开），可含 `*` 通配（`glob.glob` 支持）；指向「资源根」（目录或文件）。同一规则多个 pattern 各自成为一条 claim。
- `kb/schema.py`：`validate_rule(raw: dict) -> list[str]`（空=合法）；`rule_from_dict(raw) -> Rule`；`rule_to_dict(rule) -> dict`。
- `kb/loader.py`：`builtin_rules_dir() -> Path`；`load_rules_dir(path) -> tuple[list[Rule], list[str]]`（规则, 错误）；`load_active_rules(app_dir: Path | None = None) -> list[Rule]`（内置 + 用户目录 `app_dir/kb/user-rules/*.json`，同 id 用户覆盖内置）；`all_builtin_rules() -> list[Rule]`。
- `kb/matcher.py`：
  ```python
  def match_rules(store, snapshot_id:int, rules:list[Rule]) -> list[Claim]
  def software_summary(claims:list[Claim], rules_by_id:dict[str,Rule]) -> list[dict]
  ```
  匹配：对每条规则每个 pattern 展开环境变量 → glob → 每个存在的绝对路径转为相对快照根的 `rel_path`（不在快照根内则跳过）→ SQL 统计该子树 `bytes=SUM(charge_bytes)`, `file_count=COUNT(is_dir=0)` → Claim（bytes=0 的跳过）。**嵌套去重**：若 A.root_rel_path 是 B.root_rel_path 的严格前缀（含 `""` 根），从 A 的 bytes/file_count 里扣除 B 的；同路径只保留先出现者。`match_rules` 返回去重后的 claims 并 `store.replace_claims(snapshot_id, claims)`。`software_summary` 按 software_id 汇总，返回 `[{software_id, software_name, total_bytes, resources:[{rule_id,title,resource_type,bytes,file_count,risk,root_rel_path,confidence}]}]`（total_bytes 降序）。
- `kb/store.py`：`class RuleStore(app_dir: Path)`：`user_rules_dir`、`import_pack(path: str|Path) -> dict`（支持单条规则或 `{"rules":[...]}` 包；先全量校验，任一非法整包拒绝，错误列表返回；写入前把现状备份到 `app_dir/kb/backups/<ts>.json`）、`list_versions() -> list[dict]`、`rollback(version_id:str) -> dict`（恢复该备份）、`export_pack() -> dict`。每步写 `app_dir/kb/history.jsonl`（time, action, detail）。
- **内置规则要求**：≥20 条，覆盖：Windows（Temp、缩略图缓存、错误报告、Windows Update 下载缓存、INetCache）、浏览器（Edge/Chrome/Firefox 缓存）、开发（pip、uv、npm、pnpm、yarn、conda、cargo、gradle）、AI（Hugging Face、Ollama、LM Studio、torch hub）、即时通信/游戏/创作按可靠常识至少各 1 条。每条要有 `references`（官方文档优先；查不到官方就注明 `community` 并 `confidence: medium`）、`regenerability`、`cleanup_impact`、`verify`。**不确定的不要写成 high**。R4/R5 信息类规则（如微信数据目录）只允许 `cleanup_method: informational`。**禁止**把整盘、用户目录根（Documents/Desktop/Pictures/Downloads 根）、Windows 根写成 pattern。

### 4.7 `decide/`

```python
# decide/risk.py
RISK_INFO: dict[str, dict]   # {"R0":{"label":"明确可再生的临时资源","default":"允许配置自动清理","weight":0}, ... R5}
def is_cleanable(risk: str) -> bool     # R0..R3 True；R4/R5 False

# decide/candidates.py
def candidates_from_claims(store, snapshot_id:int, claims:list[Claim], rules_by_id:dict[str,Rule]) -> list[Candidate]
def candidates_from_dup_run(dup_run: DupRun) -> list[Candidate]
def stat_candidates(store, snapshot_id:int, min_bytes:int=1_000_000_000, limit:int=30) -> list[Candidate]
def build_candidates(store, snapshot_id:int, rules:list[Rule], dup_run: DupRun | None = None) -> list[Candidate]
```
- 规则 candidate：每个 claim 一个；`id = f"rule:{rule_id}:{root_rel_path}"`；`kind="rule"`；`bytes=claim.bytes`；`risk=rule.risk`；`method="quarantine"`（若 rule.cleanup_method=="native_cli" 且 `native.adapter_available(rule)` 则 `"native_cli"`；informational 或 R4/R5 的 claim 不生成 candidate）；`paths=[绝对路径]`；`explanation` 必须含：所属软件、用途、可再生产性、清理影响、恢复方式、该规则的风险等级说明。`auto_cleanable = (risk=="R0" and rule.auto_clean)`。
- 重复 candidate：每个 DuplicateGroup 一个；`id=f"dup:{run_id}:{digest}:{i}"`；`kind="duplicate"`；`risk="R2"`；`bytes=reclaimable_bytes`（>0 才生成）；`paths=` 组内绝对路径；`title=f"重复文件 ×{n}（{size}）"`；explanation 写「内容相同的 N 份独立副本，保留 1 份可释放 …；执行将把选中项移入隔离区/回收站，保留任意一份即可恢复」。`auto_cleanable=False`。
- 重叠：若重复组内全部文件都落在某个已有 rule candidate 的路径子树里 → 丢弃该重复 candidate（避免重复计字节）。部分重叠 → 缩减其 reclaimable（简化：只要有一个文件在规则子树里就以「按规则清理更安全」为由整体丢弃并在 meta 记 `overlaps_rule`）。规则 candidate 之间已由 matcher 去重，不重复扣。
- `stat_candidates`：snapshot 中 charge_bytes ≥ min_bytes 的文件，`kind="stat"`, `risk="R3"`, `auto_cleanable=False`, `title="超大文件（需审核）"`, `method="quarantine"`；`id=f"stat:{rel_path}"`。只在 `build_candidates(include_stat=False)` 明确要求时并入（v1 UI「深度方案」可另调）。**build_candidates 签名加 `include_stat: bool = False`。**
- **v1 允许删除动作的 candidate 只有 kind=rule（R0–R1）与 kind=duplicate（R2）与显式 include_stat 的 R3。**

```python
# decide/planner.py
PROFILES: dict[str, dict]   # conservative/balanced/deep → {"label":"保守方案","allowed":{"R0"},"desc":...}
def make_plans(candidates: list[Candidate], target_bytes: int) -> list[CleanupPlan]
```
- 过滤：只取 `is_cleanable(risk)` 的 candidate。每个 profile 取 `risk in allowed`。按 `(weight, -bytes)` 排序贪心累加到 ≥ target（若该档全选也不够 → `feasible=False`，`total_bytes` 为全选合计）。`CleanupPlan.id=f"{profile}-{target_bytes}"`；`label`；`items`；`total_bytes`；`notes`（说明取舍：例如「R1 需重新下载」「R2 需确认保留位置」「R3 需逐项审核」）。`deep` 里 R3 项 `requires_review=True`（Candidate 带 `must_review: bool = False` 字段？——用 `meta["requires_review"]=True` 表示）。

### 4.8 `execute/`

```python
# guards.py
def is_protected_path(path: str) -> tuple[bool, str]     # (是否受保护, 原因)
def check_allowed(path: str, allowed_roots: list[str] | None = None) -> tuple[bool, str]
```
受保护（fail-closed，一律先 `os.path.abspath` + `os.path.normpath` 后前缀比较、大小写不敏感）：
`%WINDIR%`（但 `%WINDIR%\Temp` 放行）、Program Files / Program Files (x86)、ProgramData\Microsoft\Windows\Start Menu、`$RECYCLE.BIN`、System Volume Information、Windows\WinSxS、Windows\Installer、Windows\System32；
用户重要目录：`%USERPROFILE%\Documents|Desktop|Pictures|Videos|Music` 及其 OneDrive 对应目录（若存在）；
卷根目录本身；重解析点（symlink/junction）本身。`check_allowed` = `not is_protected_path` 且（若给 allowed_roots）path 必须在其中一个根之下。

```python
# quarantine.py
class Quarantine:
    def __init__(self, root_dir: str | Path): ...   # 建目录；默认 paths.quarantine_dir()
    def quarantine_paths(self, op_id: int, paths: list[str]) -> list[dict]
        # 把每个 path 移入 root_dir/op-<op_id>/files/<n>__<basename>；写 manifest.json 追加记录
        # 返回 [{path, stored_rel, size, status:"done"|"failed", error}]
    def restore_operation(self, op_id: int) -> list[dict]   # 依据 manifest 搬回原路径（冲突则失败并报错）
    def purge_operation(self, op_id: int) -> dict           # 永久删除隔离文件（释放空间）；{freed_bytes, files}
    def manifest(self, op_id: int) -> dict | None
    def disk_usage(self, op_id: int) -> int
```
- manifest.json 结构：`{"op_id":N,"created_at":..., "entries":[{"orig_path","stored_rel","size","file_key","mtime_ns","status"}], "purged_at": null}`；每次变更原子写（tmp+replace）。
- 移动用 `os.replace`/`shutil.move`；跨卷时 `os.replace` 会失败 → safe fallback `shutil.move`；失败记录 error 不抛整批。
- 恢复时校验目标不存在；已存在则该项 failed，不覆盖。

```python
# trash.py
def send_to_recycle_bin(paths: list[str]) -> list[dict]   # [{path, status:"done"|"failed", error}]
```
用 ctypes 调 `SHFileOperationW`（FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI | FOF_WANTNUKEWARNING 不要 NOCONFIRMATION？NOCONFIRMATION 必须要有否则弹窗）。double-NUL 结尾。不要用于目录根。若失败返回 error，不抛异常。

```python
# native.py
def adapter_available(rule) -> bool
def run_native(rule, progress=None) -> dict   # {"ok":bool,"exit_code":int,"stdout_tail":str,"stderr_tail":str,"command":[...]}
```
支持的内置适配器（无则 `adapter_available` False）：`pip.cache` → 尝试 `{python}` 解析为 `sys.executable`（源码运行时）或 `shutil.which("python")`（打包后）；命令 `-m pip cache purge`；`uv.cache` → `uv cache clean`（若 uv 在 PATH）；`npm.cache` → `npm cache clean --force`；`pnpm.store` → `pnpm store prune`（若 pnpm 在 PATH）。**白名单只有这些**（`native_command` 不能任意执行：仅当 rule.id 在内置适配器表里才可用）。超时 600 s；`creationflags=CREATE_NO_WINDOW`；fail → 返回 ok False（执行器将其作为失败项记录，不改走其他方式？——执行器见下：对 native_cli 失败的 candidate 允许回退到 quarantine 并记录 fallback）。

```python
# executor.py
def execute(store, candidates: list[Candidate], *, mode: str | None = None, quarantine: Quarantine | None = None,
            progress=None, cancel=None) -> int   # returns op_id
```
- `mode`：None=按各 candidate.method；整批可强制 `"quarantine"`/`"trash"`/`"delete"`。`"delete"` 需调用方显式传入（UI 二次确认），执行器对每个文件 `os.remove` / 目录 `shutil.rmtree`。
- 流程：`create_operation(mode...)`；记 `free_before = sum(shutil.disk_usage(volume).free)`（按涉及卷去重）；逐 candidate → 逐 path：`check_allowed`；`is_protected_path`；若 cancel → 标 cancelled；quarantine 模式调 Quarantine.quarantine_paths(op_id, [path])；trash→send_to_recycle_bin；delete→直接删；native_cli→run_native（失败则回退 quarantine 并记 error/note）。每 path 一行 `operation_items`（含 rule_id/risk/bytes=该 path 计入量）。
- 结束后 `free_after`、`freed_measured = max(0, free_after − free_before)`（同卷测量；跨卷为各卷差之和）；`executed_bytes = sum(done items bytes)`；`planned_bytes = sum(candidate.bytes)`；status：全 done→done；有失败→partial；全失败→failed；cancel→cancelled；`summary` JSON：{by_candidate, notes}。`manifest_path`=quarantine manifest 路径（若用了）。
- **注意**：隔离在 C 盘清 C 盘 → `freed_measured` 应为 ~0，这是正确读数（用户要求不许把隔离区算已释放）。

```python
# ops.py
def list_operations(store) -> list[dict]
def operation_detail(store, op_id:int) -> dict   # {"operation":..., "items":[...]}
def restore_operation(store, op_id:int, quarantine:Quarantine) -> dict   # 逐项搬回；更新 items status→"restored"；返回统计
def purge_quarantine(store, op_id:int, quarantine:Quarantine) -> dict    # 永久清掉隔离文件；记录 freed_bytes
```

### 4.9 `paths.py`

```python
def app_data_dir() -> Path     # env DISKLENS_DATA_DIR 优先；否则 %LOCALAPPDATA%/DiskLens
def default_db_path() -> Path  # app_data_dir()/disklens.db
def quarantine_dir() -> Path   # app_data_dir()/quarantine
def user_rules_dir() -> Path   # app_data_dir()/kb/user-rules
def vendor_dir() -> Path       # env DISKLENS_VENDOR_DIR 或 源码仓库根/vendor （ui/扫描用）
def find_czkawka() -> str | None   # 依次找：env DISKLENS_CZKAWKA、vendor_dir()/czkawka/czkawka_cli.exe、PATH
def app_version() -> str
```

### 4.10 `cli.py`（argparse；全部支持 `--json` 输出机器可读）

```
disklens scan <root> [--json]
disklens snapshots [--volume K] [--json]
disklens top <snapshot_id> [--limit N] [--min-bytes B] [--json]
disklens tree <snapshot_id> [--rel PATH] [--depth N] [--json]
disklens diff <a> <b> [--limit N] [--json]
disklens dupes <root> [<root>...] [--min-size B] [--json]      # 跑 Czkawka 并存结果
disklens rules list|validate <file>|import <file>|export|versions|rollback <ver> [--json]
disklens software <snapshot_id> [--json]                       # 匹配规则 → claims → software_summary
disklens plan <snapshot_id> --target-gb 50 [--include-stat] [--json]
disklens apply <snapshot_id> --candidate ID... [--mode quarantine|trash|delete] [--yes]
disklens ops list|show <op_id>|restore <op_id>|purge <op_id>
disklens engines [--json]
disklens selftest?  (可选)
disklens gui         # 启动界面
```
根参数 `--db PATH` 覆盖数据库路径。`main(argv=None) -> int`。

### 4.11 `ui/`（PySide6；`python -m disklens gui` 也是入口）

- `app.py: main()` → QApplication + MainWindow，浅色现代主题即可；中文字体（微软雅黑）。不能依赖 WebEngine。
- 左导航（QListWidget）+ 右 QStackedWidget，8 页：总览 / 空间分析 / 重复文件 / 软件资源 / 变化追踪 / 清理中心 / 操作记录 / 知识库。设置可放总览底部或单独页。
- 长任务（扫描、查重、执行）全部放 `QThread`/worker（workers.py），UI 不阻塞，有进度条与「取消」按钮。扫描进行中禁切换驱动。
- `widgets.py`：`TreemapWidget(QWidget)`（squarified treemap，QPainter 手绘；矩形色块按文件夹层级着色；click → 信号 `clicked(rel_path)` 用于下钻；hover tooltip 显示路径/字节/占比）。`BarWidget` 可选。
- 页面功能要点：
  - **总览**：本机卷列表（用 `shutil.disk_usage` / GetLogicalDriveStringsW 拿固定盘）→ 每卷使用率卡片；「立即扫描」按钮；最近一次快照摘要；引擎状态（Czkawka 是否可用）；一页看全。
  - **空间分析**：选卷/目录 → 扫描（进度、取消）→ 摘要条 + Treemap（点击下钻、面包屑）+ Top 大文件表 + 最大目录表。「重新扫描/打开快照」。
  - **重复文件**：范围输入（默认最近扫描的卷根）、最小大小（MB）→ 运行 Czkawka（后台）→ 组列表（每组大小/数量/可释放）+ 文件列表；「生成清理候选」（加入清理中心草稿）。
  - **软件资源**：选快照 → 按软件汇总表（总占用、资源条目）；展开看明细；未归属提示。
  - **变化追踪**：选卷 → 两次快照下拉（默认最近两次）→ 时间线 + 增长最大目录/文件、新增/删除文件表 + 净变化。
  - **清理中心**：目标输入（GB）+ 生成三套方案（保守/均衡/深度）→ 表格（勾选、风险徽标、释放量、说明）；每项可展开看 explanation；「预览」对话框列清单与影响；「执行」二次确认 → 选隔离区（默认）/回收站 → 进度 → 结果。手动加入的重复候选也在列表里。
  - **操作记录**：操作列表（时间、模式、状态、计划/执行/实测释放）→ 明细 → 「恢复」（隔离区项）或「永久清除隔离区」。
  - **知识库**：内置 + 用户规则列表（id/软件/标题/风险/说明）；「导入规则包」文件对话框 → 结果；版本列表 + 回滚；显示用户目录路径。
- 首次启动自动建库（paths.default_db_path）。关闭窗口时停止 worker。
- 必须有 offscreen 冒烟测试 `tests/test_ui_smoke.py`（QT_QPA_PLATFORM=offscreen，构建 MainWindow 不崩、页面数正确、TreemapWidget paint 一次到 QPixmap 不崩）。

## 5. 测试与验收（详见 docs/acceptance.md）

- 子智能体的每个模块必须有 `tests/test_<module>.py`，且 `pytest -q` 全绿。
- 不使用真实用户目录做破坏性测试；测试全部在 `tmp_path` 下。真实盘扫描仅允许只读。

## 6. 实现回写：与初稿契约的差异（v1.0.0–v1.0.1 实况）

> 上面 §1–§5 是开工时的契约初稿。实现和真机实测暴露了几处必须修订的地方；**以本节为准**，正文对应位置将在下次大改时合并。每一条都对应代码与测试，不是设想。

### 6.1 扫描（§4.2）

- **元数据一律取自 `os.lstat(entry.path)`**，不用 `entry.stat()`：本机 Windows + Python 3.12.11 实测 `DirEntry.stat(follow_symlinks=False/True)` 返回 `st_dev=0, st_ino=0, st_nlink=0`，会让全部文件 `file_key="0:0"` 被误判成同一物理文件的硬链接、计入字节只剩第一份。回归测试：同目录 4 个不同文件 → `unique_bytes ==` 各自大小之和。参见 `core/scan.py:259`。
- entry 行用显式 id（`next_id = max(MAX(entries.id), sqlite_sequence.seq) + 1`）经 `store.conn` 批量 `INSERT`（每 2000 行 commit），因为要预分配 id 计算 `parent_id`；目录 `charge_bytes` 用 `store.update_charge` 每 5000 条一批回填。删除最新快照后 id 不复用。
- 扫描根自身是 junction/symlink 时仍进入（只跳过扫描过程中遇到的 reparse 子项）。重解析点计数含文件与目录符号链接和 junction。
- 取消 / 截断 / 根打开失败也照样上卷目录 charge，已落盘快照自洽：`根 charge == unique_bytes == 直属子项 charge 之和`。`progress` 开始时即回调一次（回调里可置 cancel）。`max_entries` 按 entry 行数（含根）截断；`max_entries=1` → 仅根，`status=complete`，`note="truncated at 1"`。
- 根路径缺失/非目录/空串在创建快照前 `ValueError`（不产生快照行）；根存在但无法列目录 → 快照 `status="failed"`、`error_count=1`、`note="failed to open root: ..."`。
- 内存：不在内存保留 entry 列表（只留 `own_charge`、`dir_parent`/`dir_order`、待扫队列、`seen_file_keys` 集合、2000 行批缓冲）。

### 6.2 聚合与差异（§4.3–4.4）

- `summary` = snapshot 行 + `child_count`（根直属子项数）。`children(store, sid, None)` 等价于传根 id；排序 `charge_bytes DESC, id ASC`。
- `top_files` 排序 `charge_bytes DESC, logical_bytes DESC, rel_path ASC`；`largest_dirs` 排除根且只含目录；`limit<=0` → `[]`。`min_bytes` 语义为 `charge_bytes >= min_bytes`。
- `treemap`：起始节点深度 0，`depth < max_depth` 的目录才展开（`max_depth=3` → 0..3 共 4 层）；每个展开目录保留前 `max_children` 个子项，其余合并为 `{"name":"其他 N 项","rel_path":"","bytes":sum,"is_dir":true,"aggregated":true,"children":[]}`；所有节点都带 `children`；未知 `rel_path` 抛 `ValueError`。
- `search`：对 `rel_path` 或 `name` 做 SQLite `LIKE` 子串匹配（ASCII 大小写不敏感，`%`/`_`/`\` 已转义；非 ASCII 不折叠）；空查询或 `limit<=0` → `[]`。
- **diff 的四个字节和 `added_bytes / removed_bytes / grew_bytes / shrank_bytes` 只统计文件行**（目录行不参与求和，防重复计入）；`grew_dirs` 仅展示（双侧都是目录、`b.charge>a.charge`、排除根）。`shrank_bytes` 为正的缩减量。`delta_bytes = b.unique_bytes − a.unique_bytes`。`removed_files` 只含 `{rel_path, bytes}`，`added_files` 含 `{rel_path, bytes, mtime_ns}`。`top_dirs` 是**根的直接子项**（顶层文件也包含、零变化也列出）按 `delta DESC, rel_path ASC` 排序取前 `min(10, limit)`。`limit` 对每个列表独立生效。同根比较先 `normpath` 去尾分隔符再小写；`volume_key` 必须相等。
- 硬链接副作用：两次扫描遍历顺序变化可能让同一物理数据的计入归属换名，diff 按路径看会「此消彼长」而物理净变化为 0，总净变化仍正确。

### 6.3 查重引擎（§4.5，实测 Czkawka 12.0.2）

- 实际调用：`czkawka_cli.exe dup -d <root> [-d <root2> ...] -p <tmp.json> -N -M -W -m <min_bytes> -s HASH -t BLAKE3 -D NONE`。**`-d` / `-e` 每个目录都要重复写 flag**（`-d dir1 dir2` 会 exit 2）。参数名以实测为准（`-D NONE` 永不删除）。
- `--pretty-file-to-save`（`-p`）产出的 JSON 是**按文件大小字符串作键的对象**：`{"4096": [[{"path": "...", "modified_date": 1797692118, "size": 4096, "hash": "<64位hex>"}, ...]], ...}`；值是该大小的组列表，每组是文件记录列表；无重复为 `{}`。`modified_date` 是 Unix 秒 → 适配器换算成 `mtime_ns`。解析器另对顶层列表、`{"dup_files":[...]}` 旧形态做了防御兼容，但主路径是上面的形态。
- 退出码：带 `-W` 时找到重复也是 0；不带 `-W` 找到重复为 11；非法参数为 2（stderr 有 `error:`）。适配器接受 `(0, 11)`，其余抛 `EngineError`（附 stderr 尾部）。子进程输出用 UTF-8（`errors="replace"`），`CREATE_NO_WINDOW`。
- JSON 里的 Windows 路径被 czkawka 转成**全小写**，解析器原样保留；`os.stat` 在 Windows 上仍有效，存在性正常。
- 组后处理：对每条路径 `os.stat` 剔除已不存在的；按 `(st_dev, st_ino)` 物理身份去重，`files` 即物理独立副本；`reclaimable_bytes = max(0, (distinct−1) × size)`；`distinct<2` 或 `size<=0` 跳过。`digest` 取 `hash` 字段，缺失时退化为 `sha1("\n".join(sorted(paths)))`；`(digest,size)` 防御性去重；组按 `reclaimable_bytes` 降序。
- 运行控制：`Popen(...).communicate(timeout=0.1)` 轮询；`cancel` 预置在启动前即抛 `EngineCancelled`（不建临时目录、不启进程）；运行中置位 → `terminate()`，超时 `kill`，再抛 `EngineCancelled`。临时 JSON 在 `tempfile.mkdtemp()`，`finally` 清理。`progress` 为字符串回调（每秒心跳 + 转发子进程 stdout 行，`-M` 下通常静默）。预置取消时 `EngineCancelled` 是 `EngineError` 子类。

### 6.4 知识库（§4.6）

- **matcher SQL 只累加文件行**：`SUM(CASE WHEN is_dir=0 THEN charge_bytes ELSE 0 END)` 为 bytes，`SUM(CASE WHEN is_dir=0 THEN 1 ELSE 0 END)` 为 file_count。原因：目录行已是子树和，再 SUM 会逐层多计。嵌套父项扣除子项时 bytes 与 file_count 都扣。
- **内置规则 28 条**（不是初稿举例的含 Windows Update 版本）：Windows 5（temp / thumbnails / inetcache / crashdumps / wer）、浏览器 3、开发缓存 8（pip/uv/npm/pnpm 为 `native_cli`，其余 quarantine）、AI 5、即时通信 2（discord quarantine、wechat.files R4 informational）、游戏 1、创作 1、驱动 2、办公 1（office.filecache R4 informational）。**Windows Update 下载缓存因位于 `%WINDIR%` 之下被安全约束排除，未收录。** OfficeFileCache 因微软官方警告手删可致客户端崩溃/数据不可恢复而降为 R4 信息类。
- **`_subtree_stats` 必须走 `(snapshot_id, rel_path)` 索引**（v1.0.1）：精确行与后代范围分两条 SQL 查询。不要在同一个 `WHERE` 里用 `OR` 合并（SQLite 3.50.4 实测会改走 `idx_entries_snap_charge(snapshot_id)` 全快照扫描）；也不要用 `substr(rel_path,1,?)=?`（307 万行快照每条 claim 约 25 秒）。范围上界用 `rel + "0"`（因 `"/" < "0"`），实测 49k 文件子树 0.05 秒。回归测试：`tests/test_kb.py::test_subtree_stats_index_range_boundaries`。
- pip/uv/npm/pnpm 的 `cleanup_method="native_cli"`（初稿示例写 quarantine 是为了让执行层白名单适配器真正激活；`native_command` 仅展示，执行器按规则 id 走 `execute/native.py` 白名单）。
- `RuleStore.import_pack`：先全量校验，失败抛 `RulePackError(ValueError)`（`.errors` 列出全部问题，含包内重复 id）；**总是**写导入前备份（用户规则为空也写空基线，`version_id` 形如 `YYYYMMDD-HHMMSS-NNN`，永不为 None）。备份文件结构 `{"version_id","created_at","rules":[当前用户规则原始 dict]}`；`rollback` 先完整校验备份再整体替换用户规则目录，不新增备份（版本数不变）。`export_pack` = `{"schema":"disklens.rulepack/v1","rules":[生效规则（内置+用户覆盖）]}`。`history.jsonl` 每次 import/rollback 一行（time、action、rules、version_id、detail）。损坏的备份或用户规则文件响亮报错，不静默跳过。
- `validate_rule` 在初稿安全清单之外还拒绝：用户 Shell 目录根（Documents/Desktop/Pictures/Videos/Music/Downloads 与 OneDrive 对应目录）作为清理根、它们的上级（`C:\Users`、`AppData`）、`ProgramData` 根、UNC 根、设备命名空间路径、展开后非绝对路径或含 `..` 逃逸；`%WINDIR%` 恒拒。
- `native_command` / `references` / `verify` / `notes` 在 schema 中为可选字段；28 条内置规则都带非空 `references`。

### 6.5 决策层（§4.7）

- **重复候选 `paths` = 该组中除「保留副本」之外的绝对路径**（初稿写的是组内全部路径；已按 lead 修订）。保留副本（keeper）= 按 `(mtime_ns or 0, len(path), path)` 取最小者；`bytes = reclaimable_bytes`；`title = f"重复文件 ×{组文件数}（每份 {size_bytes} 字节）"`；`meta` 带 `run_id/digest/size_bytes/keep/group_size`。硬链接不算独立副本，不生成候选。
- 重叠丢弃：重复组的**移除路径**只要落入某个规则 candidate 的子树就整体丢弃，并在覆盖它的规则 candidate 的 `meta["dropped_duplicate_overlaps"]` 留记录（含 candidate_id、digest、overlaps_rule、overlap_paths、reason）；仅 keeper 在规则树内不丢弃。判定用 `normcase(abspath)` + `commonpath` 路径边界，大小写不敏感。
- `candidates_from_claims` 对完全相同的 `rule:{rule_id}:{root_rel_path}` 防御性去重；`rule candidate` 一律 `reversible=True`（含 native_cli —— 看 explanation 的「隔离区可恢复」与 native_cli 的「工具清理不可直接恢复」措辞时注意区分，不要单凭 reversible 展示「可恢复」）；`method` 对 `native_cli` 规则在 `adapter_available` 为真时为 `native_cli`，否则降级 `quarantine`（`native_command=None`）。
- `stat_candidates`：`charge_bytes >= min_bytes` 的文件，`kind="stat"`、`risk="R3"`、`method="quarantine"`、`id=f"stat:{rel_path}"`；`min_bytes<=0` 返回 `[]`。`build_candidates(store, snapshot_id, rules, dup_run=None, *, include_stat=False)`；快照不存在时三个函数均 `ValueError`。
- planner：`PROFILES` conservative→{R0}，balanced→{R0,R1,R2}，deep→{R0,R1,R2,R3}；`deep` 里 R3 项 `meta["requires_review"]=True`（深拷贝，不改输入）；按 `(weight, -bytes)` 贪心到 target；`total_bytes>=target` → `feasible=True`；不足则全选并 `feasible=False`。R4/R5、未知风险、零或负字节永不入选。`CleanupPlan.id=f"{profile}-{target_bytes}"`。

### 6.6 执行层（§4.8）

- **mixed 操作也可恢复**：`execute(mode=None)` 按各候选 method 执行会建 `mode="mixed"` 的操作（CLI `apply` 默认就是 None）。`ops.restore_operation` 对 `mode=="quarantine"`，以及 `mode=="mixed"` 且该 op 存在隔离 manifest 的情况允许恢复；trash/delete、无 manifest 的 mixed 仍报错 `"only quarantine operations can be restored"`。否则默认 apply 隔离的文件会永远无法通过 ops/CLI/UI 恢复。
- 状态判定顺序（实现为准）：`cancelled` → `done`（failed==0 且 done>0）→ `failed`（done==0 且 failed+skipped>0）→ `partial`（failed 或 skipped>0）→ `done`。含义：只有 done 与 skipped 且无 failed 时状态是 `done`。
- `allowed_roots=[]` 表示「给了但不允许任何根」⇒ 一律拒绝（fail-closed）；只有 `None` 才不限制。
- guards 额外加固：补上 `%ProgramData%\Microsoft\Windows\Start Menu`；UNC 共享根本身保护；剥离 `\\?\`、`\\.\` 前缀；每段尾部空格/点按 Win32 规则归一（防 `C:\Windows \System32` 绕过）；无法映射的 `\\?\Volume{...}` 等 NT 命名空间 fail-closed。
- 恢复冲突：目标已存在 → 该项 `status="failed", error="destination exists"`，manifest 条目保持 `"done"`（解决冲突后可重试），成功才改 `"restored"`；ops 按 `normcase(abspath(normpath(path)))` 匹配 DB 行，只把 `operation_items.status` 从 `"done"` 改为 `"restored"`。
- purge：首次按 `status=="done"` 条目累计 `freed_bytes`/`files`，`rmtree` 隔离 files 目录后写 `purged_at`（entries 保留）；再次 purge 返回 `{freed_bytes:0, files:0, error:None}`；purge 后 restore 报 `"quarantine was purged; ..."`。`ops.purge_quarantine` 返回 quarantine dict（含 `error` 键），并把事件追加进 operation `summary["purges"]`、首次成功写 `summary["purged"]`；restore 成功追加 `summary["restores"]`。操作表其余列不动。
- 隔离细节：首次 `quarantine_paths` 即写初始 manifest（即使全失败 entries 为空）；失败项不进 manifest；目录体积只统计普通文件（lstat，不跟嵌套符号链接）；隔离文件名做非法字符替换与 >150 字符截断（正常即 `<n>__<basename>`）；返回项同时含 `size` 与 `bytes`、`stored_rel`。移动 `os.replace`，跨卷失败回退；跨卷删除源阶段部分失败时可能留下未入 manifest 的隔离副本（只在异常路径出现，fail-loud 记录，不自动清理）。
- executor：`mode` 非法直接 `ValueError` 且不建 op；未知 candidate method 逐路径记 `skipped`，不调用任何文件操作；`summary` 含 `candidates`/`by_candidate`/`note`/`notes`；`note` 固定说明 freed_measured 是真实卷空闲差、同卷隔离≈0；意外异常尽力把 op 收尾为 `failed` 写 `summary.error` 后重抛；`freed_measured` 只用前后都测成功的卷求和后 `max(0, …)`；native 不可用/失败回退 quarantine 时 item 可 `done` 但 `error` 记 `"native adapter unavailable; fell back to quarantine"` 或 `"native failed: …; fell back to quarantine"`，成功时 `summary.by_candidate[].fallback=true`。
- `path_bytes` 对目录内硬链接去重（v1.0.1）：同一 `(st_dev, st_ino)` 的后续链接记 0，使隔离目录时 `executed_bytes` 与规划侧的 `charge_bytes` 同口径。注意这是**单个候选路径内**去重：若同一物理文件被拆成多个候选，各自仍会算一次（规划侧则由扫描顺序决定归属）。`quarantine.manifest.entries[].size` 仍是逻辑大小（隔离搬运的字节数），`purge` 的 `freed_bytes` 也按逻辑字节汇总，不等于卷空闲差。
- trash：额外拒绝空路径、不存在、盘符根、symlink/junction（返回 failed 不抛异常）；不做按名字（System/Windows）的特殊判断；`SHFileOperationW` 受 MAX_PATH 260 限制，更长路径返回 failed。
- native：`DISKLENS_NATIVE_DRYRUN` 非空即不执行，返回 `ok:false, exit_code:-1`；`adapter_available` 只判「id 在白名单且可执行文件可解析」，不代表子命令一定可用；白名单表只有 pip.cache/uv.cache/npm.cache/pnpm.store 四条。
- `verify_ok` 是结果镜像（done→1），不是独立内容级校验；回收站/删除的 done 另做「路径确已消失」检查。

### 6.7 CLI / UI / 打包（§4.10–§4.11）

- CLI 实际命令树见 `disklens --help` 与 README；`apply --mode` 还接受 `native_cli`；`rules export --out FILE --json` 返回 `{"out","count"}`，无 `--out` 时打印整包；`rules validate` 额外检查包内重复 id。退出码：0 成功；1 业务错误/校验失败/操作非 done/restore 有失败；2 参数错误、未知候选 ID、非 tty 未 `--yes`、`target-gb` 换算 ≤0；130 Ctrl-C。`ops restart/purge` 的 JSON 返回由 ops 函数给出。
- UI 实际：8 页类在 `ui/pages.py`（约 3600 行），自绘 `TreemapWidget` 在 `ui/widgets.py`；`MainWindow` 在 `ui/app.py`。后台线程：`ScanWorker`、`DupesWorker`、`ExecuteWorker`、`RestoreWorker`、`PurgeWorker`、`PlanWorker`（各自线程内持有独立 `Store` 连接）。软件资源页的规则匹配在主线程同步执行；恢复/永久清除不提供取消。offscreen 冒烟在 `tests/test_ui_smoke.py`（字体目录可用 `QT_QPA_FONTDIR=C:\Windows\Fonts`）。
- 打包：新增 `packaging/entry_gui.py`、`packaging/entry_cli.py`、`packaging/disklens.spec`（PyInstaller onedir，一个 COLLECT 里两个 EXE：窗口 `DiskLens.exe` 与控制台 `disklens-cli.exe`，共享 `_internal`；规则 JSON 与 `vendor/czkawka/czkawka_cli.exe` 随包）。`scripts/build.ps1` 负责构建、补文档、压缩 `dist\DiskLens-v<version>-win-x64.zip`；`scripts/smoke_built.ps1` 对成品做隔离临时目录黑盒冒烟（含 offscreen 启动 GUI）。构建产物 `dist/`、`build/` 不入 git；`vendor/czkawka/*.exe` 不入 git（`scripts/fetch_engines.py` 下载校验）。版本号 1.0.1（`src/disklens/__init__.py` 为单一真源，pyproject 同步）。
- 原「安装包 ≤30 MB」指标正式放弃：PySide6 + Python 运行时目录式分发约 147 MB（实测见 docs/acceptance.md）。
