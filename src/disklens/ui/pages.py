"""DiskLens 的八个页面（PySide6）。

每页都是 ``BasePage`` 子类：自带标题、可滚动内容区、后台 worker 管理与 ``refresh() / on_show()`` 钩子。
页面只读写主窗口传入的 ``Store``（界面线程）；所有长任务走 ``QThread`` worker，worker 内部自建 Store。
"""
from __future__ import annotations

import json
import os
import re
import shutil
from collections import Counter
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from .. import paths
from ..core import aggregate, diff
from ..core.models import Candidate, CleanupPlan, DupRun, Rule
from .theme import (
    COLORS,
    RISK_ORDER,
    confidence_label,
    fmt_bytes,
    fmt_int,
    fmt_mtime_ns,
    fmt_signed_bytes,
    fmt_time,
    item_status_label,
    method_label,
    mode_label,
    op_status_label,
    risk_default_action,
    risk_text,
    truncate,
)
from .widgets import (
    StatCard,
    TreemapWidget,
    UsageBar,
    clear_layout,
    fill_table,
    make_button,
    make_card,
    make_item,
    make_label,
    make_subcard,
    make_table,
    repolish,
    risk_item,
    shorten_middle,
)
from .workers import (
    BaseWorker,
    DupesWorker,
    ExecuteWorker,
    PlanWorker,
    PurgeWorker,
    RestoreWorker,
    ScanWorker,
    dup_run_from_store,
)

PAGE_KEYS: list[str] = [
    "overview",
    "analyze",
    "duplicates",
    "software",
    "history",
    "cleanup",
    "operations",
    "rules",
]
PAGE_TITLES: list[str] = [
    "总览",
    "空间分析",
    "重复文件",
    "软件资源",
    "变化追踪",
    "清理中心",
    "操作记录",
    "知识库",
]

SNAP_STATUS_LABELS: dict[str, str] = {
    "running": "扫描中",
    "complete": "完成",
    "cancelled": "已取消",
    "failed": "失败",
}

_STATUS_ROLES: dict[str, str] = {
    "muted": "muted",
    "hint": "hint",
    "error": "errorText",
    "success": "successText",
    "warning": "warningText",
}


# --------------------------------------------------------------------------- 模块级工具
def fixed_drives() -> list[str]:
    """本机存在的盘符（A:–Z: 逐个探测）；非 Windows 回退到根目录 ``/``。"""
    out: list[str] = []
    if os.name == "nt":
        for code in range(ord("A"), ord("Z") + 1):
            root = f"{chr(code)}:\\"
            try:
                if os.path.exists(root):
                    out.append(root)
            except OSError:
                continue
    else:
        out.append(os.path.abspath(os.sep))
    return out


def snap_status_label(status: Any) -> str:
    if not status:
        return "—"
    return SNAP_STATUS_LABELS.get(str(status), str(status))


def snapshot_display(snap: dict) -> str:
    when = fmt_time(snap.get("finished_at") or snap.get("started_at"))
    return (
        f"#{snap.get('id')} · {snap.get('root_path', '')} · {when} · "
        f"{snap_status_label(snap.get('status'))} · {fmt_bytes(snap.get('unique_bytes'))}"
    )


def _set_role_if_changed(label: QLabel, role: str) -> None:
    if label.property("role") != role:
        label.setProperty("role", role)
        repolish(label)


def _abs_from_root(root_path: str | None, rel_path: str | None) -> str:
    rel = str(rel_path or "")
    root = str(root_path or "")
    if not root:
        return rel
    if not rel:
        return root
    try:
        return os.path.join(root, rel.replace("/", os.sep))
    except Exception:
        return root + rel


def _confirm(parent: QWidget, title: str, text: str, *, default_no: bool = True) -> bool:
    default = QMessageBox.No if default_no else QMessageBox.Yes
    ans = QMessageBox.question(parent, title, text, QMessageBox.Yes | QMessageBox.No, default)
    return ans == QMessageBox.Yes


def _info(parent: QWidget, title: str, text: str) -> None:
    QMessageBox.information(parent, title, text)


def _warn(parent: QWidget, title: str, text: str) -> None:
    QMessageBox.warning(parent, title, text)


def _delta_color(delta: Any) -> str:
    try:
        v = int(delta or 0)
    except (TypeError, ValueError):
        v = 0
    if v > 0:
        return COLORS["danger"]
    if v < 0:
        return "#15803D"
    return COLORS["text_strong"]


# --------------------------------------------------------------------------- 基类
class BasePage(QWidget):
    """页面基类：标题区 + 滚动内容 + worker 生命周期。"""

    page_key: str = ""
    page_title: str = ""
    page_subtitle: str = ""

    def __init__(self, main_window: "Any"):
        super().__init__()
        self.mw = main_window
        self.store = main_window.store
        self.db_path = main_window.db_path
        self._workers: list[BaseWorker] = []
        self._shutting_down = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        scroll = QScrollArea(self)
        scroll.setObjectName("PageScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        content = QWidget()
        content.setObjectName("PageContent")
        self.body = QVBoxLayout(content)
        self.body.setContentsMargins(28, 22, 28, 26)
        self.body.setSpacing(16)
        scroll.setWidget(content)
        outer.addWidget(scroll)
        self.scroll = scroll
        self.content = content

        title = QLabel(self.page_title)
        title.setObjectName("PageTitle")
        self.title_label = title
        subtitle = QLabel(self.page_subtitle)
        subtitle.setObjectName("PageSubtitle")
        subtitle.setWordWrap(True)
        subtitle.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.subtitle_label = subtitle
        self.body.addWidget(title)
        self.body.addWidget(subtitle)

    # ------------------------------------------------------------------ 钩子
    def refresh(self) -> None:  # pragma: no cover - 子类覆写
        pass

    def on_show(self) -> None:
        self.refresh()

    # ------------------------------------------------------------------ 工具
    def _set_status(self, text: str, kind: str = "muted") -> None:
        label = getattr(self, "status_label", None)
        if label is None:
            return
        role = _STATUS_ROLES.get(kind, "muted")
        _set_role_if_changed(label, role)
        label.setText(text)

    def _launch_worker(
        self,
        worker: BaseWorker,
        *,
        on_done: Any = None,
        on_failed: Any = None,
        on_progress: Any = None,
        on_cancelled: Any = None,
    ) -> None:
        if on_progress is not None:
            worker.progress.connect(on_progress)
        if on_done is not None:
            worker.finished.connect(on_done)
        if on_failed is not None:
            worker.failed.connect(on_failed)
        if on_cancelled is not None:
            worker.cancelled.connect(on_cancelled)

        def _drop(*_args: Any) -> None:
            try:
                self._workers.remove(worker)
            except ValueError:
                pass

        worker.finished.connect(_drop)
        worker.failed.connect(_drop)
        worker.cancelled.connect(_drop)
        self._workers.append(worker)
        self.mw.register_worker(worker)
        worker.start()

    def cancel_workers(self) -> None:
        for worker in list(self._workers):
            try:
                worker.cancel()
            except Exception:
                pass

    def shutdown(self) -> None:
        """窗口关闭时调用：请求取消并有限等待；超时则强制终止线程。"""
        self._shutting_down = True
        workers = list(self._workers)
        for worker in workers:
            try:
                worker.cancel()
            except Exception:
                pass
        for worker in workers:
            try:
                if worker.isRunning():
                    if not worker.wait(4000):
                        worker.terminate()
                        worker.wait(1000)
            except Exception:
                pass
        self._workers.clear()


# --------------------------------------------------------------------------- 1) 总览
class OverviewPage(BasePage):
    page_key = "overview"
    page_title = "总览"
    page_subtitle = "本机磁盘卷的使用情况、最近一次快照与查重引擎状态，一页看全。"

    request_scan = Signal(str)

    def __init__(self, main_window: "Any"):
        super().__init__(main_window)

        # ---- 卷卡片
        self.vol_card, vol_lay = make_card(18, 12)
        head = QHBoxLayout()
        head.addWidget(make_label("本机磁盘卷", "sectionTitle"))
        head.addStretch(1)
        self.vol_hint = make_label("", "hint")
        head.addWidget(self.vol_hint)
        vol_lay.addLayout(head)
        self.vol_grid = QGridLayout()
        self.vol_grid.setHorizontalSpacing(14)
        self.vol_grid.setVerticalSpacing(14)
        for col in range(3):
            self.vol_grid.setColumnStretch(col, 1)
        vol_lay.addLayout(self.vol_grid)
        self.body.addWidget(self.vol_card)

        # ---- 最近快照 + 引擎 / 数据位置
        row = QHBoxLayout()
        row.setSpacing(16)
        self.snap_card, snap_lay = make_card(18, 8)
        snap_lay.addWidget(make_label("最近一次快照", "sectionTitle"))
        self.snap_main = make_label("还没有快照", "statValue", wrap=True)
        snap_lay.addWidget(self.snap_main)
        self.snap_detail = make_label("", "muted", wrap=True, selectable=True)
        snap_lay.addWidget(self.snap_detail)
        snap_btns = QHBoxLayout()
        self.btn_goto_analyze = make_button("前往空间分析", "primary")
        self.btn_goto_analyze.clicked.connect(lambda: self.mw.switch_page(1))
        snap_btns.addWidget(self.btn_goto_analyze)
        snap_btns.addStretch(1)
        snap_lay.addLayout(snap_btns)
        snap_lay.addStretch(1)
        row.addWidget(self.snap_card, 1)

        self.env_card, env_lay = make_card(18, 8)
        env_lay.addWidget(make_label("引擎与数据位置", "sectionTitle"))
        self.engine_label = make_label("查重引擎：检测中…", "muted", wrap=True, selectable=True)
        env_lay.addWidget(self.engine_label)
        self.data_label = make_label("", "hint", wrap=True, selectable=True)
        env_lay.addWidget(self.data_label)
        env_lay.addStretch(1)
        row.addWidget(self.env_card, 1)
        self.body.addLayout(row)

        # ---- 快捷入口
        quick_card, quick_lay = make_card(16, 10)
        qrow = QHBoxLayout()
        qrow.addWidget(make_label("快捷入口", "sectionTitle"))
        qrow.addStretch(1)
        quick_lay.addLayout(qrow)
        btns = QHBoxLayout()
        btns.setSpacing(10)
        shortcuts = [
            ("空间分析", 1),
            ("重复文件", 2),
            ("软件资源", 3),
            ("变化追踪", 4),
            ("清理中心", 5),
            ("操作记录", 6),
            ("知识库", 7),
        ]
        for text, index in shortcuts:
            btn = make_button(text)
            btn.clicked.connect(lambda checked=False, i=index: self.mw.switch_page(i))
            btns.addWidget(btn)
        btns.addStretch(1)
        quick_lay.addLayout(btns)
        self.body.addWidget(quick_card)
        self.body.addStretch(1)

        self._engine_cache: tuple[float, bool, str] | None = None

    # ------------------------------------------------------------------ 数据
    def refresh(self) -> None:
        if self._shutting_down:
            return
        self._build_volume_cards()
        self._refresh_snapshot()
        self._refresh_engine()

    def on_show(self) -> None:
        self.refresh()

    def _build_volume_cards(self) -> None:
        clear_layout(self.vol_grid)
        drives = fixed_drives()
        self.vol_hint.setText(f"共 {len(drives)} 个卷 · 只读扫描，不改动任何文件")
        if not drives:
            self.vol_grid.addWidget(make_label("没有检测到可用的磁盘卷。", "muted"), 0, 0)
            return
        for i, root in enumerate(drives):
            letter = root[:2] if len(root) >= 2 else root
            card, lay = make_subcard(14, 8)
            top = QHBoxLayout()
            top.addWidget(make_label(letter, "driveLetter"))
            top.addStretch(1)
            try:
                usage = shutil.disk_usage(root)
                total, used, free = int(usage.total), int(usage.used), int(usage.free)
                ratio = (used / total) if total > 0 else 0.0
                top.addWidget(make_label(f"{ratio * 100:.1f}%", "muted"))
                lay.addLayout(top)
                bar = UsageBar()
                bar.set_ratio(ratio)
                lay.addWidget(bar)
                lay.addWidget(make_label(f"已用 {fmt_bytes(used)} / 共 {fmt_bytes(total)}", "muted"))
                lay.addWidget(make_label(f"可用 {fmt_bytes(free)}", "hint"))
            except OSError as exc:
                lay.addLayout(top)
                err = make_label(f"无法读取容量信息：{exc}", "warningText", wrap=True)
                lay.addWidget(err)
                lay.addStretch(1)
            btn_row = QHBoxLayout()
            btn_row.addStretch(1)
            scan_btn = make_button("扫描", tooltip=f"只读扫描 {root} 并生成快照")
            scan_btn.clicked.connect(lambda checked=False, r=root: self.request_scan.emit(r))
            btn_row.addWidget(scan_btn)
            lay.addLayout(btn_row)
            self.vol_grid.addWidget(card, i // 3, i % 3)

    def _refresh_snapshot(self) -> None:
        try:
            snaps = self.store.list_snapshots()
        except Exception as exc:
            self.snap_main.setText("无法读取快照")
            self.snap_detail.setText(f"读取快照列表失败：{exc}")
            return
        if not snaps:
            self.snap_main.setText("还没有快照")
            self.snap_detail.setText(
                "请先到「空间分析」扫描一个磁盘，或直接点击上方某个卷的「扫描」。\n"
                "扫描为只读操作，不会改动磁盘上的任何文件。"
            )
            self.btn_goto_analyze.setText("前往空间分析")
            return
        latest = snaps[0]
        self.snap_main.setText(f"去重后占用 {fmt_bytes(latest.get('unique_bytes'))}")
        finished = fmt_time(latest.get("finished_at") or latest.get("started_at"))
        lines = [
            f"根目录：{latest.get('root_path', '')}",
            f"快照 #{latest.get('id')} · 状态：{snap_status_label(latest.get('status'))} · 时间：{finished} · 共 {len(snaps)} 个快照",
            f"文件 {fmt_int(latest.get('total_files'))} 个 · 目录 {fmt_int(latest.get('total_dirs'))} 个 · "
            f"逻辑大小 {fmt_bytes(latest.get('logical_bytes'))}",
            f"错误 {fmt_int(latest.get('error_count'))} 个 · 重解析点跳过 {fmt_int(latest.get('reparse_skipped'))} 个",
        ]
        self.snap_detail.setText("\n".join(lines))
        self.btn_goto_analyze.setText("查看空间分析")

    def _refresh_engine(self) -> None:
        try:
            from ..engines.czkawka import CzkawkaEngine

            st = CzkawkaEngine().status()
            if st.available:
                text = f"查重引擎：Czkawka · 可用\n版本：{st.version or '未知'}\n路径：{st.path or '—'}"
                role = "successText"
            else:
                text = (
                    "查重引擎：Czkawka · 不可用\n"
                    f"原因：{st.note or '未找到 czkawka_cli.exe'}\n"
                    f"路径：{st.path or '未找到（可设置环境变量 DISKLENS_CZKAWKA 或放到 vendor/czkawka/）'}"
                )
                role = "warningText"
        except Exception as exc:
            text = f"查重引擎状态获取失败：{exc}"
            role = "warningText"
        _set_role_if_changed(self.engine_label, role)
        self.engine_label.setText(text)
        try:
            version = paths.app_version()
        except Exception:
            version = "未知"
        self.data_label.setText(
            f"数据目录：{paths.app_data_dir()}\n"
            f"隔离区目录：{paths.quarantine_dir()}\n"
            f"数据库：{self.db_path}\n"
            f"版本：{version} · 本地离线运行，数据不会离开本机"
        )


# --------------------------------------------------------------------------- 2) 空间分析
class AnalyzePage(BasePage):
    page_key = "analyze"
    page_title = "空间分析"
    page_subtitle = "选择磁盘或文件夹进行只读扫描；通过矩形树图、Top 大文件与最大目录定位空间去向。"

    def __init__(self, main_window: "Any"):
        super().__init__(main_window)
        self.current_snapshot_id: int | None = None
        self.current_rel: str = ""
        self._scan_worker: ScanWorker | None = None
        self._scanning = False

        # ---- 控制卡
        self.ctrl_card, ctrl_lay = make_card(16, 10)
        row1 = QHBoxLayout()
        row1.setSpacing(8)
        row1.addWidget(make_label("扫描目标：", "muted"))
        self.root_combo = QComboBox()
        self.root_combo.setEditable(True)
        self.root_combo.setInsertPolicy(QComboBox.NoInsert)
        self.root_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.root_combo.setMinimumWidth(220)
        self.root_combo.lineEdit().setPlaceholderText("例如 E:\\ 或 E:\\projects（只读扫描）")
        row1.addWidget(self.root_combo, 1)
        self.btn_folder = make_button("选择文件夹…")
        self.btn_folder.clicked.connect(self._choose_folder)
        row1.addWidget(self.btn_folder)
        self.btn_start = make_button("开始扫描", "primary")
        self.btn_start.clicked.connect(lambda: self.start_scan())
        row1.addWidget(self.btn_start)
        self.btn_cancel = make_button("取消", enabled=False)
        self.btn_cancel.clicked.connect(self._cancel_scan)
        row1.addWidget(self.btn_cancel)
        ctrl_lay.addLayout(row1)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        ctrl_lay.addWidget(self.progress)

        self.scan_status = make_label("", "muted", wrap=True)
        self.scan_status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        ctrl_lay.addWidget(self.scan_status)
        # 供基类 _set_status 使用
        self.status_label = self.scan_status

        snap_row = QHBoxLayout()
        snap_row.setSpacing(8)
        snap_row.addWidget(make_label("快照：", "muted"))
        self.snap_combo = QComboBox()
        self.snap_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.snap_combo.setMinimumWidth(260)
        snap_row.addWidget(self.snap_combo, 1)
        self.btn_load = make_button("加载快照")
        self.btn_load.clicked.connect(self._load_selected_snapshot)
        snap_row.addWidget(self.btn_load)
        self.btn_refresh = make_button("刷新列表")
        self.btn_refresh.clicked.connect(self._on_refresh_clicked)
        snap_row.addWidget(self.btn_refresh)
        ctrl_lay.addLayout(snap_row)
        self.body.addWidget(self.ctrl_card)

        # ---- 摘要卡片
        cards_row = QHBoxLayout()
        cards_row.setSpacing(12)
        self.card_files = StatCard("文件数")
        self.card_dirs = StatCard("目录数")
        self.card_logical = StatCard("逻辑大小", sub="各路径各计一次")
        self.card_unique = StatCard("去重后占用", sub="硬链接只计一次")
        self.card_errors = StatCard("错误数")
        self.card_reparse = StatCard("重解析点跳过")
        for card in (
            self.card_files,
            self.card_dirs,
            self.card_logical,
            self.card_unique,
            self.card_errors,
            self.card_reparse,
        ):
            cards_row.addWidget(card, 1)
        self.body.addLayout(cards_row)

        # ---- 树图卡
        self.tm_card, tm_lay = make_card(16, 8)
        tm_head = QHBoxLayout()
        tm_head.addWidget(make_label("空间分布（面积 = 占用字节）", "sectionTitle"))
        tm_head.addStretch(1)
        self.meta_label = make_label("", "hint")
        tm_head.addWidget(self.meta_label)
        tm_lay.addLayout(tm_head)

        self.crumb_widget = QWidget()
        self.crumb_layout = QHBoxLayout(self.crumb_widget)
        self.crumb_layout.setContentsMargins(0, 0, 0, 0)
        self.crumb_layout.setSpacing(4)
        tm_lay.addWidget(self.crumb_widget)

        self.tm_info = make_label("", "hint")
        tm_lay.addWidget(self.tm_info)

        self.treemap = TreemapWidget()
        self.treemap.setMinimumHeight(380)
        self.treemap.clicked.connect(self._on_treemap_clicked)
        tm_lay.addWidget(self.treemap, 1)
        self.tm_sub = make_label("在树图上点击文件夹可下钻；悬停查看完整路径、大小与占比。", "hint", wrap=True)
        tm_lay.addWidget(self.tm_sub)
        self.body.addWidget(self.tm_card, 1)

        # ---- Top 大文件 + 最大目录
        bottom = QHBoxLayout()
        bottom.setSpacing(16)
        files_card, files_lay = make_card(16, 8)
        fh = QHBoxLayout()
        fh.addWidget(make_label("Top 大文件（前 50）", "sectionTitle"))
        fh.addStretch(1)
        self.top_hint = make_label("", "hint")
        fh.addWidget(self.top_hint)
        files_lay.addLayout(fh)
        self.top_table = make_table(["名称", "大小", "路径", "修改时间"], stretch_cols=(2,))
        self.top_table.setMinimumHeight(250)
        files_lay.addWidget(self.top_table)
        bottom.addWidget(files_card, 3)

        dirs_card, dirs_lay = make_card(16, 8)
        dh = QHBoxLayout()
        dh.addWidget(make_label("最大目录（前 30）", "sectionTitle"))
        dh.addStretch(1)
        self.dir_hint = make_label("", "hint")
        dh.addWidget(self.dir_hint)
        dirs_lay.addLayout(dh)
        self.dir_table = make_table(["目录", "大小"], stretch_cols=(0,))
        self.dir_table.setMinimumHeight(250)
        dirs_lay.addWidget(self.dir_table)
        bottom.addWidget(dirs_card, 2)
        self.body.addLayout(bottom)

        self._rebuild_breadcrumb()
        self._clear_display(message="尚未加载快照。")
        self.scan_status.setText("请选择磁盘或文件夹后点击「开始扫描」。")

    # ------------------------------------------------------------------ 根目录 / 快照列表
    def _populate_roots(self) -> None:
        current = self.root_combo.currentText().strip()
        drives = fixed_drives()
        try:
            snaps = self.store.list_snapshots()
        except Exception:
            snaps = []
        roots: list[str] = list(drives)
        seen = {os.path.normcase(os.path.normpath(r)) for r in roots}
        for snap in snaps:
            rp = str(snap.get("root_path") or "")
            if rp:
                key = os.path.normcase(os.path.normpath(rp))
                if key not in seen:
                    seen.add(key)
                    roots.append(rp)
        self.root_combo.blockSignals(True)
        self.root_combo.clear()
        self.root_combo.addItems(roots)
        if current:
            self.root_combo.setEditText(current)
        elif roots:
            preferred = str(snaps[0].get("root_path") or "") if snaps else ""
            if preferred and os.path.isdir(preferred):
                self.root_combo.setEditText(preferred)
            else:
                self.root_combo.setCurrentIndex(0)
        self.root_combo.blockSignals(False)

    def refresh_snapshots(self, select_id: int | None = None) -> None:
        try:
            snaps = self.store.list_snapshots()
        except Exception as exc:
            self._set_status(f"读取快照列表失败：{exc}", "error")
            return
        prev = self.snap_combo.currentData()
        self.snap_combo.blockSignals(True)
        self.snap_combo.clear()
        for snap in snaps:
            self.snap_combo.addItem(snapshot_display(snap), snap.get("id"))
        target = select_id if select_id is not None else prev
        if target is not None:
            idx = self.snap_combo.findData(target)
            if idx >= 0:
                self.snap_combo.setCurrentIndex(idx)
            elif self.snap_combo.count() > 0:
                self.snap_combo.setCurrentIndex(0)
        self.snap_combo.blockSignals(False)
        has = self.snap_combo.count() > 0
        for w in (self.snap_combo, self.btn_load):
            w.setEnabled(has and not self._scanning)

    def _on_refresh_clicked(self) -> None:
        self._populate_roots()
        self.refresh_snapshots()
        if self.snap_combo.count() == 0:
            self._clear_display(message="还没有快照，请先在上方选择磁盘并点击「开始扫描」。")
            self._set_status("还没有快照。选择磁盘后点击「开始扫描」即可创建第一个快照。", "muted")
        else:
            self._set_status("快照列表已刷新。")

    def _load_selected_snapshot(self) -> None:
        sid = self.snap_combo.currentData()
        if sid is None:
            self._set_status("还没有可加载的快照，请先扫描一个磁盘。", "warning")
            return
        self.load_snapshot(int(sid))

    def _choose_folder(self) -> None:
        start_dir = self.root_combo.currentText().strip()
        if not os.path.isdir(start_dir):
            start_dir = os.path.expanduser("~")
        chosen = QFileDialog.getExistingDirectory(self, "选择要扫描的文件夹（只读）", start_dir)
        if chosen:
            self.root_combo.setEditText(os.path.normpath(chosen))

    # ------------------------------------------------------------------ 显示
    def _set_busy(self, busy: bool) -> None:
        self._scanning = busy
        self.btn_start.setEnabled(not busy)
        self.btn_cancel.setEnabled(busy)
        self.root_combo.setEnabled(not busy)
        self.btn_folder.setEnabled(not busy)
        has_snaps = self.snap_combo.count() > 0
        self.snap_combo.setEnabled(has_snaps and not busy)
        self.btn_load.setEnabled(has_snaps and not busy)
        self.btn_refresh.setEnabled(not busy)

    def _clear_display(self, message: str = "还没有快照，请先在上方选择磁盘并点击「开始扫描」。") -> None:
        self.current_snapshot_id = None
        self.current_rel = ""
        for card in (
            self.card_files,
            self.card_dirs,
            self.card_logical,
            self.card_unique,
            self.card_errors,
            self.card_reparse,
        ):
            card.set_value("—", sub=None)
        self.meta_label.setText("")
        self.treemap.set_root_path("")
        self.treemap.set_data(None)
        self.tm_info.setText(message)
        self._rebuild_breadcrumb()
        fill_table(self.top_table, [])
        fill_table(self.dir_table, [])
        self.top_hint.setText("")
        self.dir_hint.setText("")

    def _apply_summary(self, snap: dict) -> None:
        self.card_files.set_value(fmt_int(snap.get("total_files")))
        self.card_dirs.set_value(fmt_int(snap.get("total_dirs")))
        self.card_logical.set_value(fmt_bytes(snap.get("logical_bytes")))
        self.card_unique.set_value(fmt_bytes(snap.get("unique_bytes")))
        self.card_errors.set_value(fmt_int(snap.get("error_count")))
        self.card_reparse.set_value(fmt_int(snap.get("reparse_skipped")))
        finished = fmt_time(snap.get("finished_at") or snap.get("started_at"))
        self.meta_label.setText(
            f"快照 #{snap.get('id')} · {snap_status_label(snap.get('status'))} · "
            f"{finished} · 引擎 {snap.get('engine') or 'native'}"
        )

    def _rebuild_breadcrumb(self) -> None:
        clear_layout(self.crumb_layout)
        sid = self.current_snapshot_id
        if sid is None:
            self.crumb_layout.addWidget(make_label("尚未加载快照", "hint"))
            self.crumb_layout.addStretch(1)
            return
        root_btn = make_button("根目录", "chipActive" if not self.current_rel else "chip")
        root_btn.clicked.connect(lambda checked=False: self._set_rel(""))
        self.crumb_layout.addWidget(root_btn)
        parts = [p for p in self.current_rel.split("/") if p]
        prefix = ""
        for i, part in enumerate(parts):
            self.crumb_layout.addWidget(make_label("›", "hint"))
            prefix = f"{prefix}/{part}" if prefix else part
            is_last = i == len(parts) - 1
            btn = make_button(truncate(part, 20), "chipActive" if is_last else "chip")
            btn.setToolTip(prefix)
            target = prefix
            btn.clicked.connect(lambda checked=False, t=target: self._set_rel(t))
            self.crumb_layout.addWidget(btn)
        self.crumb_layout.addStretch(1)

    def _set_rel(self, rel: str) -> None:
        if self.current_snapshot_id is None:
            return
        rel = (rel or "").strip("/")
        if rel == self.current_rel:
            return
        try:
            entry = aggregate.get_entry(self.store, self.current_snapshot_id, rel)
        except Exception:
            entry = None
        if entry is None:
            self._set_status(f"当前快照中不存在路径：{rel or '根目录'}", "error")
            return
        self.current_rel = rel
        self._load_treemap()

    def _on_treemap_clicked(self, rel: str) -> None:
        sid = self.current_snapshot_id
        if sid is None:
            return
        rel = (rel or "").strip("/")
        try:
            entry = aggregate.get_entry(self.store, sid, rel)
        except Exception:
            entry = None
        if entry is None:
            return
        if entry.get("is_dir"):
            self._set_rel(rel)
            return
        snap = self.store.get_snapshot(sid) or {}
        abs_path = _abs_from_root(snap.get("root_path"), rel)
        size = entry.get("charge_bytes") or entry.get("logical_bytes") or 0
        self.tm_sub.setText(f"文件：{abs_path} · {fmt_bytes(size)}")

    def _load_treemap(self) -> None:
        sid = self.current_snapshot_id
        self._rebuild_breadcrumb()
        if sid is None:
            self.treemap.set_data(None)
            return
        snap = self.store.get_snapshot(sid) or {}
        self.treemap.set_root_path(str(snap.get("root_path") or ""))
        node: dict | None = None
        try:
            node = aggregate.treemap(self.store, sid, rel_path=self.current_rel, max_depth=3, max_children=30)
        except ValueError as exc:
            if self.current_rel:
                self.current_rel = ""
                self._rebuild_breadcrumb()
                try:
                    node = aggregate.treemap(self.store, sid, rel_path="", max_depth=3, max_children=30)
                except Exception as exc2:
                    node = None
                    self._set_status(f"树图数据加载失败：{exc2}", "error")
            else:
                node = None
                self._set_status(f"树图数据加载失败：{exc}", "error")
        except Exception as exc:
            node = None
            self._set_status(f"树图数据加载失败：{exc}", "error")
        self.treemap.set_data(node)
        if node is not None:
            rel = self.current_rel or "根目录"
            self.tm_info.setText(f"当前：{rel} · {fmt_bytes(node.get('bytes'))}")
        else:
            self.tm_info.setText("")
        self.tm_sub.setText("在树图上点击文件夹可下钻；悬停查看完整路径、大小与占比。")

    def _load_tables(self) -> None:
        sid = self.current_snapshot_id
        if sid is None:
            fill_table(self.top_table, [])
            fill_table(self.dir_table, [])
            return
        snap = self.store.get_snapshot(sid) or {}
        root_path = str(snap.get("root_path") or "")
        try:
            files = aggregate.top_files(self.store, sid, limit=50)
        except Exception as exc:
            files = []
            self._set_status(f"Top 大文件读取失败：{exc}", "error")
        rows = []
        for f in files:
            rel = str(f.get("rel_path") or "")
            abs_path = _abs_from_root(root_path, rel)
            name = str(f.get("name") or os.path.basename(rel) or rel)
            charge = f.get("charge_bytes")
            logical = f.get("logical_bytes")
            if charge is not None and int(charge) > 0:
                size_text = fmt_bytes(charge)
                size_tip = f"计入大小 {fmt_bytes(charge)} · 逻辑大小 {fmt_bytes(logical)}"
            else:
                size_text = fmt_bytes(logical)
                size_tip = f"逻辑大小 {fmt_bytes(logical)}（硬链接副本，计入量为 0）"
            rows.append(
                [
                    make_item(name, tip=abs_path),
                    make_item(size_text, tip=size_tip, align=Qt.AlignRight | Qt.AlignVCenter, bold=True),
                    make_item(rel, tip=abs_path),
                    make_item(fmt_mtime_ns(f.get("mtime_ns")), align=Qt.AlignCenter),
                ]
            )
        fill_table(self.top_table, rows)
        self.top_hint.setText(f"{len(rows)} 个文件" if rows else "无文件")

        try:
            dirs = aggregate.largest_dirs(self.store, sid, limit=30)
        except Exception as exc:
            dirs = []
            self._set_status(f"最大目录读取失败：{exc}", "error")
        dir_rows = []
        for d in dirs:
            rel = str(d.get("rel_path") or "")
            abs_path = _abs_from_root(root_path, rel)
            dir_rows.append(
                [
                    make_item(rel, tip=abs_path),
                    make_item(fmt_bytes(d.get("charge_bytes")), align=Qt.AlignRight | Qt.AlignVCenter, bold=True),
                ]
            )
        fill_table(self.dir_table, dir_rows)
        self.dir_hint.setText(f"{len(dir_rows)} 个目录" if dir_rows else "无子目录")

    # ------------------------------------------------------------------ 加载与刷新
    def refresh(self) -> None:
        if self._shutting_down:
            return
        self._populate_roots()
        self.refresh_snapshots()
        if self._scanning:
            return
        has_snaps = self.snap_combo.count() > 0
        if self.current_snapshot_id is None:
            if has_snaps:
                self.load_snapshot(self.snap_combo.currentData())
            else:
                self._clear_display(message="还没有快照，请先在上方选择磁盘并点击「开始扫描」。")
                self._set_status("还没有快照。选择扫描目标后点击「开始扫描」。", "muted")
            return
        if self.store.get_snapshot(self.current_snapshot_id) is None:
            self.current_snapshot_id = None
            if has_snaps:
                self.load_snapshot(self.snap_combo.currentData())
            else:
                self._clear_display(message="快照已被删除，请重新扫描或选择其它快照。")
                self._set_status("当前快照已不存在。", "warning")

    def load_snapshot(self, sid: Any = None, *, status_msg: str | None = None, error: bool = False) -> None:
        if sid is None:
            sid = self.snap_combo.currentData()
        if sid is None:
            self._clear_display(message="还没有快照，请先扫描一个磁盘。")
            self._set_status("还没有可加载的快照。", "warning")
            return
        try:
            sid_int = int(sid)
        except (TypeError, ValueError):
            self._set_status("无效的快照编号。", "error")
            return
        snap = self.store.get_snapshot(sid_int)
        if snap is None:
            self._set_status(f"快照 #{sid_int} 不存在（可能已被删除）。", "error")
            self.refresh_snapshots()
            if self.snap_combo.count() > 0:
                self.load_snapshot(self.snap_combo.currentData())
            else:
                self._clear_display(message="当前没有可用快照，请重新扫描。")
            return
        self.current_snapshot_id = sid_int
        self.current_rel = ""
        idx = self.snap_combo.findData(sid_int)
        if idx >= 0:
            self.snap_combo.blockSignals(True)
            self.snap_combo.setCurrentIndex(idx)
            self.snap_combo.blockSignals(False)
        self._apply_summary(snap)
        self._load_treemap()
        self._load_tables()
        if status_msg is not None:
            self._set_status(status_msg, "warning" if error else "success")
        else:
            self._set_status(
                f"已加载快照 #{sid_int}（{snap.get('root_path', '')} · {snap_status_label(snap.get('status'))}）。",
                "muted",
            )

    # ------------------------------------------------------------------ 扫描
    def start_scan(self, root: str | None = None) -> None:
        if self._scanning:
            self._set_status("已有扫描正在进行中，请等待完成或先点击「取消」。", "warning")
            return
        if root is not None:
            self.root_combo.setEditText(str(root))
        root_text = self.root_combo.currentText().strip().strip('"')
        if not root_text:
            self._set_status("请先选择或输入要扫描的磁盘 / 文件夹。", "error")
            return
        if len(root_text) == 2 and root_text[1] == ":" and root_text[0].isalpha():
            root_text = root_text + "\\"
        try:
            root_path = os.path.abspath(root_text)
        except Exception as exc:
            self._set_status(f"无效路径：{exc}", "error")
            return
        if not os.path.isdir(root_path):
            self._set_status(f"路径不存在或不是文件夹：{root_text}", "error")
            return
        self._set_busy(True)
        self.progress.setRange(0, 0)
        self._set_status(f"正在扫描 {root_path} …（只读；不会改动任何文件或目录）", "muted")
        worker = ScanWorker(self.db_path, root_path)
        self._scan_worker = worker
        self._launch_worker(
            worker,
            on_done=self._on_scan_done,
            on_failed=self._on_scan_failed,
            on_progress=self._on_scan_progress,
        )

    def _cancel_scan(self) -> None:
        worker = self._scan_worker
        if worker is None or not self._scanning:
            return
        worker.cancel()
        self.btn_cancel.setEnabled(False)
        self._set_status("正在取消扫描…（等待当前批次落盘，已扫描的部分会保留为快照）", "warning")

    def _finish_scan_ui(self) -> None:
        self._set_busy(False)
        self._scan_worker = None

    def _on_scan_progress(self, payload: Any) -> None:
        if self._shutting_down or not isinstance(payload, dict):
            return
        files = fmt_int(payload.get("files"))
        dirs = fmt_int(payload.get("dirs"))
        byt = fmt_bytes(payload.get("bytes"))
        cur = shorten_middle(str(payload.get("current_path") or ""), 60)
        self._set_status(f"正在扫描… 已发现 {files} 个文件 · {dirs} 个目录 · 已计入 {byt} · 当前：{cur}", "muted")

    def _on_scan_done(self, result: Any) -> None:
        if self._shutting_down:
            return
        self._finish_scan_ui()
        status = str(getattr(result, "status", "complete") or "complete")
        snapshot_id = int(getattr(result, "snapshot_id", 0) or 0)
        files = int(getattr(result, "files", 0) or 0)
        dirs = int(getattr(result, "dirs", 0) or 0)
        logical = getattr(result, "logical_bytes", 0)
        unique = getattr(result, "unique_bytes", 0)
        errors = int(getattr(result, "errors", 0) or 0)
        duration = float(getattr(result, "duration_s", 0.0) or 0.0)
        if status == "cancelled":
            msg = (
                f"扫描已取消（已保存部分结果：快照 #{snapshot_id} · {fmt_int(files)} 个文件 · "
                f"去重后占用 {fmt_bytes(unique)}）。"
            )
            kind = "warning"
        elif status == "failed":
            msg = f"扫描失败（快照 #{snapshot_id}）。"
            kind = "error"
        else:
            msg = (
                f"扫描完成：快照 #{snapshot_id} · {fmt_int(files)} 个文件 · {fmt_int(dirs)} 个目录 · "
                f"逻辑大小 {fmt_bytes(logical)} · 去重后占用 {fmt_bytes(unique)} · "
                f"错误 {fmt_int(errors)} · 用时 {duration:.2f} 秒。"
            )
            kind = "success"
        self.progress.setRange(0, 100)
        self.progress.setValue(100 if status != "failed" else 0)
        self._populate_roots()
        self.refresh_snapshots(select_id=snapshot_id or None)
        if snapshot_id and self.store.get_snapshot(snapshot_id) is not None:
            if self.current_snapshot_id is not None and self.current_snapshot_id != snapshot_id:
                self.current_rel = ""
            self.load_snapshot(snapshot_id, status_msg=msg, error=(kind != "success"))
        else:
            self._set_status(msg, kind)
        self.mw.set_status(msg)
        # 扫描结束后同步总览（可用空间 / 最近快照摘要随之更新）
        try:
            self.mw.refresh_page("overview")
        except Exception:
            pass

    def _on_scan_failed(self, message: str) -> None:
        if self._shutting_down:
            return
        self._finish_scan_ui()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        text = f"扫描失败：{message}"
        self._set_status(text, "error")
        self.refresh_snapshots()
        self.mw.set_status(text)


# --------------------------------------------------------------------------- 3) 重复文件
class DuplicatesPage(BasePage):
    page_key = "duplicates"
    page_title = "重复文件"
    page_subtitle = "调用 Czkawka 引擎按内容哈希查找重复文件；只读查重，不会自动删除任何文件。"

    def __init__(self, main_window: "Any"):
        super().__init__(main_window)
        self.current_run: DupRun | None = None
        self.current_groups: list[Any] = []
        self._history_runs: list[dict] = []
        self._busy = False
        self._dup_worker: DupesWorker | None = None

        # ---- 控制卡
        ctrl_card, ctrl_lay = make_card(16, 10)
        row1 = QHBoxLayout()
        row1.setSpacing(8)
        row1.addWidget(make_label("查重范围：", "muted"))
        self.roots_edit = QLineEdit()
        self.roots_edit.setPlaceholderText("多个目录用英文逗号分隔，例如 E:\\Downloads, E:\\Pictures")
        self.roots_edit.setClearButtonEnabled(True)
        row1.addWidget(self.roots_edit, 1)
        ctrl_lay.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        row2.addWidget(make_label("最小文件大小：", "muted"))
        self.min_mb = QDoubleSpinBox()
        self.min_mb.setRange(0.01, 102400.0)
        self.min_mb.setDecimals(2)
        self.min_mb.setSingleStep(0.5)
        self.min_mb.setValue(1.0)
        self.min_mb.setSuffix(" MB")
        self.min_mb.setFixedWidth(130)
        row2.addWidget(self.min_mb)
        self.btn_run = make_button("开始查重", "primary")
        self.btn_run.clicked.connect(self._start_dupes)
        row2.addWidget(self.btn_run)
        self.btn_cancel = make_button("取消", enabled=False)
        self.btn_cancel.clicked.connect(self._cancel_dupes)
        row2.addWidget(self.btn_cancel)
        row2.addStretch(1)
        self.engine_hint = make_label("引擎：Czkawka（只读查重，不删除任何文件）", "hint")
        row2.addWidget(self.engine_hint)
        ctrl_lay.addLayout(row2)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        ctrl_lay.addWidget(self.progress)
        self.status_label = make_label("", "muted", wrap=True)
        self.status_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        ctrl_lay.addWidget(self.status_label)
        self.body.addWidget(ctrl_card)

        # ---- 结果：重复组 + 组内文件
        self.result_card, res_lay = make_card(16, 10)
        rh = QHBoxLayout()
        rh.addWidget(make_label("查重结果", "sectionTitle"))
        rh.addStretch(1)
        self.summary_label = make_label("还没有查重结果", "muted")
        rh.addWidget(self.summary_label)
        res_lay.addLayout(rh)

        result_row = QHBoxLayout()
        result_row.setSpacing(16)
        self.groups_table = make_table(["大小", "份数", "可释放", "保留建议", "校验码"], stretch_cols=(3,))
        self.groups_table.setMinimumHeight(240)
        self.groups_table.itemSelectionChanged.connect(self._on_group_selected)
        result_row.addWidget(self.groups_table, 3)

        right = QVBoxLayout()
        right.setSpacing(8)
        self.files_table = make_table(["路径", "大小", "说明"], stretch_cols=(0,))
        self.files_table.setMinimumHeight(200)
        right.addWidget(self.files_table, 1)
        fbtn = QHBoxLayout()
        fbtn.addStretch(1)
        self.btn_add = make_button("加入清理候选", "primary", enabled=False)
        self.btn_add.clicked.connect(self._add_candidates)
        fbtn.addWidget(self.btn_add)
        right.addLayout(fbtn)
        result_row.addLayout(right, 2)
        res_lay.addLayout(result_row)
        self.body.addWidget(self.result_card)

        # ---- 历史记录
        hist_card, hist_lay = make_card(16, 10)
        hh = QHBoxLayout()
        hh.addWidget(make_label("历史查重记录", "sectionTitle"))
        hh.addStretch(1)
        self.btn_load_run = make_button("加载所选记录", enabled=False)
        self.btn_load_run.clicked.connect(self._load_selected_history)
        hh.addWidget(self.btn_load_run)
        self.btn_hist_refresh = make_button("刷新")
        self.btn_hist_refresh.clicked.connect(self.refresh)
        hh.addWidget(self.btn_hist_refresh)
        hist_lay.addLayout(hh)
        self.history_table = make_table(["时间", "范围", "组数", "可释放", "记录 ID"], stretch_cols=(1,))
        self.history_table.setMinimumHeight(140)
        self.history_table.itemSelectionChanged.connect(self._update_history_buttons)
        self.history_table.doubleClicked.connect(lambda _idx: self._load_selected_history())
        hist_lay.addWidget(self.history_table)
        self.body.addWidget(hist_card)
        self.body.addStretch(1)

        self._update_add_button()

    # ------------------------------------------------------------------ 工具
    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.btn_run.setEnabled(not busy)
        self.btn_cancel.setEnabled(busy)
        self.roots_edit.setEnabled(not busy)
        self.min_mb.setEnabled(not busy)
        self.btn_hist_refresh.setEnabled(not busy)
        self._update_history_buttons()
        self._update_add_button()

    @staticmethod
    def _split_roots(text: str) -> list[str]:
        parts = re.split(r"[,，;；\n]+", text or "")
        out: list[str] = []
        for p in parts:
            p = p.strip().strip('"').strip("'").strip()
            if p:
                out.append(p)
        return out

    @staticmethod
    def _scope_text(scope: Any) -> str:
        if isinstance(scope, (list, tuple)):
            return ", ".join(str(s) for s in scope) if scope else "—"
        if isinstance(scope, str):
            text = scope.strip()
            if text.startswith("[") and text.endswith("]"):
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, list):
                        return ", ".join(str(s) for s in parsed) if parsed else "—"
                except (ValueError, TypeError):
                    pass
            return text or "—"
        return str(scope) if scope else "—"

    def _update_history_buttons(self) -> None:
        row = self.history_table.currentRow()
        has = (not self._busy) and 0 <= row < len(self._history_runs)
        self.btn_load_run.setEnabled(has)

    def _update_add_button(self) -> None:
        run = self.current_run
        can = False
        if run is not None and not self._busy:
            can = any(len(g.files) > 1 and int(g.reclaimable_bytes or 0) > 0 for g in run.groups)
        self.btn_add.setEnabled(can)

    # ------------------------------------------------------------------ 历史
    def _load_history(self) -> None:
        try:
            runs = self.store.list_duplicate_runs()
        except Exception as exc:
            self._set_status(f"读取历史查重记录失败：{exc}", "error")
            runs = []
        self._history_runs = list(runs)
        rows = []
        for info in self._history_runs:
            run_id = str(info.get("run_id") or "")
            scope_text = self._scope_text(info.get("scope"))
            rows.append(
                [
                    make_item(fmt_time(info.get("created_at")), tip=str(info.get("created_at") or "")),
                    make_item(truncate(scope_text, 60), tip=scope_text),
                    make_item(f"{fmt_int(info.get('groups'))} 组", align=Qt.AlignRight | Qt.AlignVCenter),
                    make_item(fmt_bytes(info.get("total_reclaimable")), align=Qt.AlignRight | Qt.AlignVCenter, bold=True),
                    make_item(run_id[:12] + ("…" if len(run_id) > 12 else ""), tip=run_id),
                ]
            )
        prev_row = self.history_table.currentRow()
        self.history_table.blockSignals(True)
        fill_table(self.history_table, rows)
        self.history_table.blockSignals(False)
        if rows:
            target = prev_row if 0 <= prev_row < len(rows) else 0
            self.history_table.selectRow(target)
        self._update_history_buttons()

    def _load_selected_history(self) -> None:
        row = self.history_table.currentRow()
        if not (0 <= row < len(self._history_runs)):
            self._set_status("请先在历史记录中选择一条查重记录。", "warning")
            return
        run_id = str(self._history_runs[row].get("run_id") or "")
        try:
            run = dup_run_from_store(self.store, run_id)
        except Exception as exc:
            self._set_status(f"加载历史查重记录失败：{exc}", "error")
            return
        self._show_run(run, history=True)
        self._set_status(
            f"已加载历史查重记录：{len(run.groups)} 组 · 可释放 {fmt_bytes(run.total_reclaimable)} · "
            f"时间 {fmt_time(run.created_at)}。",
            "muted",
        )

    # ------------------------------------------------------------------ 显示
    @staticmethod
    def _keeper(files: list[Any]) -> Any:
        return sorted(files, key=lambda f: (f.mtime_ns or 0, len(f.path), f.path))[0]

    def _show_run(self, run: DupRun, *, history: bool = False) -> None:
        self.current_run = run
        groups = sorted(list(run.groups), key=lambda g: (-int(g.reclaimable_bytes or 0), -int(g.size_bytes or 0), str(g.digest)))
        self.current_groups = groups
        rows = []
        for g in groups:
            files = list(g.files)
            n = len(files)
            keeper = self._keeper(files) if files else None
            keeper_path = keeper.path if keeper is not None else "—"
            digest = str(g.digest or "")
            reclaimable = int(g.reclaimable_bytes or 0)
            rows.append(
                [
                    make_item(fmt_bytes(g.size_bytes), align=Qt.AlignRight | Qt.AlignVCenter, bold=True),
                    make_item(f"{n} 份", align=Qt.AlignCenter),
                    make_item(
                        fmt_bytes(reclaimable),
                        align=Qt.AlignRight | Qt.AlignVCenter,
                        color=(COLORS["accent"] if reclaimable > 0 else COLORS["text_muted"]),
                        bold=(reclaimable > 0),
                    ),
                    make_item(
                        shorten_middle(keeper_path, 44),
                        tip=keeper_path,
                    ),
                    make_item(
                        (digest[:12] + "…") if len(digest) > 12 else (digest or "—"),
                        tip=digest or "无校验码",
                    ),
                ]
            )
        self.groups_table.blockSignals(True)
        fill_table(self.groups_table, rows)
        self.groups_table.blockSignals(False)
        total = sum(int(g.reclaimable_bytes or 0) for g in groups)
        tag = "历史记录" if history else "本次结果"
        self.summary_label.setText(
            f"{tag} · {fmt_time(run.created_at)} · 范围：{truncate(self._scope_text(run.scope), 50)} · "
            f"共 {len(groups)} 组 · 总可释放 {fmt_bytes(total)}"
        )
        if rows:
            self.groups_table.selectRow(0)
            self._on_group_selected()
        else:
            fill_table(self.files_table, [])
            self._set_status("查重结果为空：没有发现内容相同的重复文件。", "muted")
        self._update_add_button()

    def _on_group_selected(self) -> None:
        row = self.groups_table.currentRow()
        if not (0 <= row < len(self.current_groups)):
            fill_table(self.files_table, [])
            return
        group = self.current_groups[row]
        files = list(group.files)
        keeper = self._keeper(files) if files else None
        keeper_path = keeper.path if keeper is not None else None
        rows = []
        for f in files:
            is_keeper = f.path == keeper_path
            rows.append(
                [
                    make_item(f.path, tip=f.path),
                    make_item(fmt_bytes(f.size), align=Qt.AlignRight | Qt.AlignVCenter),
                    make_item(
                        "建议保留（最早修改 / 最短路径）" if is_keeper else "重复副本（可清理）",
                        color=("#15803D" if is_keeper else COLORS["accent"]),
                    ),
                ]
            )
        fill_table(self.files_table, rows)

    # ------------------------------------------------------------------ 操作
    def _start_dupes(self) -> None:
        if self._busy:
            return
        roots_raw = self._split_roots(self.roots_edit.text())
        if not roots_raw:
            self._set_status("请输入要查重的目录（多个目录用英文逗号分隔）。", "error")
            return
        bad = [r for r in roots_raw if not os.path.isdir(r)]
        if bad:
            msg = "以下路径不存在或不是文件夹：\n" + "\n".join(bad)
            self._set_status("路径无效：" + "；".join(bad), "error")
            _warn(self, "路径无效", msg)
            return
        roots = [os.path.normpath(os.path.abspath(r)) for r in roots_raw]
        min_bytes = max(1, int(round(float(self.min_mb.value()) * 1024 * 1024)))
        self._set_busy(True)
        self.progress.setRange(0, 0)
        self._set_status(
            f"正在查重 {len(roots)} 个目录（最小 {self.min_mb.value():.2f} MB）… "
            "Czkawka 只读扫描，大目录可能需要一些时间。",
            "muted",
        )
        worker = DupesWorker(self.db_path, roots, min_bytes)
        self._dup_worker = worker
        self._launch_worker(
            worker,
            on_done=self._on_dupes_done,
            on_failed=self._on_dupes_failed,
            on_progress=self._on_dupes_progress,
            on_cancelled=self._on_dupes_cancelled,
        )

    def _cancel_dupes(self) -> None:
        worker = self._dup_worker
        if worker is None or not self._busy:
            return
        worker.cancel()
        self.btn_cancel.setEnabled(False)
        self._set_status("正在取消查重…（将终止 Czkawka 子进程）", "warning")

    def _finish_dupes_ui(self) -> None:
        self._dup_worker = None
        self._set_busy(False)

    def _on_dupes_progress(self, payload: Any) -> None:
        if self._shutting_down:
            return
        text = truncate(str(payload), 140)
        self._set_status(f"正在查重… {text}", "muted")

    def _on_dupes_done(self, run: Any) -> None:
        if self._shutting_down:
            return
        self._finish_dupes_ui()
        self.progress.setRange(0, 100)
        self.progress.setValue(100)
        if not isinstance(run, DupRun):
            self._set_status("查重返回了无法识别的结果。", "error")
            return
        self._show_run(run, history=False)
        self._load_history()
        total = int(run.total_reclaimable or 0)
        if run.groups:
            msg = (
                f"查重完成：共 {len(run.groups)} 组重复文件，可释放 {fmt_bytes(total)}。"
                "结果已保存到历史记录；点击「加入清理候选」可送到清理中心。"
            )
            kind = "success"
        else:
            msg = "查重完成：没有发现内容相同的重复文件。"
            kind = "muted"
        self._set_status(msg, kind)
        self.mw.set_status(msg)

    def _on_dupes_failed(self, message: str) -> None:
        if self._shutting_down:
            return
        self._finish_dupes_ui()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        text = f"查重失败：{message}"
        self._set_status(text, "error")
        self.mw.set_status(text)

    def _on_dupes_cancelled(self) -> None:
        if self._shutting_down:
            return
        self._finish_dupes_ui()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self._set_status("查重已取消（引擎子进程已终止，没有保存本次结果）。", "warning")

    def _add_candidates(self) -> None:
        run = self.current_run
        if run is None:
            _info(self, "提示", "请先运行查重或加载一条历史查重记录。")
            return
        try:
            from ..decide.candidates import candidates_from_dup_run

            cands = candidates_from_dup_run(run)
        except Exception as exc:
            _warn(self, "加入候选失败", f"无法根据该查重记录生成清理候选：{exc}")
            return
        if not cands:
            _info(self, "提示", "该查重记录没有可加入清理中心的重复候选（可释放量为 0 或没有可移除的副本）。")
            return
        added, existed = self.mw.add_extra_candidates(cands)
        text = f"已加入 {added} 项，去清理中心查看。"
        if existed:
            text += f"\n（另有 {existed} 项此前已在清理候选中，未重复添加。）"
        self._set_status(text.replace("\n", " "), "success")
        _info(self, "已加入清理候选", text.replace("去清理中心查看", "去「清理中心」查看"))

    # ------------------------------------------------------------------ 钩子
    def refresh(self) -> None:
        if self._shutting_down:
            return
        if not self.roots_edit.text().strip():
            try:
                snaps = self.store.list_snapshots()
            except Exception:
                snaps = []
            if snaps:
                self.roots_edit.setText(str(snaps[0].get("root_path") or ""))
            elif self.roots_edit.placeholderText() == "":
                self.roots_edit.setPlaceholderText("多个目录用英文逗号分隔，例如 E:\\Downloads, E:\\Pictures")
        self._load_history()
        if self.current_run is None and not self._history_runs and not self._busy:
            self._set_status("还没有查重记录。填写查重范围与最小文件大小后点击「开始查重」。", "muted")
        elif self.current_run is None and not self._busy and not self.status_label.text():
            self._set_status("可点击「开始查重」，或从下方历史记录中选择一条并「加载所选记录」。", "muted")


# --------------------------------------------------------------------------- 4) 软件资源
class SoftwarePage(BasePage):
    page_key = "software"
    page_title = "软件资源"
    page_subtitle = "按内置与用户规则匹配快照中的软件缓存 / 数据目录，按软件汇总占用并列出资源明细。"

    def __init__(self, main_window: "Any"):
        super().__init__(main_window)
        self._summary: list[dict] = []
        self._claims: list[Any] = []
        self._analyzed_sid: int | None = None

        ctrl_card, ctrl_lay = make_card(16, 10)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(make_label("快照：", "muted"))
        self.snap_combo = QComboBox()
        self.snap_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.snap_combo.setMinimumWidth(260)
        self.snap_combo.currentIndexChanged.connect(self._on_snap_changed)
        row.addWidget(self.snap_combo, 1)
        self.btn_analyze = make_button("分析", "primary")
        self.btn_analyze.clicked.connect(self._analyze)
        row.addWidget(self.btn_analyze)
        self.btn_refresh = make_button("刷新列表")
        self.btn_refresh.clicked.connect(self._on_refresh_clicked)
        row.addWidget(self.btn_refresh)
        ctrl_lay.addLayout(row)
        self.status_label = make_label("", "muted", wrap=True)
        self.status_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        ctrl_lay.addWidget(self.status_label)
        self.body.addWidget(ctrl_card)

        self.sw_card, sw_lay = make_card(16, 10)
        swh = QHBoxLayout()
        swh.addWidget(make_label("软件资源汇总", "sectionTitle"))
        swh.addStretch(1)
        self.summary_label = make_label("尚未分析", "hint")
        swh.addWidget(self.summary_label)
        sw_lay.addLayout(swh)
        self.software_table = make_table(["软件", "占用", "资源数"], stretch_cols=(0,))
        self.software_table.setMinimumHeight(180)
        self.software_table.itemSelectionChanged.connect(self._on_software_selected)
        sw_lay.addWidget(self.software_table)
        self.unattributed_label = make_label("", "muted", wrap=True)
        self.unattributed_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        sw_lay.addWidget(self.unattributed_label)
        self.body.addWidget(self.sw_card)

        detail_card, detail_lay = make_card(16, 10)
        dh = QHBoxLayout()
        dh.addWidget(make_label("资源明细", "sectionTitle"))
        dh.addStretch(1)
        self.detail_title = make_label("选择上方软件查看明细", "hint")
        dh.addWidget(self.detail_title)
        detail_lay.addLayout(dh)
        self.detail_table = make_table(
            ["规则", "资源类型", "大小", "文件数", "风险", "置信度", "路径"],
            stretch_cols=(1, 6),
        )
        self.detail_table.setMinimumHeight(240)
        detail_lay.addWidget(self.detail_table)
        self.body.addWidget(detail_card)
        self.body.addStretch(1)

    # ------------------------------------------------------------------ 快照列表
    def refresh_snapshots(self) -> None:
        try:
            snaps = self.store.list_snapshots()
        except Exception as exc:
            self._set_status(f"读取快照列表失败：{exc}", "error")
            snaps = []
        prev = self.snap_combo.currentData()
        self.snap_combo.blockSignals(True)
        self.snap_combo.clear()
        for snap in snaps:
            self.snap_combo.addItem(snapshot_display(snap), snap.get("id"))
        if prev is not None:
            idx = self.snap_combo.findData(prev)
            if idx >= 0:
                self.snap_combo.setCurrentIndex(idx)
        self.snap_combo.blockSignals(False)
        has = self.snap_combo.count() > 0
        self.snap_combo.setEnabled(has)
        self.btn_analyze.setEnabled(has)
        if not has:
            self._clear_results()
            self.summary_label.setText("尚未分析")
            self._set_status("还没有快照，请先到「空间分析」扫描一个磁盘。", "warning")
        elif self._analyzed_sid is not None:
            cur = self.snap_combo.currentData()
            if cur != self._analyzed_sid:
                self._clear_results()
                self.summary_label.setText("尚未分析")
                self._set_status("快照已切换，点击「分析」更新软件资源汇总。", "muted")
        elif not self.status_label.text():
            self._set_status("选择快照后点击「分析」，匹配内置与用户规则并汇总软件资源占用。", "muted")

    def _on_refresh_clicked(self) -> None:
        self.refresh_snapshots()
        if self.snap_combo.count() > 0:
            self._set_status("快照列表已刷新。点击「分析」更新结果。", "muted")

    def _on_snap_changed(self, _index: int) -> None:
        if self.snap_combo.currentData() != self._analyzed_sid and self._analyzed_sid is not None:
            self._clear_results()
            self.summary_label.setText("尚未分析")
            self._set_status("快照已切换，点击「分析」更新软件资源汇总。", "muted")

    def _clear_results(self) -> None:
        self._summary = []
        self._claims = []
        self._analyzed_sid = None
        fill_table(self.software_table, [])
        fill_table(self.detail_table, [])
        self.detail_title.setText("选择上方软件查看明细")
        self.unattributed_label.setText("")

    # ------------------------------------------------------------------ 分析
    def _analyze(self) -> None:
        sid_raw = self.snap_combo.currentData()
        if sid_raw is None:
            self._set_status("还没有快照，请先到「空间分析」扫描一个磁盘。", "warning")
            return
        try:
            sid = int(sid_raw)
        except (TypeError, ValueError):
            self._set_status("无效的快照编号。", "error")
            return
        snap = self.store.get_snapshot(sid)
        if snap is None:
            self._set_status(f"快照 #{sid} 不存在（可能已被删除），请刷新列表。", "error")
            self.refresh_snapshots()
            return
        self._set_status(f"正在分析快照 #{sid} …", "muted")
        try:
            from ..kb.loader import load_active_rules
            from ..kb.matcher import match_rules, software_summary

            rules = load_active_rules(paths.app_data_dir())
            rules_by_id = {r.id: r for r in rules}
            claims = match_rules(self.store, sid, rules)
            summary = software_summary(claims, rules_by_id)
        except Exception as exc:
            self._set_status(f"分析失败：{exc}", "error")
            _warn(self, "分析失败", f"软件资源分析未能完成：\n{exc}")
            return
        self._analyzed_sid = sid
        self._claims = list(claims)
        self._summary = list(summary)

        rows = []
        for sw in self._summary:
            name = str(sw.get("software_name") or sw.get("software_id") or "（未知软件）")
            resources = sw.get("resources") or []
            rows.append(
                [
                    make_item(name, tip=f"软件标识：{sw.get('software_id', '')}"),
                    make_item(fmt_bytes(sw.get("total_bytes")), align=Qt.AlignRight | Qt.AlignVCenter, bold=True),
                    make_item(f"{len(resources)} 项", align=Qt.AlignCenter),
                ]
            )
        self.software_table.blockSignals(True)
        fill_table(self.software_table, rows)
        self.software_table.blockSignals(False)
        claimed = sum(int(getattr(c, "bytes", 0) or 0) for c in claims)
        unique_bytes = int(snap.get("unique_bytes") or 0)
        unattributed = unique_bytes - claimed
        self.summary_label.setText(
            f"快照 #{sid} · 识别 {len(self._summary)} 个软件 · {len(claims)} 条规则命中"
        )
        un_color = COLORS["text_secondary"]
        self.unattributed_label.setText(
            f"未归属空间：{fmt_bytes(unattributed)}"
            f"（快照去重后占用 {fmt_bytes(unique_bytes)} − 规则命中合计 {fmt_bytes(claimed)}）\n"
            "未归属部分可能是个人文件、系统文件或尚未被规则覆盖的软件数据；不代表可以清理。"
        )
        self.unattributed_label.setStyleSheet(f"color: {un_color};")
        if rows:
            self.software_table.selectRow(0)
            self._on_software_selected()
            msg = f"分析完成：{len(self._summary)} 个软件 · {len(claims)} 条命中 · 已归属 {fmt_bytes(claimed)} · 未归属 {fmt_bytes(unattributed)}。"
            kind = "success"
        else:
            fill_table(self.detail_table, [])
            self.detail_title.setText("没有规则命中")
            msg = f"分析完成：快照 #{sid} 没有规则命中（未归属空间 {fmt_bytes(unattributed)}）。可在「知识库」查看或导入规则。"
            kind = "muted"
        self._set_status(msg, kind)

    def _on_software_selected(self) -> None:
        row = self.software_table.currentRow()
        if not (0 <= row < len(self._summary)):
            fill_table(self.detail_table, [])
            self.detail_title.setText("选择上方软件查看明细")
            return
        sw = self._summary[row]
        resources = list(sw.get("resources") or [])
        self.detail_title.setText(
            f"{sw.get('software_name', '')} · {len(resources)} 项资源 · {fmt_bytes(sw.get('total_bytes'))}"
        )
        rows = []
        for r in resources:
            rule_id = str(r.get("rule_id") or "")
            title = str(r.get("title") or rule_id)
            rel = str(r.get("root_rel_path") or "")
            tip_rule = f"{rule_id} · {title}" if rule_id else title
            conf = str(r.get("confidence") or "")
            conf_color = {"high": "#15803D", "medium": "#B45309", "low": COLORS["text_secondary"]}.get(
                conf, COLORS["text_secondary"]
            )
            rows.append(
                [
                    make_item(title, tip=tip_rule),
                    make_item(str(r.get("resource_type") or "—"), tip=tip_rule),
                    make_item(fmt_bytes(r.get("bytes")), align=Qt.AlignRight | Qt.AlignVCenter, bold=True),
                    make_item(fmt_int(r.get("file_count")), align=Qt.AlignRight | Qt.AlignVCenter),
                    risk_item(r.get("risk")),
                    make_item(confidence_label(conf), align=Qt.AlignCenter, color=conf_color),
                    make_item(rel or "（快照根目录）", tip=rel or "shows the snapshot root"),
                ]
            )
        fill_table(self.detail_table, rows)

    # ------------------------------------------------------------------ 钩子
    def refresh(self) -> None:
        if self._shutting_down:
            return
        self.refresh_snapshots()
        # 同一快照仍被选中时保留上一次分析结果；refresh_snapshots 只在切换 / 无快照时清空。


# --------------------------------------------------------------------------- 5) 变化追踪
class HistoryPage(BasePage):
    page_key = "history"
    page_title = "变化追踪"
    page_subtitle = "对比同一磁盘的两次快照：净变化、目录 / 文件增长、新增与删除，回答“磁盘为什么一直在变小”。"

    def __init__(self, main_window: "Any"):
        super().__init__(main_window)
        self._snaps_all: list[dict] = []
        self._volumes: list[tuple[tuple[str, str], list[dict]]] = []
        self._history_snaps: list[dict] = []
        self._diff_result: dict | None = None
        self._updating = False

        # ---- 控制卡
        ctrl_card, ctrl_lay = make_card(16, 10)
        row1 = QHBoxLayout()
        row1.setSpacing(8)
        row1.addWidget(make_label("磁盘卷：", "muted"))
        self.vol_combo = QComboBox()
        self.vol_combo.setMinimumWidth(150)
        self.vol_combo.currentIndexChanged.connect(self._on_volume_changed)
        row1.addWidget(self.vol_combo, 1)
        row1.addWidget(make_label("之前（A）：", "muted"))
        self.a_combo = QComboBox()
        self.a_combo.setMinimumWidth(180)
        row1.addWidget(self.a_combo, 2)
        row1.addWidget(make_label("现在（B）：", "muted"))
        self.b_combo = QComboBox()
        self.b_combo.setMinimumWidth(180)
        row1.addWidget(self.b_combo, 2)
        self.btn_compare = make_button("对比", "primary")
        self.btn_compare.clicked.connect(self._compare)
        row1.addWidget(self.btn_compare)
        ctrl_lay.addLayout(row1)
        self.status_label = make_label("", "muted", wrap=True)
        self.status_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        ctrl_lay.addWidget(self.status_label)
        self.body.addWidget(ctrl_card)

        # ---- 快照历史
        hist_card, hist_lay = make_card(16, 10)
        hh = QHBoxLayout()
        hh.addWidget(make_label("快照历史", "sectionTitle"))
        hh.addStretch(1)
        self.history_hint = make_label("", "hint")
        hh.addWidget(self.history_hint)
        self.btn_delete = make_button("删除所选快照")
        self.btn_delete.clicked.connect(self._delete_selected)
        hh.addWidget(self.btn_delete)
        hist_lay.addLayout(hh)
        self.history_table = make_table(
            ["快照", "状态", "时间", "文件数", "目录数", "去重后占用", "逻辑大小", "错误"],
            stretch_cols=(2,),
        )
        self.history_table.setMinimumHeight(130)
        self.history_table.itemSelectionChanged.connect(self._update_delete_button)
        hist_lay.addWidget(self.history_table)
        self.body.addWidget(hist_card)

        # ---- 对比结果
        self.cmp_label = make_label("", "muted", wrap=True)
        self.body.addWidget(self.cmp_label)

        cards_row = QHBoxLayout()
        cards_row.setSpacing(12)
        self.card_delta = StatCard("净变化", sub="去重后占用 B − A")
        self.card_added = StatCard("新增", sub="新出现文件合计")
        self.card_removed = StatCard("删除", sub="消失文件合计")
        self.card_grew = StatCard("共同文件增长", sub="同路径文件变大")
        self.card_shrank = StatCard("共同文件减少", sub="同路径文件变小")
        for card in (self.card_delta, self.card_added, self.card_removed, self.card_grew, self.card_shrank):
            cards_row.addWidget(card, 1)
        self.body.addLayout(cards_row)

        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(16)
        self.grew_dirs_card, self.grew_dirs_table = self._table_card("增长目录", ["目录", "之前", "现在", "增长"])
        self.top_dirs_card, self.top_dirs_table = self._table_card("顶层目录变化", ["顶层目录", "之前", "现在", "增减"])
        self.grew_files_card, self.grew_files_table = self._table_card("增长文件", ["文件", "之前", "现在", "增长"])
        self.added_files_card, self.added_files_table = self._table_card("新增文件", ["文件", "大小", "修改时间"])
        self.removed_files_card, self.removed_files_table = self._table_card("删除文件", ["文件", "大小"])
        note_card, note_lay = make_card(16, 8)
        note_lay.addWidget(make_label("口径说明", "sectionTitle"))
        note_lay.addWidget(
            make_label(
                "· 净变化 = 两次快照「去重后占用」之差；新增 / 删除 / 增长按相对路径匹配。\n"
                "· 增长目录与增长文件仅列出同路径且变大的项；新增与删除文件各自按大小降序，最多 50 条。\n"
                "· 顶层目录变化取前 10 个顶层子项（含文件）；增长为正说明该目录占用了更多空间。\n"
                "· 以上都是对快照的只读统计，不会修改磁盘或快照。",
                "hint",
                wrap=True,
            )
        )
        note_lay.addStretch(1)
        grid.addWidget(self.grew_dirs_card, 0, 0)
        grid.addWidget(self.top_dirs_card, 0, 1)
        grid.addWidget(self.grew_files_card, 1, 0)
        grid.addWidget(self.added_files_card, 1, 1)
        grid.addWidget(self.removed_files_card, 2, 0)
        grid.addWidget(note_card, 2, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        self.body.addLayout(grid)
        self.body.addStretch(1)

        self._clear_results()

    def _table_card(self, title: str, headers: list[str]) -> tuple[QFrame, QTableWidget]:
        card, lay = make_card(16, 8)
        head = QHBoxLayout()
        head.addWidget(make_label(title, "sectionTitle"))
        head.addStretch(1)
        hint = make_label("", "hint")
        setattr(self, f"_{title}_hint", hint)
        head.addWidget(hint)
        lay.addLayout(head)
        table = make_table(headers, stretch_cols=(0,))
        table.setMinimumHeight(170)
        lay.addWidget(table)
        return card, table

    def _set_hint(self, title: str, text: str) -> None:
        hint = getattr(self, f"_{title}_hint", None)
        if hint is not None:
            hint.setText(text)

    # ------------------------------------------------------------------ 组合框
    def _current_key(self) -> tuple[str, str] | None:
        data = self.vol_combo.currentData()
        if isinstance(data, tuple) and len(data) == 2:
            return (str(data[0]), str(data[1]))
        return None

    def _fill_volume_combos(self) -> None:
        self._updating = True
        try:
            self.vol_combo.blockSignals(True)
            self.vol_combo.clear()
            for key, snaps in self._volumes:
                root_path = str(snaps[0].get("root_path") or key[1]) if snaps else key[1]
                self.vol_combo.addItem(f"{shorten_middle(root_path, 26)} · {len(snaps)} 快照", key)
            self.vol_combo.blockSignals(False)
            if self._volumes:
                self.vol_combo.setCurrentIndex(0)
        finally:
            self._updating = False
        self._fill_snapshot_combos(reset=True)
        self._fill_history_table()
        self._update_controls()

    def _volume_snaps(self) -> list[dict]:
        key = self._current_key()
        if key is None:
            return []
        for k, snaps in self._volumes:
            if k == key:
                return snaps
        return []

    @staticmethod
    def _snap_short(snap: dict) -> str:
        when = fmt_time(snap.get("finished_at") or snap.get("started_at"))
        short_when = when[5:16] if len(when) >= 16 and when[4] == "-" else when
        return f"#{snap.get('id')} · {short_when} · {snap_status_label(snap.get('status'))} · {fmt_bytes(snap.get('unique_bytes'))}"

    def _fill_snapshot_combos(self, *, reset: bool = True) -> None:
        snaps = self._volume_snaps()
        prev_a = self.a_combo.currentData()
        prev_b = self.b_combo.currentData()
        for combo in (self.a_combo, self.b_combo):
            combo.blockSignals(True)
            combo.clear()
            for snap in snaps:
                combo.addItem(self._snap_short(snap), snap.get("id"))
        if snaps:
            ids = [s.get("id") for s in snaps]
            # 默认：A = 次新，B = 最新
            b_idx = 0
            a_idx = 1 if len(snaps) >= 2 else 0
            if not reset:
                if prev_a in ids and prev_b in ids:
                    a_idx = ids.index(prev_a)
                    b_idx = ids.index(prev_b)
            self.a_combo.setCurrentIndex(a_idx)
            self.b_combo.setCurrentIndex(b_idx)
        for combo in (self.a_combo, self.b_combo):
            combo.blockSignals(False)

    def _fill_history_table(self) -> None:
        snaps = self._volume_snaps()
        self._history_snaps = list(snaps)
        prev_id = None
        row = self.history_table.currentRow()
        if 0 <= row < len(getattr(self, "_history_ids_prev", [])):
            prev_id = self._history_ids_prev[row]
        rows = []
        for snap in snaps:
            when = fmt_time(snap.get("finished_at") or snap.get("started_at"))
            status = str(snap.get("status") or "")
            status_color = {
                "complete": "#15803D",
                "running": COLORS["accent"],
                "cancelled": COLORS["warning"],
                "failed": COLORS["danger"],
            }.get(status, COLORS["text_secondary"])
            rows.append(
                [
                    make_item(f"#{snap.get('id')}", align=Qt.AlignCenter),
                    make_item(snap_status_label(status), align=Qt.AlignCenter, color=status_color),
                    make_item(when, tip=str(snap.get("finished_at") or snap.get("started_at") or "")),
                    make_item(fmt_int(snap.get("total_files")), align=Qt.AlignRight | Qt.AlignVCenter),
                    make_item(fmt_int(snap.get("total_dirs")), align=Qt.AlignRight | Qt.AlignVCenter),
                    make_item(fmt_bytes(snap.get("unique_bytes")), align=Qt.AlignRight | Qt.AlignVCenter, bold=True),
                    make_item(fmt_bytes(snap.get("logical_bytes")), align=Qt.AlignRight | Qt.AlignVCenter),
                    make_item(fmt_int(snap.get("error_count")), align=Qt.AlignRight | Qt.AlignVCenter),
                ]
            )
        self._history_ids_prev = [s.get("id") for s in snaps]
        self.history_table.blockSignals(True)
        fill_table(self.history_table, rows)
        self.history_table.blockSignals(False)
        if snaps:
            ids = self._history_ids_prev
            target = ids.index(prev_id) if prev_id in ids else 0
            self.history_table.selectRow(target)
        self._update_delete_button()
        self.history_hint.setText(f"{len(snaps)} 个快照" if snaps else "")

    def _update_delete_button(self) -> None:
        row = self.history_table.currentRow()
        self.btn_delete.setEnabled(0 <= row < len(self._history_snaps))

    def _update_controls(self) -> None:
        has_vol = bool(self._volumes)
        snaps = self._volume_snaps()
        for w in (self.vol_combo, self.a_combo, self.b_combo):
            w.setEnabled(has_vol and len(snaps) > 0)
        self.btn_compare.setEnabled(len(snaps) >= 2)
        if not has_vol:
            self._set_status("还没有快照，请先到「空间分析」扫描一个磁盘。", "warning")
        elif len(snaps) < 2:
            self._set_status(
                "该磁盘目前只有 1 个快照，至少需要两次扫描才能对比变化（再次扫描同一磁盘后即可对比）。",
                "muted",
            )

    def _on_volume_changed(self, _index: int) -> None:
        if self._updating:
            return
        self._fill_snapshot_combos(reset=True)
        self._fill_history_table()
        self._clear_results()
        self._update_controls()
        if len(self._volume_snaps()) >= 2:
            self._set_status("已切换磁盘卷。点击「对比」查看两次快照之间的变化。", "muted")

    # ------------------------------------------------------------------ 结果
    def _clear_results(self) -> None:
        self._diff_result = None
        self.cmp_label.setText("")
        for card, title in (
            (self.card_delta, "净变化"),
            (self.card_added, "新增"),
            (self.card_removed, "删除"),
            (self.card_grew, "共同文件增长"),
            (self.card_shrank, "共同文件减少"),
        ):
            card.set_value("—", sub=card.sub_label.text() if card.sub_label.text() else None)
            card.value_label.setStyleSheet("")
        for table in (
            self.grew_dirs_table,
            self.top_dirs_table,
            self.grew_files_table,
            self.added_files_table,
            self.removed_files_table,
        ):
            fill_table(table, [])
        for title in ("增长目录", "顶层目录变化", "增长文件", "新增文件", "删除文件"):
            self._set_hint(title, "")

    def _clear_table_hints(self) -> None:
        for title in ("增长目录", "顶层目录变化", "增长文件", "新增文件", "删除文件"):
            self._set_hint(title, "")

    def _set_card_signed(self, card: StatCard, value: Any, color: str | None = None) -> None:
        card.set_value(fmt_signed_bytes(value))
        card.value_label.setStyleSheet(f"color: {color};" if color else "")

    def _compare(self) -> None:
        a = self.a_combo.currentData()
        b = self.b_combo.currentData()
        if a is None or b is None:
            self._set_status("请先选择要对比的两个快照。", "warning")
            return
        try:
            a_id, b_id = int(a), int(b)
        except (TypeError, ValueError):
            self._set_status("无效的快照选择。", "error")
            return
        if a_id == b_id:
            self._set_status("请选择两个不同的快照（之前 / 现在）。", "warning")
            return
        try:
            res = diff.diff_snapshots(self.store, a_id, b_id, limit=50)
        except ValueError as exc:
            self._clear_results()
            self._set_status(f"无法对比：两个快照不在同一磁盘卷或根目录不同（{exc}）。", "error")
            return
        except Exception as exc:
            self._set_status(f"对比失败：{exc}", "error")
            return
        self._diff_result = res
        self._populate_results(res)
        delta = int(res.get("delta_bytes") or 0)
        self._set_status(
            f"对比完成：快照 #{a_id} → #{b_id}，净变化 {fmt_signed_bytes(delta)}。",
            "success",
        )

    def _populate_results(self, res: dict) -> None:
        a = res.get("a") or {}
        b = res.get("b") or {}
        self.cmp_label.setText(
            f"之前：快照 #{a.get('id')}（{fmt_time(a.get('finished_at') or a.get('started_at'))} · {fmt_bytes(a.get('unique_bytes'))}）"
            f"  →  现在：快照 #{b.get('id')}（{fmt_time(b.get('finished_at') or b.get('started_at'))} · {fmt_bytes(b.get('unique_bytes'))}）"
            f" · 根目录：{a.get('root_path', '')}"
        )
        delta = int(res.get("delta_bytes") or 0)
        self._set_card_signed(self.card_delta, delta, _delta_color(delta))
        self._set_card_signed(self.card_added, res.get("added_bytes"), COLORS["danger"] if int(res.get("added_bytes") or 0) > 0 else COLORS["text_strong"])
        removed = int(res.get("removed_bytes") or 0)
        self.card_removed.set_value(("-" + fmt_bytes(removed)) if removed > 0 else "0 B")
        self.card_removed.value_label.setStyleSheet("color: #15803D;" if removed > 0 else "")
        self._set_card_signed(self.card_grew, res.get("grew_bytes"), COLORS["danger"] if int(res.get("grew_bytes") or 0) > 0 else COLORS["text_strong"])
        shrank = int(res.get("shrank_bytes") or 0)
        self.card_shrank.set_value(("-" + fmt_bytes(shrank)) if shrank > 0 else "0 B")
        self.card_shrank.value_label.setStyleSheet("color: #15803D;" if shrank > 0 else "")

        limit_note = "最多 50 条，按增长/大小降序"
        grew_dirs = list(res.get("grew_dirs") or [])
        fill_table(
            self.grew_dirs_table,
            [
                [
                    make_item(str(d.get("rel_path") or ""), tip=str(d.get("rel_path") or "")),
                    make_item(fmt_bytes(d.get("before")), align=Qt.AlignRight | Qt.AlignVCenter),
                    make_item(fmt_bytes(d.get("after")), align=Qt.AlignRight | Qt.AlignVCenter),
                    make_item(fmt_signed_bytes(d.get("delta")), align=Qt.AlignRight | Qt.AlignVCenter, color=COLORS["danger"], bold=True),
                ]
                for d in grew_dirs
            ],
        )
        self._set_hint("增长目录", f"{len(grew_dirs)} 项 · {limit_note}")

        top_dirs = list(res.get("top_dirs") or [])
        fill_table(
            self.top_dirs_table,
            [
                [
                    make_item(str(d.get("name") or ""), tip=str(d.get("name") or "")),
                    make_item(fmt_bytes(d.get("before")), align=Qt.AlignRight | Qt.AlignVCenter),
                    make_item(fmt_bytes(d.get("after")), align=Qt.AlignRight | Qt.AlignVCenter),
                    make_item(fmt_signed_bytes(d.get("delta")), align=Qt.AlignRight | Qt.AlignVCenter, color=_delta_color(d.get("delta")), bold=True),
                ]
                for d in top_dirs
            ],
        )
        self._set_hint("顶层目录变化", f"{len(top_dirs)} 项 · 前 10")

        grew_files = list(res.get("grew_files") or [])
        fill_table(
            self.grew_files_table,
            [
                [
                    make_item(str(f.get("rel_path") or ""), tip=str(f.get("rel_path") or "")),
                    make_item(fmt_bytes(f.get("before")), align=Qt.AlignRight | Qt.AlignVCenter),
                    make_item(fmt_bytes(f.get("after")), align=Qt.AlignRight | Qt.AlignVCenter),
                    make_item(fmt_signed_bytes(f.get("delta")), align=Qt.AlignRight | Qt.AlignVCenter, color=COLORS["danger"], bold=True),
                ]
                for f in grew_files
            ],
        )
        self._set_hint("增长文件", f"{len(grew_files)} 项 · {limit_note}")

        added_files = list(res.get("added_files") or [])
        fill_table(
            self.added_files_table,
            [
                [
                    make_item(str(f.get("rel_path") or ""), tip=str(f.get("rel_path") or "")),
                    make_item(fmt_bytes(f.get("bytes")), align=Qt.AlignRight | Qt.AlignVCenter, bold=True),
                    make_item(fmt_mtime_ns(f.get("mtime_ns")), align=Qt.AlignCenter),
                ]
                for f in added_files
            ],
        )
        self._set_hint("新增文件", f"{len(added_files)} 项 · 共 {fmt_bytes(res.get('added_bytes'))}")

        removed_files = list(res.get("removed_files") or [])
        fill_table(
            self.removed_files_table,
            [
                [
                    make_item(str(f.get("rel_path") or ""), tip=str(f.get("rel_path") or "")),
                    make_item(fmt_bytes(f.get("bytes")), align=Qt.AlignRight | Qt.AlignVCenter, bold=True),
                ]
                for f in removed_files
            ],
        )
        self._set_hint("删除文件", f"{len(removed_files)} 项 · 共 {fmt_bytes(removed)}")

    # ------------------------------------------------------------------ 删除快照
    def _delete_selected(self) -> None:
        row = self.history_table.currentRow()
        if not (0 <= row < len(self._history_snaps)):
            return
        snap = self._history_snaps[row]
        sid = int(snap.get("id"))
        ok = _confirm(
            self,
            "删除快照",
            f"确定删除快照 #{sid} 吗？\n\n只删除数据库中的快照记录（扫描分析结果），不会删除磁盘上的任何文件。",
            default_no=True,
        )
        if not ok:
            return
        try:
            self.store.delete_snapshot(sid)
        except Exception as exc:
            _warn(self, "删除失败", f"无法删除快照 #{sid}：{exc}")
            return
        self._set_status(f"已删除快照 #{sid}。", "success")
        self.refresh()
        self._clear_results()
        self.mw.set_status(f"已删除快照 #{sid}")

    # ------------------------------------------------------------------ 刷新
    def refresh(self) -> None:
        if self._shutting_down:
            return
        try:
            snaps = self.store.list_snapshots()
        except Exception as exc:
            self._set_status(f"读取快照列表失败：{exc}", "error")
            return
        self._snaps_all = list(snaps)
        prev_key = self._current_key()
        grouped: dict[tuple[str, str], list[dict]] = {}
        order: list[tuple[str, str]] = []
        for snap in self._snaps_all:
            key = (str(snap.get("volume_key") or ""), str(snap.get("root_path") or ""))
            if key not in grouped:
                grouped[key] = []
                order.append(key)
            grouped[key].append(snap)
        self._volumes = [(key, grouped[key]) for key in order]
        if not self._volumes:
            self._updating = True
            self.vol_combo.blockSignals(True)
            self.vol_combo.clear()
            self.vol_combo.blockSignals(False)
            self._updating = False
            for combo in (self.a_combo, self.b_combo):
                combo.blockSignals(True)
                combo.clear()
                combo.blockSignals(False)
            self.history_table.blockSignals(True)
            fill_table(self.history_table, [])
            self.history_table.blockSignals(False)
            self._history_snaps = []
            self.history_hint.setText("")
            self._update_delete_button()
            self._update_controls()
            self._clear_results()
            return
        # 保持之前选中的卷（若仍存在）
        selected_index = 0
        if prev_key is not None:
            for i, (k, _snaps) in enumerate(self._volumes):
                if k == prev_key:
                    selected_index = i
                    break
        self._updating = True
        self.vol_combo.blockSignals(True)
        self.vol_combo.clear()
        for key, snaps in self._volumes:
            root_path = str(snaps[0].get("root_path") or key[1]) if snaps else key[1]
            self.vol_combo.addItem(f"{shorten_middle(root_path, 26)} · {len(snaps)} 快照", key)
        self.vol_combo.setCurrentIndex(selected_index)
        self.vol_combo.blockSignals(False)
        self._updating = False
        self._fill_snapshot_combos(reset=True)
        self._fill_history_table()
        self._update_controls()
        if len(self._volume_snaps()) >= 2 and self._diff_result is None:
            self._set_status("选择「之前（A）」与「现在（B）」两个快照后点击「对比」。", "muted")

    def on_show(self) -> None:
        # 每次进入页面刷新列表，但保留当前对比结果（如果快照仍存在）。
        self.refresh()


# --------------------------------------------------------------------------- 6) 清理中心
class CleanupPage(BasePage):
    page_key = "cleanup"
    page_title = "清理中心"
    page_subtitle = "根据软件规则、重复文件与超大文件生成三档清理方案；执行前逐项可查依据，默认移入隔离区（可恢复）。"

    MODE_CHOICES = ["隔离区（可恢复）", "回收站（Windows）", "永久删除（不可恢复）"]

    def __init__(self, main_window: "Any"):
        super().__init__(main_window)
        self._plans: list[CleanupPlan] = []
        self._plan_buttons: list[QPushButton] = []
        self._active_plan_index: int | None = None
        self._row_candidates: list[Candidate] = []
        self._busy = False
        self._active_mode = ""
        self._active_worker: BaseWorker | None = None
        self._filling_items = False
        self._has_snapshot = False
        self._has_dup_runs = False
        self._dup_initialized = False

        # ---- 控制卡
        ctrl_card, ctrl_lay = make_card(16, 10)
        row1 = QHBoxLayout()
        row1.setSpacing(10)
        row1.addWidget(make_label("目标释放空间：", "muted"))
        self.spin_gb = QDoubleSpinBox()
        self.spin_gb.setRange(0.1, 100000.0)
        self.spin_gb.setDecimals(2)
        self.spin_gb.setSingleStep(1.0)
        self.spin_gb.setValue(50.0)
        self.spin_gb.setSuffix(" GB")
        self.spin_gb.setFixedWidth(140)
        row1.addWidget(self.spin_gb)
        self.chk_stat = QCheckBox("包含需审核的超大文件（R3）")
        self.chk_stat.setToolTip("加入快照中占用较大的文件（≥ 1 GB）作为 R3 候选项；需逐项审核，默认不勾选。")
        row1.addWidget(self.chk_stat)
        self.chk_dup = QCheckBox("使用最近一次查重结果")
        self.chk_dup.setEnabled(False)
        self.chk_dup.setToolTip("尚无查重记录：请先到「重复文件」运行一次查重。")
        row1.addWidget(self.chk_dup)
        row1.addStretch(1)
        self.btn_generate = make_button("生成方案", "primary")
        self.btn_generate.clicked.connect(self._generate)
        row1.addWidget(self.btn_generate)
        self.btn_cancel = make_button("取消", enabled=False)
        self.btn_cancel.clicked.connect(self._cancel_active)
        row1.addWidget(self.btn_cancel)
        ctrl_lay.addLayout(row1)

        self.snap_hint = make_label("", "hint", wrap=True)
        self.snap_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        ctrl_lay.addWidget(self.snap_hint)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        ctrl_lay.addWidget(self.progress)
        self.status_label = make_label("", "muted", wrap=True)
        self.status_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        ctrl_lay.addWidget(self.status_label)
        self.body.addWidget(ctrl_card)

        # ---- 方案按钮
        self.plans_widget = QWidget()
        self.plans_layout = QHBoxLayout(self.plans_widget)
        self.plans_layout.setContentsMargins(0, 0, 0, 0)
        self.plans_layout.setSpacing(12)
        self.body.addWidget(self.plans_widget)
        self.plans_widget.setVisible(False)
        self.plan_meta_label = make_label("", "hint", wrap=True)
        self.body.addWidget(self.plan_meta_label)

        # ---- 候选项 + 说明
        items_card, items_lay = make_card(16, 10)
        ih = QHBoxLayout()
        ih.addWidget(make_label("候选项（勾选要清理的项目）", "sectionTitle"))
        ih.addStretch(1)
        self.selection_label = make_label("尚未生成方案", "muted")
        ih.addWidget(self.selection_label)
        items_lay.addLayout(ih)
        self.items_table = make_table(
            ["候选项", "风险", "可释放", "方法", "说明"],
            stretch_cols=(4,),
            widths={0: 270, 1: 62, 2: 96, 3: 84},
        )
        self.items_table.setMinimumHeight(240)
        self.items_table.itemChanged.connect(self._on_item_changed)
        self.items_table.itemSelectionChanged.connect(self._on_item_selected)
        items_lay.addWidget(self.items_table)
        self.body.addWidget(items_card)

        exp_card, exp_lay = make_card(16, 8)
        exp_lay.addWidget(make_label("清理说明（选中候选项查看完整依据）", "sectionTitle"))
        self.explanation = QTextBrowser()
        self.explanation.setMinimumHeight(140)
        self.explanation.setOpenExternalLinks(False)
        self.explanation.setPlainText("选择上方候选项可查看完整说明：为什么可以清理、清理后会发生什么、如何恢复。")
        exp_lay.addWidget(self.explanation)
        self.body.addWidget(exp_card)

        # ---- 执行
        exec_row = QHBoxLayout()
        exec_row.setSpacing(10)
        self.btn_execute = make_button("执行所选", "primary", enabled=False)
        self.btn_execute.clicked.connect(self._execute_clicked)
        exec_row.addWidget(self.btn_execute)
        exec_row.addWidget(
            make_label("执行前会再次确认并选择方式：隔离区（默认）/ 回收站 / 永久删除（需二次确认）。", "hint")
        )
        exec_row.addStretch(1)
        self.body.addLayout(exec_row)
        self.body.addWidget(
            make_label(
                "提示：同一磁盘卷上的隔离区或回收站不会立即释放空间；「实测释放」是执行前后卷空闲空间的差值，"
                "永久清除隔离区后才会真正回收。所有执行都会记入「操作记录」。",
                "hint",
                wrap=True,
            )
        )
        self.body.addStretch(1)

    # ------------------------------------------------------------------ 状态
    def _set_busy(self, busy: bool, mode: str = "") -> None:
        self._busy = busy
        self._active_mode = mode if busy else ""
        self.btn_generate.setEnabled((not busy) and self._has_snapshot)
        self.btn_cancel.setEnabled(busy)
        self.spin_gb.setEnabled(not busy)
        self.chk_stat.setEnabled(not busy and self._has_snapshot)
        self.chk_dup.setEnabled(not busy and self._has_dup_runs)
        for btn in self._plan_buttons:
            btn.setEnabled(not busy)
        if busy:
            self.btn_execute.setEnabled(False)
        else:
            self._update_selection_label()

    def _cancel_active(self) -> None:
        worker = self._active_worker
        if worker is None or not self._busy:
            return
        worker.cancel()
        self.btn_cancel.setEnabled(False)
        if self._active_mode == "generating":
            self._set_status("正在取消生成方案…", "warning")
        else:
            self._set_status("正在请求取消执行…（已完成的清理项不会回滚，可在操作记录查看）", "warning")

    def _selected_candidates(self) -> list[Candidate]:
        out: list[Candidate] = []
        for row in range(self.items_table.rowCount()):
            item = self.items_table.item(row, 0)
            if item is None or row >= len(self._row_candidates):
                continue
            flags = item.flags()
            if (flags & Qt.ItemIsUserCheckable) and item.checkState() == Qt.Checked:
                out.append(self._row_candidates[row])
        return out

    def _update_selection_label(self) -> None:
        selected = self._selected_candidates()
        total = sum(int(c.bytes or 0) for c in selected)
        target = self._current_target_bytes()
        if self._active_plan_index is not None and self._active_plan_index < len(self._plans):
            plan = self._plans[self._active_plan_index]
            target = int(plan.target_bytes)
        if not self._row_candidates:
            self.selection_label.setText("尚未选择方案")
        else:
            text = f"已选 {len(selected)} 项 · 预计释放 {fmt_bytes(total)}（目标 {fmt_bytes(target)}）"
            if self._busy and self._active_mode == "executing":
                text = f"正在执行 · 已选 {len(selected)} 项 · 预计释放 {fmt_bytes(total)}"
            self.selection_label.setText(text)
        self.btn_execute.setEnabled(bool(selected) and not self._busy)

    def _current_target_bytes(self) -> int:
        try:
            return int(round(float(self.spin_gb.value()) * (1024 ** 3)))
        except Exception:
            return 0

    # ------------------------------------------------------------------ 生成
    def _generate(self) -> None:
        if self._busy:
            return
        try:
            snaps = self.store.list_snapshots()
        except Exception as exc:
            self._set_status(f"读取快照列表失败：{exc}", "error")
            return
        if not snaps:
            self._set_status("还没有快照，请先到「空间分析」扫描一个磁盘。", "warning")
            return
        snap = snaps[0]
        try:
            sid = int(snap.get("id"))
        except (TypeError, ValueError):
            self._set_status("最近快照的编号无效，请重新扫描。", "error")
            return
        target_bytes = self._current_target_bytes()
        if target_bytes <= 0:
            self._set_status("目标释放空间必须大于 0。", "error")
            return
        dup_run_id: str | None = None
        if self.chk_dup.isChecked() and self.chk_dup.isEnabled():
            try:
                runs = self.store.list_duplicate_runs()
            except Exception:
                runs = []
            if runs:
                dup_run_id = str(runs[0].get("run_id") or "") or None
        extra = list(getattr(self.mw, "extra_candidates", []) or [])
        include_stat = bool(self.chk_stat.isChecked())
        self._set_busy(True, "generating")
        self.progress.setRange(0, 0)
        extra_note = f"，含手动加入的 {len(extra)} 项候选" if extra else ""
        self._set_status(
            f"正在基于快照 #{sid} 生成清理方案（目标 {self.spin_gb.value():.2f} GB{extra_note}）…",
            "muted",
        )
        worker = PlanWorker(
            self.db_path,
            sid,
            target_bytes,
            include_stat=include_stat,
            dup_run_id=dup_run_id,
            extra_candidates=extra,
        )
        self._active_worker = worker
        self._launch_worker(
            worker,
            on_done=self._on_plans_done,
            on_failed=self._on_plans_failed,
            on_progress=self._on_plan_progress,
            on_cancelled=self._on_plans_cancelled,
        )

    def _on_plan_progress(self, payload: Any) -> None:
        if self._shutting_down or self._active_mode != "generating":
            return
        self._set_status(f"正在生成方案… {truncate(str(payload), 120)}", "muted")

    def _clear_plan_widgets(self) -> None:
        clear_layout(self.plans_layout)
        self._plan_buttons = []
        self._plans = []
        self._active_plan_index = None
        self._row_candidates = []
        self.plans_widget.setVisible(False)
        self.plan_meta_label.setText("")
        self._filling_items = True
        fill_table(self.items_table, [])
        self._filling_items = False
        self.explanation.setPlainText("选择上方候选项可查看完整说明：为什么可以清理、清理后会发生什么、如何恢复。")
        self._update_selection_label()

    def _on_plans_done(self, payload: Any) -> None:
        if self._shutting_down:
            return
        self._active_worker = None
        self._set_busy(False)
        self.progress.setRange(0, 100)
        self.progress.setValue(100)
        if not isinstance(payload, dict):
            self._set_status("生成方案返回了无法识别的结果。", "error")
            return
        plans = [p for p in (payload.get("plans") or []) if isinstance(p, CleanupPlan)]
        stats = payload.get("stats") or {}
        self._clear_plan_widgets()
        self._plans = plans
        if not plans:
            self._set_status("未生成任何方案：没有可用的清理候选（规则未命中且没有重复文件）。", "muted")
            return
        self._filling_items = True
        for idx, plan in enumerate(plans):
            btn = QPushButton()
            btn.setCheckable(True)
            btn.setAutoExclusive(True)
            btn.setProperty("variant", "plan")
            btn.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            btn.setMinimumWidth(160)
            btn.setMinimumHeight(92)
            btn.setCursor(Qt.PointingHandCursor)
            achievable = "可达到目标" if plan.feasible else "未达目标（全选仍不足）"
            btn.setText(
                f"{plan.label}\n预计释放 {fmt_bytes(plan.total_bytes)} · {len(plan.items)} 项\n{achievable}\n目标 {fmt_bytes(plan.target_bytes)}"
            )
            btn.setToolTip("\n".join(str(n) for n in (plan.notes or [])))
            btn.clicked.connect(lambda checked=False, i=idx: self._select_plan(i))
            self.plans_layout.addWidget(btn, 1)
            self._plan_buttons.append(btn)
        self.plans_widget.setVisible(True)
        self._filling_items = False
        # 默认选中第一档（保守方案）
        self._plan_buttons[0].setChecked(True)
        self._select_plan(0)

        claims = stats.get("claims")
        manual = stats.get("manual", 0)
        total_cands = stats.get("candidates", 0)
        kinds = stats.get("kinds") or {}
        bits = []
        if claims is not None:
            bits.append(f"规则命中 {claims} 条")
        if kinds.get("duplicate"):
            bits.append(f"重复候选 {kinds.get('duplicate')} 项")
        if kinds.get("stat"):
            bits.append(f"需审核超大文件 {kinds.get('stat')} 项")
        if manual:
            bits.append(f"手动加入 {manual} 项")
        detail = "、".join(bits) if bits else f"候选 {total_cands} 项"
        any_reachable = any(p.feasible for p in plans)
        msg = (
            f"方案已生成：候选 {total_cands} 项（{detail}），目标 {fmt_bytes(stats.get('target_bytes') or plans[0].target_bytes)}。"
        )
        if not any_reachable:
            msg += " 提示：即使全选也达不到目标，可降低目标或勾选「包含需审核的超大文件（R3）」。"
        self._set_status(msg, "success")

    def _on_plans_failed(self, message: str) -> None:
        if self._shutting_down:
            return
        self._active_worker = None
        self._set_busy(False)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self._set_status(f"生成方案失败：{message}", "error")
        _warn(self, "生成方案失败", f"未能生成清理方案：\n{message}")

    def _on_plans_cancelled(self) -> None:
        if self._shutting_down:
            return
        self._active_worker = None
        self._set_busy(False)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self._set_status("已取消生成方案。", "warning")

    # ------------------------------------------------------------------ 方案与候选项
    def _select_plan(self, idx: int) -> None:
        if not (0 <= idx < len(self._plans)):
            return
        self._active_plan_index = idx
        plan = self._plans[idx]
        if idx < len(self._plan_buttons) and not self._plan_buttons[idx].isChecked():
            self._plan_buttons[idx].setChecked(True)
        notes = [str(n) for n in (plan.notes or []) if n]
        self.plan_meta_label.setText("方案说明：" + "；".join(notes) if notes else "")
        self._row_candidates = list(plan.items)
        self._filling_items = True
        try:
            self.items_table.blockSignals(True)
            self.items_table.clearContents()
            self.items_table.setRowCount(len(self._row_candidates))
            for row, cand in enumerate(self._row_candidates):
                requires_review = bool(cand.meta.get("requires_review")) or cand.risk == "R3"
                checked = (cand.risk in ("R0", "R1", "R2")) and not requires_review
                title_item = QTableWidgetItem(str(cand.title or cand.id))
                title_item.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
                title_item.setCheckState(Qt.Checked if checked else Qt.Unchecked)
                title_item.setToolTip(cand.explanation or cand.detail or cand.title or "")
                title_item.setData(Qt.UserRole, cand.id)
                risk_it = risk_item(cand.risk)
                if requires_review:
                    risk_it.setToolTip(f"{risk_text(cand.risk)} · 需逐项审核")
                size_item = make_item(fmt_bytes(cand.bytes), align=Qt.AlignRight | Qt.AlignVCenter, bold=True)
                method_item = make_item(method_label(cand.method), align=Qt.AlignCenter, tip=f"candidate.method = {cand.method}")
                desc_text = truncate(cand.detail or cand.explanation or cand.title or "", 74)
                if requires_review:
                    desc_text = "需审核 · " + desc_text
                desc_item = make_item(desc_text, tip=cand.explanation or cand.detail or "")
                self.items_table.setItem(row, 0, title_item)
                self.items_table.setItem(row, 1, risk_it)
                self.items_table.setItem(row, 2, size_item)
                self.items_table.setItem(row, 3, method_item)
                self.items_table.setItem(row, 4, desc_item)
            self.items_table.blockSignals(False)
        finally:
            self._filling_items = False
        if self._row_candidates:
            self.items_table.selectRow(0)
            self._on_item_selected()
        else:
            self.explanation.setPlainText("该方案没有候选项。")
        self._update_selection_label()

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._filling_items or item is None or item.column() != 0:
            return
        self._update_selection_label()

    def _on_item_selected(self) -> None:
        row = self.items_table.currentRow()
        if not (0 <= row < len(self._row_candidates)):
            return
        cand = self._row_candidates[row]
        requires_review = bool(cand.meta.get("requires_review")) or cand.risk == "R3"
        header_lines = [
            str(cand.title or cand.id),
            f"风险：{risk_text(cand.risk)}（默认动作：{risk_default_action(cand.risk)}）"
            + (" · 需逐项审核" if requires_review else ""),
            f"可释放：{fmt_bytes(cand.bytes)} · 方式：{method_label(cand.method)} · 类型：{cand.kind}"
            + (f" · 软件：{cand.software_name}" if cand.software_name else ""),
        ]
        body = str(cand.explanation or cand.detail or "（无更多说明）")
        paths = list(cand.paths or [])
        if paths:
            shown = "\n".join(f"  · {p}" for p in paths[:20])
            more = f"\n  … 其余 {len(paths) - 20} 项未列出" if len(paths) > 20 else ""
            body += f"\n\n涉及路径（{len(paths)} 项）：\n{shown}{more}"
        sep = "─" * 28
        self.explanation.setPlainText("\n".join(header_lines) + "\n" + sep + "\n" + body)

    # ------------------------------------------------------------------ 执行
    def _execute_clicked(self) -> None:
        if self._busy:
            return
        selected = self._selected_candidates()
        if not selected:
            _info(self, "提示", "请先勾选要清理的候选项。")
            return
        total = sum(int(c.bytes or 0) for c in selected)
        counts = Counter(str(c.risk or "?") for c in selected)
        risk_line = "、".join(f"{risk} × {counts[risk]}" for risk in RISK_ORDER if counts.get(risk))
        review = sum(1 for c in selected if c.risk == "R3" or bool(c.meta.get("requires_review")))
        lines = [
            "即将清理以下候选项：",
            "",
            f"· 候选项：{len(selected)} 项",
            f"· 预计释放：{fmt_bytes(total)}",
            f"· 风险构成：{risk_line or '—'}",
        ]
        if review:
            lines.append(f"· 其中 {review} 项为需审核项（R3），请确认已逐项审核")
        lines += ["", "是否继续并选择执行方式？"]
        if not _confirm(self, "确认执行清理", "\n".join(lines), default_no=True):
            return
        choice, ok = QInputDialog.getItem(
            self, "选择执行方式", "请选择清理方式：", self.MODE_CHOICES, 0, False
        )
        if not ok or not choice:
            return
        mode_map = {
            self.MODE_CHOICES[0]: "quarantine",
            self.MODE_CHOICES[1]: "trash",
            self.MODE_CHOICES[2]: "delete",
        }
        mode = mode_map.get(choice)
        if mode is None:
            return
        if mode == "delete":
            warn_text = (
                "永久删除不可恢复！\n\n"
                f"选中的 {len(selected)} 项（预计 {fmt_bytes(total)}）将被直接删除，"
                "不进入隔离区或回收站，无法通过 DiskLens 恢复。\n\n确定仍要永久删除吗？"
            )
            if not _confirm(self, "永久删除确认", warn_text, default_no=True):
                self._set_status("已取消永久删除。", "muted")
                return
        self._start_execute(selected, mode)

    def _start_execute(self, selected: list[Candidate], mode: str) -> None:
        self._set_busy(True, "executing")
        self.progress.setRange(0, 0)
        total = sum(int(c.bytes or 0) for c in selected)
        self._set_status(
            f"正在执行清理（{mode_label(mode)}）：{len(selected)} 项，预计释放 {fmt_bytes(total)}…",
            "muted",
        )
        worker = ExecuteWorker(self.db_path, selected, mode)
        self._active_worker = worker
        self._launch_worker(
            worker,
            on_done=self._on_exec_done,
            on_failed=self._on_exec_failed,
            on_progress=self._on_exec_progress,
        )

    def _on_exec_progress(self, payload: Any) -> None:
        if self._shutting_down or self._active_mode != "executing":
            return
        if isinstance(payload, dict):
            done = payload.get("done")
            total = payload.get("total")
            cur = shorten_middle(str(payload.get("current") or ""), 56)
            if isinstance(total, int) and total > 0 and isinstance(done, int):
                self.progress.setRange(0, total)
                self.progress.setValue(max(0, min(total, done)))
                self._set_status(f"正在执行清理… {done}/{total} · {cur}", "muted")
            else:
                self._set_status(f"正在执行清理… {cur}", "muted")
        else:
            self._set_status(f"正在执行清理… {truncate(str(payload), 120)}", "muted")

    def _on_exec_done(self, op_id: Any) -> None:
        if self._shutting_down:
            return
        self._active_worker = None
        self._set_busy(False)
        self.progress.setRange(0, 100)
        self.progress.setValue(100)
        try:
            op_id_int = int(op_id)
        except (TypeError, ValueError):
            self._set_status(f"执行结束，但返回了无法识别的操作编号：{op_id!r}", "warning")
            return
        op = self.store.get_operation(op_id_int) or {}
        planned = op.get("planned_bytes")
        executed = op.get("executed_bytes")
        freed = op.get("freed_measured")
        status = op.get("status")
        freed_text = fmt_bytes(freed) if freed is not None else "—"
        executed_text = fmt_bytes(executed)
        msg_lines = [
            f"操作 #{op_id_int} 执行结束（{op_status_label(status)}）",
            "",
            f"· 计划释放：{fmt_bytes(planned)}",
            f"· 已执行：{executed_text}",
            f"· 实测释放：{freed_text}",
        ]
        if freed is not None and int(freed or 0) == 0 and op.get("mode") == "quarantine":
            msg_lines += [
                "",
                "说明：隔离区与来源在同一磁盘卷时不会立即释放空间；到「操作记录」永久清除隔离区后才会真正回收。",
            ]
        msg_lines += ["", "可在「操作记录」查看明细、恢复隔离区文件或永久清除隔离区。"]
        msg = "\n".join(msg_lines)
        status_text = (
            f"执行完成：操作 #{op_id_int} · 执行 {executed_text} · 实测释放 {freed_text}"
            f" · 状态 {op_status_label(status)}"
        )
        self._set_status(status_text, "success" if status in ("done", "partial") else "warning")
        # 重置勾选（避免对同一批候选项重复执行）
        self._filling_items = True
        try:
            for row in range(self.items_table.rowCount()):
                item = self.items_table.item(row, 0)
                if item is not None and (item.flags() & Qt.ItemIsUserCheckable):
                    item.setCheckState(Qt.Unchecked)
        finally:
            self._filling_items = False
        self._update_selection_label()
        self._refresh_other_pages(("operations", "overview"))
        self.mw.set_status(status_text)
        _info(self, "执行完成", msg)

    def _refresh_other_pages(self, keys: tuple[str, ...]) -> None:
        for key in keys:
            try:
                self.mw.refresh_page(key)
            except Exception:
                pass

    def _on_exec_failed(self, message: str) -> None:
        if self._shutting_down:
            return
        self._active_worker = None
        self._set_busy(False)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self._set_status(f"执行失败：{message}", "error")
        self._refresh_other_pages(("operations",))
        _warn(self, "执行失败", f"清理执行未能完成：\n{message}\n\n请到「操作记录」查看是否留下部分执行记录。")

    # ------------------------------------------------------------------ 刷新
    def refresh(self) -> None:
        if self._shutting_down:
            return
        try:
            snaps = self.store.list_snapshots()
        except Exception as exc:
            self._set_status(f"读取快照列表失败：{exc}", "error")
            snaps = []
        self._has_snapshot = bool(snaps)
        try:
            runs = self.store.list_duplicate_runs()
        except Exception:
            runs = []
        self._has_dup_runs = bool(runs)
        # 查重复选框：有记录即可用；首次出现时默认勾选
        if self._has_dup_runs:
            self.chk_dup.setEnabled(not self._busy)
            if not self._dup_initialized:
                self.chk_dup.setChecked(True)
                self._dup_initialized = True
            self.chk_dup.setToolTip("把最近一次查重结果中的重复文件并入候选（原生重复候选）。")
        else:
            self._dup_initialized = False
            self.chk_dup.setChecked(False)
            self.chk_dup.setEnabled(False)
            self.chk_dup.setToolTip("尚无查重记录：请先到「重复文件」运行一次查重。")
        extra = len(getattr(self.mw, "extra_candidates", []) or [])
        if self._has_snapshot:
            snap = snaps[0]
            when = fmt_time(snap.get("finished_at") or snap.get("started_at"))
            hint = (
                f"将基于最近快照 #{snap.get('id')}（{snap.get('root_path', '')} · {when} · "
                f"去重后占用 {fmt_bytes(snap.get('unique_bytes'))}）生成方案。"
            )
            if extra:
                hint += f" 已手动加入的重复候选：{extra} 项。"
            if runs:
                hint += f" 最近查重：{fmt_time(runs[0].get('created_at'))}，可释放 {fmt_bytes(runs[0].get('total_reclaimable'))}。"
            self.snap_hint.setText(hint)
            _set_role_if_changed(self.snap_hint, "hint")
        else:
            self.snap_hint.setText("还没有快照，请先到「空间分析」扫描一个磁盘。")
            _set_role_if_changed(self.snap_hint, "warningText")
        if not self._busy:
            self.btn_generate.setEnabled(self._has_snapshot)
            self.chk_stat.setEnabled(self._has_snapshot)
            if not self.status_label.text() and self._has_snapshot:
                self._set_status("设置目标释放空间后点击「生成方案」，将生成保守 / 均衡 / 深度三档方案。", "muted")
            elif not self._has_snapshot:
                self._set_status("还没有快照，请先到「空间分析」扫描一个磁盘。", "warning")

    def on_show(self) -> None:
        self.refresh()


# --------------------------------------------------------------------------- 7) 操作记录
class OperationsPage(BasePage):
    page_key = "operations"
    page_title = "操作记录"
    page_subtitle = "每一次清理执行都会留痕：计划 / 执行 / 实测释放与每个文件的去向；隔离区操作可在这里恢复或永久清除。"

    def __init__(self, main_window: "Any"):
        super().__init__(main_window)
        self._ops: list[dict] = []
        self._busy = False
        self._worker: BaseWorker | None = None

        top_card, top_lay = make_card(16, 10)
        row = QHBoxLayout()
        row.setSpacing(10)
        self.btn_refresh = make_button("刷新")
        self.btn_refresh.clicked.connect(self.refresh)
        row.addWidget(self.btn_refresh)
        self.btn_restore = make_button("恢复所选操作（隔离区）", enabled=False)
        self.btn_restore.clicked.connect(self._restore_clicked)
        row.addWidget(self.btn_restore)
        self.btn_purge = make_button("永久清除隔离文件", variant="danger", enabled=False)
        self.btn_purge.clicked.connect(self._purge_clicked)
        row.addWidget(self.btn_purge)
        row.addStretch(1)
        self.count_label = make_label("共 0 条", "hint")
        row.addWidget(self.count_label)
        top_lay.addLayout(row)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        top_lay.addWidget(self.progress)
        self.status_label = make_label("", "muted", wrap=True)
        self.status_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        top_lay.addWidget(self.status_label)
        self.body.addWidget(top_card)

        self.body.addWidget(
            make_label(
                "说明：同一磁盘卷上的隔离区或回收站不会立即释放空间；「实测释放」是执行前后卷空闲空间的差值。"
                "「恢复」只适用于隔离区模式的操作（原位置已有文件时跳过，不覆盖）；「永久清除隔离文件」后无法恢复。",
                "hint",
                wrap=True,
            )
        )

        ops_card, ops_lay = make_card(16, 10)
        ops_lay.addWidget(make_label("操作列表", "sectionTitle"))
        self.ops_table = make_table(
            ["#", "时间", "模式", "状态", "计划", "已执行", "实测释放", "隔离清单"],
            stretch_cols=(7,),
        )
        self.ops_table.setMinimumHeight(170)
        self.ops_table.itemSelectionChanged.connect(self._on_op_selected)
        ops_lay.addWidget(self.ops_table)
        self.body.addWidget(ops_card)

        items_card, items_lay = make_card(16, 10)
        ih = QHBoxLayout()
        ih.addWidget(make_label("操作明细", "sectionTitle"))
        ih.addStretch(1)
        self.items_title = make_label("选择上方操作查看明细", "hint")
        ih.addWidget(self.items_title)
        items_lay.addLayout(ih)
        self.items_table = make_table(["路径", "大小", "状态", "错误", "风险"], stretch_cols=(0,))
        self.items_table.setMinimumHeight(240)
        items_lay.addWidget(self.items_table)
        self.body.addWidget(items_card)
        self.body.addStretch(1)

    # ------------------------------------------------------------------ 状态
    def _busy_set(self, busy: bool) -> None:
        self._busy = busy
        self.btn_refresh.setEnabled(not busy)
        if busy:
            self.btn_restore.setEnabled(False)
            self.btn_purge.setEnabled(False)

    def _selected_op(self) -> dict | None:
        row = self.ops_table.currentRow()
        if 0 <= row < len(self._ops):
            return self._ops[row]
        return None

    @staticmethod
    def _can_restore(op: dict | None) -> bool:
        if not op:
            return False
        mode = op.get("mode")
        return mode == "quarantine" or (mode == "mixed" and bool(op.get("manifest_path")))

    @staticmethod
    def _can_purge(op: dict | None) -> bool:
        if not op:
            return False
        mode = op.get("mode")
        return (mode == "quarantine" or (mode == "mixed" and bool(op.get("manifest_path")))) and bool(
            op.get("manifest_path")
        )

    def _update_buttons(self) -> None:
        op = self._selected_op()
        restore_ok = (not self._busy) and self._can_restore(op)
        purge_ok = (not self._busy) and self._can_purge(op)
        self.btn_restore.setEnabled(restore_ok)
        self.btn_purge.setEnabled(purge_ok)
        if op is None:
            tip = "请先选择一条操作记录"
        elif not self._can_restore(op) and op.get("mode") != "quarantine":
            tip = "只有隔离区模式（或带隔离清单）的操作可以恢复"
        else:
            tip = "把隔离区文件恢复到原位置（原位置已有文件时跳过，不覆盖）"
        self.btn_restore.setToolTip(tip)
        if op is None:
            ptip = "请先选择一条操作记录"
        elif not self._can_purge(op):
            ptip = "该操作没有可清除的隔离区清单（仅隔离区操作可用）"
        else:
            ptip = "永久删除隔离区中属于该操作的文件以释放空间（不可恢复）"
        self.btn_purge.setToolTip(ptip)

    def _on_op_selected(self) -> None:
        op = self._selected_op()
        if op is None:
            fill_table(self.items_table, [])
            self.items_title.setText("选择上方操作查看明细")
            self._update_buttons()
            return
        try:
            items = self.store.list_operation_items(int(op["id"]))
        except Exception as exc:
            items = []
            self._set_status(f"读取操作明细失败：{exc}", "error")
        rows = []
        for it in items:
            st = str(it.get("status") or "")
            st_color = {
                "done": "#15803D",
                "restored": COLORS["accent"],
                "failed": COLORS["danger"],
                "skipped": COLORS["warning"],
                "purged": COLORS["text_muted"],
            }.get(st, COLORS["text_secondary"])
            path = str(it.get("path") or "")
            orig = it.get("orig_path")
            tip = f"{path}\n原路径：{orig}" if orig else path
            rows.append(
                [
                    make_item(path, tip=tip),
                    make_item(fmt_bytes(it.get("bytes")), align=Qt.AlignRight | Qt.AlignVCenter),
                    make_item(item_status_label(st), align=Qt.AlignCenter, color=st_color, tip=str(it.get("status") or "")),
                    make_item(str(it.get("error") or "—"), tip=str(it.get("error") or "")),
                    risk_item(it.get("risk")),
                ]
            )
        fill_table(self.items_table, rows)
        self.items_title.setText(
            f"操作 #{op.get('id')} · {mode_label(op.get('mode'))} · {op_status_label(op.get('status'))} · {len(rows)} 项"
        )
        self._update_buttons()

    # ------------------------------------------------------------------ 恢复 / 清除
    def _restore_clicked(self) -> None:
        if self._busy:
            return
        op = self._selected_op()
        if op is None:
            _info(self, "提示", "请先在操作列表中选择一条记录。")
            return
        if not self._can_restore(op):
            _info(self, "提示", "只有隔离区模式（mode=quarantine）的操作可以恢复。")
            return
        op_id = int(op["id"])
        text = (
            f"将把操作 #{op_id} 的隔离文件搬回各自的原路径。\n\n"
            "· 若原位置已存在文件，则跳过该项（不覆盖），并记为失败；\n"
            "· 恢复成功后对应明细状态变为「已恢复」。\n\n确定恢复吗？"
        )
        if not _confirm(self, "恢复隔离区文件", text, default_no=False):
            return
        self._busy_set(True)
        self.progress.setRange(0, 0)
        self._set_status(f"正在恢复操作 #{op_id} 的隔离文件…", "muted")
        worker = RestoreWorker(self.db_path, op_id)
        self._worker = worker
        self._launch_worker(worker, on_done=self._on_restore_done, on_failed=self._on_worker_failed, on_progress=self._on_worker_progress)

    def _purge_clicked(self) -> None:
        if self._busy:
            return
        op = self._selected_op()
        if op is None:
            _info(self, "提示", "请先在操作列表中选择一条记录。")
            return
        if not self._can_purge(op):
            _info(self, "提示", "该操作没有可永久清除的隔离区文件（仅隔离区模式的操作可用）。")
            return
        op_id = int(op["id"])
        text = (
            f"永久清除操作 #{op_id} 的隔离区文件？\n\n"
            "清除后这些文件无法恢复；隔离区占用的磁盘空间才会真正释放。\n"
            "操作记录与隔离清单会保留作审计，但明细中的文件已不在原位置也不再在隔离区。\n\n确定继续吗？"
        )
        if not _confirm(self, "永久清除隔离文件", text, default_no=True):
            return
        self._busy_set(True)
        self.progress.setRange(0, 0)
        self._set_status(f"正在永久清除操作 #{op_id} 的隔离文件…", "muted")
        worker = PurgeWorker(self.db_path, op_id)
        self._worker = worker
        self._launch_worker(worker, on_done=self._on_purge_done, on_failed=self._on_worker_failed, on_progress=self._on_worker_progress)

    def _on_worker_progress(self, payload: Any) -> None:
        if self._shutting_down:
            return
        self._set_status(truncate(str(payload), 140), "muted")

    def _finish_worker(self) -> None:
        self._worker = None
        self._busy_set(False)
        self.progress.setRange(0, 100)
        self.progress.setValue(100)

    def _refresh_keep_selection(self, op_id: int) -> None:
        self.refresh(select_id=op_id)

    def _on_restore_done(self, res: Any) -> None:
        if self._shutting_down:
            return
        op = self._selected_op()
        op_id = int(op["id"]) if op else 0
        self._finish_worker()
        restored = failed = 0
        error = None
        items: list[Any] = []
        if isinstance(res, dict):
            restored = int(res.get("restored") or 0)
            failed = int(res.get("failed") or 0)
            error = res.get("error")
            items = list(res.get("items") or [])
        lines = [f"恢复操作 #{op_id}：成功 {restored} 项，失败 {failed} 项。"]
        if error:
            lines.append(f"提示：{error}")
        bad_items = [it for it in items if isinstance(it, dict) and it.get("status") != "restored" and it.get("error")]
        for it in bad_items[:5]:
            lines.append(f"· {it.get('path', '')}：{it.get('error')}")
        if len(bad_items) > 5:
            lines.append(f"· … 其余 {len(bad_items) - 5} 项失败原因见明细")
        msg = "\n".join(lines)
        kind = "success" if (failed == 0 and not error and restored > 0) else ("warning" if restored > 0 else "error")
        self._set_status(msg.replace("\n", " "), kind)
        self._refresh_keep_selection(op_id)
        self.mw.set_status(f"恢复操作 #{op_id}：成功 {restored} 项，失败 {failed} 项")
        if kind == "error":
            _warn(self, "恢复未完成", msg)
        else:
            _info(self, "恢复结果", msg)

    def _on_purge_done(self, res: Any) -> None:
        if self._shutting_down:
            return
        op = self._selected_op()
        op_id = int(op["id"]) if op else 0
        self._finish_worker()
        freed = 0
        files = 0
        error = None
        if isinstance(res, dict):
            freed = int(res.get("freed_bytes") or 0)
            files = int(res.get("files") or 0)
            error = res.get("error")
        msg = f"永久清除操作 #{op_id}：释放 {fmt_bytes(freed)}（{fmt_int(files)} 个文件）。"
        if error:
            msg += f"\n提示：{error}"
        self._set_status(msg.replace("\n", " "), "success" if not error else "warning")
        self._refresh_keep_selection(op_id)
        self.mw.set_status(f"永久清除操作 #{op_id}：释放 {fmt_bytes(freed)}")
        if error:
            _warn(self, "清除未完成", msg)
        else:
            _info(self, "清除完成", msg)

    def _on_worker_failed(self, message: str) -> None:
        if self._shutting_down:
            return
        self._finish_worker()
        self.progress.setValue(0)
        text = f"操作失败：{message}"
        self._set_status(text, "error")
        self._update_buttons()
        self.mw.set_status(text)
        _warn(self, "操作失败", message)

    # ------------------------------------------------------------------ 刷新
    def refresh(self, select_id: int | None = None) -> None:
        if self._shutting_down:
            return
        try:
            ops = self.store.list_operations()
        except Exception as exc:
            self._set_status(f"读取操作记录失败：{exc}", "error")
            return
        self._ops = list(ops)
        prev = select_id
        if prev is None:
            cur = self._selected_op()
            prev = int(cur["id"]) if cur else None
        rows = []
        for op in self._ops:
            status = str(op.get("status") or "")
            status_color = {
                "done": "#15803D",
                "partial": "#B45309",
                "failed": COLORS["danger"],
                "cancelled": COLORS["text_secondary"],
                "running": COLORS["accent"],
            }.get(status, COLORS["text_secondary"])
            freed = op.get("freed_measured")
            manifest = op.get("manifest_path") or ""
            rows.append(
                [
                    make_item(f"#{op.get('id')}", align=Qt.AlignCenter),
                    make_item(fmt_time(op.get("started_at")), tip=str(op.get("started_at") or "")),
                    make_item(mode_label(op.get("mode")), align=Qt.AlignCenter, tip=str(op.get("mode") or "")),
                    make_item(op_status_label(status), align=Qt.AlignCenter, color=status_color, tip=status),
                    make_item(fmt_bytes(op.get("planned_bytes")), align=Qt.AlignRight | Qt.AlignVCenter),
                    make_item(fmt_bytes(op.get("executed_bytes")), align=Qt.AlignRight | Qt.AlignVCenter, bold=True),
                    make_item(fmt_bytes(freed) if freed is not None else "—", align=Qt.AlignRight | Qt.AlignVCenter, bold=(freed is not None)),
                    make_item(shorten_middle(manifest or "—", 44), tip=manifest or "（无隔离清单）"),
                ]
            )
        self.ops_table.blockSignals(True)
        fill_table(self.ops_table, rows)
        self.ops_table.blockSignals(False)
        self.count_label.setText(f"共 {len(rows)} 条")
        if rows:
            target_row = 0
            if prev is not None:
                for i, op in enumerate(self._ops):
                    if op.get("id") == prev:
                        target_row = i
                        break
            self.ops_table.selectRow(target_row)
            self._on_op_selected()
            if not self.status_label.text() and not self._busy:
                self._set_status("选择一条操作记录可查看逐文件明细；隔离区操作可恢复或永久清除。", "muted")
        else:
            fill_table(self.items_table, [])
            self.items_title.setText("选择上方操作查看明细")
            self._update_buttons()
            if not self._busy:
                self._set_status(
                    "还没有操作记录。到「清理中心」执行一次清理后，这里会显示可恢复的隔离区操作与实测释放。",
                    "muted",
                )

    def on_show(self) -> None:
        self.refresh()


# --------------------------------------------------------------------------- 8) 知识库
class RuleVersionsDialog(QDialog):
    """规则版本列表 + 回滚对话框（用户显式操作才弹出）。"""

    def __init__(self, parent: QWidget, rule_store: Any, on_changed: Any):
        super().__init__(parent)
        self.rule_store = rule_store
        self.on_changed = on_changed
        self._versions: list[dict] = []
        self.setWindowTitle("规则版本与回滚")
        self.resize(680, 440)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        layout.addWidget(
            make_label(
                "每次导入规则包前，DiskLens 会自动把当时的用户规则备份为一个版本（包括空基线）。"
                "回滚会把用户规则整体恢复为该版本的快照；回滚操作同样写入历史。",
                "muted",
                wrap=True,
            )
        )
        self.table = make_table(["版本", "备份时间", "规则数"], stretch_cols=(0,))
        self.table.setMinimumHeight(240)
        self.table.itemSelectionChanged.connect(self._update_buttons)
        layout.addWidget(self.table, 1)
        self.status_label = make_label("", "muted", wrap=True)
        layout.addWidget(self.status_label)

        btns = QHBoxLayout()
        self.btn_rollback = make_button("回滚到所选版本", "danger", enabled=False)
        self.btn_rollback.clicked.connect(self._rollback)
        btns.addWidget(self.btn_rollback)
        self.btn_refresh = make_button("刷新")
        self.btn_refresh.clicked.connect(self.load_versions)
        btns.addWidget(self.btn_refresh)
        btns.addStretch(1)
        btn_close = make_button("关闭")
        btn_close.clicked.connect(self.accept)
        btns.addWidget(btn_close)
        layout.addLayout(btns)
        self.load_versions()

    def load_versions(self) -> None:
        try:
            versions = self.rule_store.list_versions()
        except Exception as exc:
            self._versions = []
            fill_table(self.table, [])
            self.status_label.setText(f"读取版本列表失败：{exc}")
            self._set_status_role("errorText")
            self._update_buttons()
            return
        self._versions = list(versions)
        rows = []
        for v in self._versions:
            if not isinstance(v, dict):
                rows.append([make_item(str(v)), make_item("—"), make_item("—")])
                continue
            vid = str(v.get("version_id") or v.get("id") or v.get("version") or v.get("name") or "")
            when = v.get("created_at") or v.get("time") or v.get("at") or ""
            count = v.get("rule_count")
            if count is None:
                count = v.get("count")
            rows.append(
                [
                    make_item(vid, tip=vid),
                    make_item(fmt_time(when), tip=str(when)),
                    make_item(fmt_int(count) if count is not None else "—", align=Qt.AlignRight | Qt.AlignVCenter),
                ]
            )
        self.table.blockSignals(True)
        fill_table(self.table, rows)
        self.table.blockSignals(False)
        if rows:
            self.table.selectRow(0)
            self._set_status_role("muted")
            self.status_label.setText(f"共 {len(rows)} 个历史版本（新 → 旧）。")
        else:
            self._set_status_role("muted")
            self.status_label.setText("还没有可回滚的历史版本。导入规则包前会自动备份当前用户规则作为初始版本。")
        self._update_buttons()

    def _set_status_role(self, role: str) -> None:
        _set_role_if_changed(self.status_label, role)

    def _update_buttons(self) -> None:
        row = self.table.currentRow()
        self.btn_rollback.setEnabled(0 <= row < len(self._versions) and isinstance(self._versions[row], dict))

    def _rollback(self) -> None:
        row = self.table.currentRow()
        if not (0 <= row < len(self._versions)):
            return
        v = self._versions[row]
        vid = str(v.get("version_id") or v.get("id") or v.get("version") or v.get("name") or "")
        if not vid:
            _warn(self, "回滚失败", "该版本缺少版本号，无法回滚。")
            return
        text = (
            f"回滚到版本 {vid}？\n\n"
            f"备份时间：{fmt_time(v.get('created_at') or v.get('time') or v.get('at'))}\n"
            f"规则数：{fmt_int(v.get('rule_count') if v.get('rule_count') is not None else v.get('count'))}\n\n"
            "用户规则目录会被整体替换为该版本的内容（内置规则不受影响）。"
        )
        if not _confirm(self, "确认回滚规则", text, default_no=True):
            return
        try:
            res = self.rule_store.rollback(vid)
        except Exception as exc:
            self._set_status_role("errorText")
            self.status_label.setText(f"回滚失败：{exc}")
            _warn(self, "回滚失败", f"版本 {vid} 回滚失败（现有用户规则未被改动）：\n{exc}")
            return
        restored = None
        if isinstance(res, dict):
            for key in ("restored", "count", "rules", "imported"):
                if isinstance(res.get(key), int):
                    restored = res[key]
                    break
        msg = f"已回滚到版本 {vid}" + (f"：恢复 {restored} 条用户规则。" if restored is not None else "。")
        self.load_versions()
        self._set_status_role("successText")
        self.status_label.setText(msg)
        try:
            self.on_changed()
        except Exception:
            pass
        _info(self, "回滚完成", msg)


class RulesPage(BasePage):
    page_key = "rules"
    page_title = "知识库"
    page_subtitle = "软件资源规则库：内置规则 + 用户规则（同 ID 覆盖）；可导入 / 导出规则包，查看版本并回滚。"

    def __init__(self, main_window: "Any"):
        super().__init__(main_window)
        self._rules: list[Rule] = []

        top_card, top_lay = make_card(16, 10)
        row1 = QHBoxLayout()
        row1.setSpacing(10)
        self.count_label = make_label("内置 — 条 + 用户 — 条", "sectionTitle")
        row1.addWidget(self.count_label)
        row1.addStretch(1)
        self.btn_import = make_button("导入规则包…", "primary")
        self.btn_import.clicked.connect(self._import_clicked)
        row1.addWidget(self.btn_import)
        self.btn_export = make_button("导出规则包…")
        self.btn_export.clicked.connect(self._export_clicked)
        row1.addWidget(self.btn_export)
        self.btn_versions = make_button("版本与回滚")
        self.btn_versions.clicked.connect(self._versions_clicked)
        row1.addWidget(self.btn_versions)
        self.btn_refresh = make_button("刷新")
        self.btn_refresh.clicked.connect(self.refresh)
        row1.addWidget(self.btn_refresh)
        top_lay.addLayout(row1)
        self.user_dir_label = make_label("", "hint", wrap=True, selectable=True)
        top_lay.addWidget(self.user_dir_label)
        self.status_label = make_label("", "muted", wrap=True)
        self.status_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        top_lay.addWidget(self.status_label)
        self.body.addWidget(top_card)

        rules_card, rules_lay = make_card(16, 10)
        rh = QHBoxLayout()
        rh.addWidget(make_label("规则列表", "sectionTitle"))
        rh.addStretch(1)
        self.list_hint = make_label("", "hint")
        rh.addWidget(self.list_hint)
        rules_lay.addLayout(rh)
        self.rules_table = make_table(
            ["规则 ID", "软件", "标题", "风险", "清理方式", "置信度", "说明"],
            stretch_cols=(2, 6),
            widths={0: 150, 1: 130, 3: 58, 4: 82, 5: 60},
        )
        self.rules_table.setMinimumHeight(420)
        rules_lay.addWidget(self.rules_table)
        self.body.addWidget(rules_card)
        self.body.addStretch(1)

        self._user_dir_text = ""

    # ------------------------------------------------------------------ 数据
    def refresh(self) -> None:
        if self._shutting_down:
            return
        app_dir = paths.app_data_dir()
        try:
            from ..kb.loader import all_builtin_rules, load_active_rules_with_errors
            from ..kb.store import RuleStore

            builtin = all_builtin_rules()
            active, errors = load_active_rules_with_errors(app_dir)
            rs = RuleStore(app_dir)
            user_dir = rs.user_rules_dir
            try:
                user_count = len([p for p in user_dir.glob("*.json") if p.is_file()])
            except OSError:
                user_count = 0
        except Exception as exc:
            self._rules = []
            fill_table(self.rules_table, [])
            self.count_label.setText("内置 — 条 + 用户 — 条")
            self.list_hint.setText("")
            self._set_status(f"读取规则库失败：{exc}", "error")
            return
        self._rules = list(active)
        self.count_label.setText(f"内置 {len(builtin)} 条 + 用户 {user_count} 条（启用 {len(active)} 条）")
        self.list_hint.setText(f"共启用 {len(active)} 条 · 同 ID 用户规则覆盖内置规则")
        self.user_dir_label.setText(
            f"用户规则目录：{user_dir}\n应用数据目录：{app_dir}（同 ID 用户规则覆盖内置规则；也可直接放入 JSON 规则文件）"
        )
        rows = []
        for r in active:
            notes_src = r.notes or r.purpose or ""
            tip_parts = [
                f"规则 ID：{r.id}",
                f"软件：{r.software_name}（{r.software_id}）",
                f"标题：{r.title}",
                f"风险：{risk_text(r.risk)}（默认动作：{risk_default_action(r.risk)}）",
                f"清理方式：{method_label(r.cleanup_method)}（cleanup_method = {r.cleanup_method}）",
                f"置信度：{confidence_label(r.confidence)}（{r.confidence}）",
            ]
            if r.purpose:
                tip_parts.append(f"用途：{r.purpose}")
            if r.regenerability:
                tip_parts.append(f"可再生产性：{r.regenerability}")
            if r.cleanup_impact:
                tip_parts.append(f"清理影响：{r.cleanup_impact}")
            if r.recommended_action:
                tip_parts.append(f"建议操作：{r.recommended_action}")
            if r.verify:
                tip_parts.append(f"验证：{r.verify}")
            if r.notes:
                tip_parts.append(f"说明：{r.notes}")
            if r.patterns:
                tip_parts.append("匹配模式：" + "；".join(str(p) for p in r.patterns[:6]))
            tip = "\n".join(tip_parts)
            conf = str(r.confidence or "")
            conf_color = {"high": "#15803D", "medium": "#B45309", "low": COLORS["text_secondary"]}.get(
                conf, COLORS["text_secondary"]
            )
            method_cell = make_item(method_label(r.cleanup_method), align=Qt.AlignCenter, tip=tip)
            rows.append(
                [
                    make_item(r.id, tip=tip),
                    make_item(r.software_name, tip=tip),
                    make_item(r.title, tip=tip),
                    risk_item(r.risk),
                    method_cell,
                    make_item(confidence_label(conf), align=Qt.AlignCenter, color=conf_color, tip=tip),
                    make_item(truncate(notes_src, 70), tip=tip),
                ]
            )
        fill_table(self.rules_table, rows)
        if errors:
            text = f"已加载 {len(active)} 条规则；有 {len(errors)} 个用户规则文件无效被跳过：" + "；".join(str(e) for e in errors)
            self._set_status(truncate(text, 400), "warning")
        else:
            self._set_status(f"规则库已加载：内置 {len(builtin)} 条 + 用户规则文件 {user_count} 个（启用 {len(active)} 条）。", "muted")

    # ------------------------------------------------------------------ 导入 / 导出
    def _import_clicked(self) -> None:
        start_dir = str(paths.app_data_dir())
        path, _sel = QFileDialog.getOpenFileName(
            self, "导入规则包", start_dir, "规则包 (*.json);;所有文件 (*)"
        )
        if not path:
            return
        try:
            from ..kb.store import RuleStore

            res = RuleStore(paths.app_data_dir()).import_pack(path)
        except Exception as exc:
            err_text = str(exc)
            self._set_status(f"导入失败（未改动任何规则）：{truncate(err_text, 200)}", "error")
            _warn(self, "导入失败", f"规则包未能导入（未修改任何现有规则）：\n\n{err_text[:2500]}")
            return
        n = res.get("imported") if isinstance(res, dict) else None
        vid = res.get("version_id") if isinstance(res, dict) else None
        msg = "规则包导入成功"
        if n is not None:
            msg += f"：{n} 条规则"
        msg += "。"
        if vid:
            msg += f"\n导入前的用户规则已备份为版本 {vid}，可在「版本与回滚」恢复。"
        self.refresh()
        self._set_status(msg.replace("\n", " "), "success")
        _info(self, "导入成功", msg)

    def _export_clicked(self) -> None:
        default_name = str(Path.home() / "disklens-rules-pack.json")
        path, _sel = QFileDialog.getSaveFileName(
            self, "导出规则包", default_name, "规则包 (*.json);;所有文件 (*)"
        )
        if not path:
            return
        try:
            from ..kb.store import RuleStore

            pack = RuleStore(paths.app_data_dir()).export_pack()
            out_path = Path(path)
            if out_path.suffix.lower() != ".json":
                out_path = out_path.with_name(out_path.name + ".json")
            out_path.write_text(json.dumps(pack, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except Exception as exc:
            self._set_status(f"导出失败：{truncate(str(exc), 200)}", "error")
            _warn(self, "导出失败", f"无法导出规则包：\n{exc}")
            return
        rules_n = len(pack.get("rules", [])) if isinstance(pack, dict) else 0
        msg = f"已导出 {rules_n} 条规则到：\n{out_path}"
        self._set_status(msg.replace("\n", " "), "success")
        _info(self, "导出成功", msg)

    def _versions_clicked(self) -> None:
        try:
            from ..kb.store import RuleStore

            rs = RuleStore(paths.app_data_dir())
            dlg = RuleVersionsDialog(self, rs, self.refresh)
            dlg.exec()
            self.refresh()
        except Exception as exc:
            self._set_status(f"打开版本与回滚失败：{truncate(str(exc), 200)}", "error")
            _warn(self, "版本与回滚", f"无法打开版本与回滚：\n{exc}")


__all__ = [
    "AnalyzePage",
    "BasePage",
    "CleanupPage",
    "DuplicatesPage",
    "HistoryPage",
    "OperationsPage",
    "OverviewPage",
    "PAGE_KEYS",
    "PAGE_TITLES",
    "RuleVersionsDialog",
    "RulesPage",
    "SoftwarePage",
    "fixed_drives",
    "snapshot_display",
]
