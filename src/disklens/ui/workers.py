"""后台工作线程（QThread）：长任务永不阻塞界面线程。

约定：
- 每个 worker 在自己的 ``run()`` 里打开独立的 ``Store(db_path)``（SQLite 连接不跨线程共享），
  结束后关闭；界面线程只读自己的 ``Store``。
- 终态信号二选一（外加取消）：``finished(object)`` / ``failed(str)`` / ``cancelled()``。
  注意 ``finished`` 是 ``Signal(object)``，覆盖了 ``QThread.finished`` 无参信号。
- ``cancel()`` 设置 ``threading.Event``；底层扫描 / 查重 / 执行函数在安全点响应。
"""
from __future__ import annotations

import json
import threading
from typing import Any

from PySide6.QtCore import QThread, Signal

from .. import paths
from ..core.db import Store
from ..core.models import Candidate, DupRun


def _err_text(exc: BaseException) -> str:
    text = str(exc).strip()
    if text:
        return text
    return type(exc).__name__


def dup_run_from_store(store: Store, run_id: str) -> DupRun:
    """从数据库还原一次查重记录为 ``DupRun``（供清理中心 / 历史加载使用）。"""
    meta = None
    for info in store.list_duplicate_runs():
        if info.get("run_id") == run_id:
            meta = info
            break
    if meta is None:
        raise ValueError(f"查重记录不存在：{run_id}")
    scope: list[str] = []
    raw_scope = meta.get("scope")
    if isinstance(raw_scope, list):
        scope = [str(s) for s in raw_scope]
    elif isinstance(raw_scope, str) and raw_scope.strip():
        try:
            parsed = json.loads(raw_scope)
            if isinstance(parsed, list):
                scope = [str(s) for s in parsed]
            else:
                scope = [str(parsed)]
        except (ValueError, TypeError):
            scope = [raw_scope]
    groups = store.list_duplicate_groups(run_id)
    run = DupRun(
        run_id=run_id,
        scope=scope,
        groups=groups,
        created_at=str(meta.get("created_at") or ""),
    )
    total = meta.get("total_reclaimable")
    if isinstance(total, (int, float)) and total > 0:
        run.total_reclaimable = int(total)
    return run


class BaseWorker(QThread):
    """带取消事件与三态终态信号的线程基类。"""

    progress = Signal(object)
    finished = Signal(object)  # type: ignore[assignment]
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, db_path: str, parent: Any = None):
        super().__init__(parent)
        self.db_path = str(db_path)
        self._cancel = threading.Event()

    # ------------------------------------------------------------------ 取消
    def cancel(self) -> None:
        self._cancel.set()

    def is_cancelled(self) -> bool:
        return self._cancel.is_set()

    # ------------------------------------------------------------------ 工具
    def _open_store(self) -> Store:
        return Store(self.db_path)

    def _close_store(self, store: Store | None) -> None:
        if store is not None:
            try:
                store.close()
            except Exception:
                pass


# --------------------------------------------------------------------------- 扫描
class ScanWorker(BaseWorker):
    """``core.scan.scan`` → ``finished(ScanResult)``；``progress(dict)``。"""

    def __init__(self, db_path: str, root: str, max_entries: int | None = None, parent: Any = None):
        super().__init__(db_path, parent)
        self.root = str(root)
        self.max_entries = max_entries

    def run(self) -> None:  # noqa: D401 - QThread 入口
        store: Store | None = None
        try:
            from ..core.scan import scan

            store = self._open_store()

            def on_progress(p: Any) -> None:
                if self.is_cancelled():
                    return
                if isinstance(p, dict):
                    payload = p
                else:
                    payload = {
                        "files": int(getattr(p, "files", 0) or 0),
                        "dirs": int(getattr(p, "dirs", 0) or 0),
                        "bytes": int(getattr(p, "bytes", 0) or 0),
                        "current_path": str(getattr(p, "current_path", "") or ""),
                    }
                self.progress.emit(payload)

            if self.max_entries is None:
                result = scan(store, self.root, progress=on_progress, cancel=self._cancel)
            else:
                result = scan(store, self.root, progress=on_progress, cancel=self._cancel, max_entries=self.max_entries)
            self.finished.emit(result)
        except Exception as exc:  # noqa: BLE001 - 终态必须发出
            self.failed.emit(_err_text(exc))
        finally:
            self._close_store(store)


# --------------------------------------------------------------------------- 查重
class DupesWorker(BaseWorker):
    """``CzkawkaEngine.find_duplicates`` → 落库 → ``finished(DupRun)``；``progress(str)``。"""

    def __init__(self, db_path: str, roots: list[str], min_bytes: int = 1024 * 1024, parent: Any = None):
        super().__init__(db_path, parent)
        self.roots = [str(r) for r in (roots or [])]
        self.min_bytes = int(min_bytes)

    def run(self) -> None:
        store: Store | None = None
        try:
            from ..engines.base import EngineCancelled
            from ..engines.czkawka import CzkawkaEngine

            store = self._open_store()
            engine = CzkawkaEngine()
            status = engine.status()
            if not status.available:
                detail = status.note or "未找到 czkawka_cli.exe"
                self.failed.emit(f"查重引擎不可用：{detail}")
                return

            def on_progress(message: Any) -> None:
                if isinstance(message, str):
                    self.progress.emit(message)
                else:
                    self.progress.emit(str(message))

            try:
                run = engine.find_duplicates(
                    self.roots,
                    min_size_bytes=self.min_bytes,
                    progress=on_progress,
                    cancel=self._cancel,
                )
            except EngineCancelled:
                self.cancelled.emit()
                return
            if self.is_cancelled():
                self.cancelled.emit()
                return
            # 重新计算可释放合计（DupRun.__post_init__ 已做；这里保证非负）
            run.total_reclaimable = sum(max(0, int(g.reclaimable_bytes or 0)) for g in run.groups)
            store.save_duplicate_groups(run)
            self.finished.emit(run)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(_err_text(exc))
        finally:
            self._close_store(store)


# --------------------------------------------------------------------------- 执行清理
class ExecuteWorker(BaseWorker):
    """``execute.execute`` → ``finished(op_id)``；``progress(dict)``（done/total/current）。"""

    def __init__(self, db_path: str, candidates: list[Candidate], mode: str | None = None, parent: Any = None):
        super().__init__(db_path, parent)
        self.candidates = list(candidates or [])
        self.mode = mode

    def run(self) -> None:
        store: Store | None = None
        try:
            from ..execute import executor
            from ..execute.quarantine import Quarantine

            store = self._open_store()
            quarantine = Quarantine(paths.quarantine_dir())

            def on_progress(payload: Any) -> None:
                if isinstance(payload, dict):
                    self.progress.emit(payload)
                else:
                    self.progress.emit({"current": str(payload)})

            op_id = executor.execute(
                store,
                self.candidates,
                mode=self.mode,
                quarantine=quarantine,
                progress=on_progress,
                cancel=self._cancel,
            )
            self.finished.emit(op_id)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(_err_text(exc))
        finally:
            self._close_store(store)


# --------------------------------------------------------------------------- 恢复 / 清除隔离区
class RestoreWorker(BaseWorker):
    """``ops.restore_operation`` → ``finished(dict)``。"""

    def __init__(self, db_path: str, op_id: int, parent: Any = None):
        super().__init__(db_path, parent)
        self.op_id = int(op_id)

    def run(self) -> None:
        store: Store | None = None
        try:
            from ..execute import ops
            from ..execute.quarantine import Quarantine

            store = self._open_store()
            self.progress.emit(f"正在恢复操作 #{self.op_id} 的隔离文件…")
            res = ops.restore_operation(store, self.op_id, Quarantine(paths.quarantine_dir()))
            self.finished.emit(res)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(_err_text(exc))
        finally:
            self._close_store(store)


class PurgeWorker(BaseWorker):
    """``ops.purge_quarantine`` → ``finished(dict)``。"""

    def __init__(self, db_path: str, op_id: int, parent: Any = None):
        super().__init__(db_path, parent)
        self.op_id = int(op_id)

    def run(self) -> None:
        store: Store | None = None
        try:
            from ..execute import ops
            from ..execute.quarantine import Quarantine

            store = self._open_store()
            self.progress.emit(f"正在永久清除操作 #{self.op_id} 的隔离文件…")
            res = ops.purge_quarantine(store, self.op_id, Quarantine(paths.quarantine_dir()))
            self.finished.emit(res)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(_err_text(exc))
        finally:
            self._close_store(store)


# --------------------------------------------------------------------------- 生成清理方案
class PlanWorker(BaseWorker):
    """生成候选 + 三档方案 → ``finished({"plans", "candidates", "stats"})``。

    在后台线程里打开独立 Store：``match_rules`` 会写 claims、读 entries（可能耗时数秒）。
    """

    def __init__(
        self,
        db_path: str,
        snapshot_id: int,
        target_bytes: int,
        include_stat: bool = False,
        dup_run_id: str | None = None,
        extra_candidates: list[Candidate] | None = None,
        parent: Any = None,
    ):
        super().__init__(db_path, parent)
        self.snapshot_id = int(snapshot_id)
        self.target_bytes = int(target_bytes)
        self.include_stat = bool(include_stat)
        self.dup_run_id = dup_run_id
        self.extra_candidates = list(extra_candidates or [])

    def run(self) -> None:
        store: Store | None = None
        try:
            from ..decide.candidates import build_candidates, stat_candidates
            from ..decide.planner import make_plans
            from ..kb.loader import load_active_rules

            store = self._open_store()
            self.progress.emit("正在加载知识库规则…")
            rules = load_active_rules(paths.app_data_dir())
            dup_run: DupRun | None = None
            if self.dup_run_id:
                self.progress.emit("正在读取最近一次查重结果…")
                dup_run = dup_run_from_store(store, self.dup_run_id)
            self.progress.emit("正在匹配规则并生成候选…")
            try:
                candidates = list(
                    build_candidates(
                        store,
                        self.snapshot_id,
                        rules,
                        dup_run,
                        include_stat=self.include_stat,
                    )
                )
            except TypeError:
                # 兼容不含 include_stat 参数的构建。
                candidates = list(build_candidates(store, self.snapshot_id, rules, dup_run))
                if self.include_stat:
                    candidates.extend(stat_candidates(store, self.snapshot_id))
            if self.is_cancelled():
                self.cancelled.emit()
                return

            existing = {c.id for c in candidates}
            manual = 0
            for cand in self.extra_candidates:
                if cand.id in existing:
                    continue
                candidates.append(cand)
                existing.add(cand.id)
                manual += 1

            self.progress.emit("正在生成三档清理方案…")
            plans = make_plans(candidates, self.target_bytes)
            kinds: dict[str, int] = {}
            for cand in candidates:
                kinds[cand.kind] = kinds.get(cand.kind, 0) + 1
            try:
                claim_count = len(store.list_claims(self.snapshot_id))
            except Exception:
                claim_count = 0
            stats = {
                "candidates": len(candidates),
                "manual": manual,
                "rules": len(rules),
                "claims": claim_count,
                "kinds": kinds,
                "include_stat": self.include_stat,
                "dup_run_id": self.dup_run_id or "",
                "target_bytes": self.target_bytes,
            }
            self.finished.emit({"plans": plans, "candidates": candidates, "stats": stats})
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(_err_text(exc))
        finally:
            self._close_store(store)


__all__ = [
    "BaseWorker",
    "DupesWorker",
    "ExecuteWorker",
    "PlanWorker",
    "PurgeWorker",
    "RestoreWorker",
    "ScanWorker",
    "dup_run_from_store",
]
