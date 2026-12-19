"""DiskLens 图形界面入口：QApplication + MainWindow。

启动：``python -m disklens gui`` 或 ``disklens-gui``（``disklens.ui.app:main``）。
--db PATH 可覆盖数据库路径；数据目录遵循 ``paths.app_data_dir()``（支持 DISKLENS_DATA_DIR）。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .. import paths
from ..core.db import Store
from ..core.models import Candidate
from .pages import (
    PAGE_KEYS,
    PAGE_TITLES,
    AnalyzePage,
    BasePage,
    CleanupPage,
    DuplicatesPage,
    HistoryPage,
    OperationsPage,
    OverviewPage,
    RulesPage,
    SoftwarePage,
)
from .theme import apply_theme
from .workers import BaseWorker

WINDOW_TITLE = "DiskLens 盘镜 — 离线磁盘空间管理器"

_PAGE_CLASSES: list[type[BasePage]] = [
    OverviewPage,
    AnalyzePage,
    DuplicatesPage,
    SoftwarePage,
    HistoryPage,
    CleanupPage,
    OperationsPage,
    RulesPage,
]


class MainWindow(QMainWindow):
    """主窗口：左侧深色导航（8 项）+ 右侧浅色内容区（QStackedWidget）。"""

    def __init__(self, db_path: str | Path | None = None, parent: QWidget | None = None):
        super().__init__(parent)
        self.is_closing = False
        self._store_closed = False
        self._workers: set[BaseWorker] = set()
        self.extra_candidates: list[Candidate] = []

        self.db_path = str(db_path) if db_path is not None else str(paths.default_db_path())
        if self.db_path != ":memory:":
            try:
                Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
        self.store = Store(self.db_path)

        self.setWindowTitle(WINDOW_TITLE)
        self.resize(1280, 820)
        self.setMinimumSize(1024, 680)

        root = QWidget()
        root.setObjectName("Root")
        root_layout = QHBoxLayout(root)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)
        root_layout.addWidget(self._build_sidebar())

        self.stack = QStackedWidget()
        self.stack.setObjectName("ContentStack")
        self.pages: list[BasePage] = []
        for cls in _PAGE_CLASSES:
            page = cls(self)
            self.pages.append(page)
            self.stack.addWidget(page)
        self.page_by_key: dict[str, BasePage] = {page.page_key: page for page in self.pages}
        root_layout.addWidget(self.stack, 1)
        self.setCentralWidget(root)

        self.statusBar().showMessage("就绪 · 本地离线运行，数据不会离开本机")

        self.nav.currentRowChanged.connect(self._on_nav_changed)
        overview = self.page_by_key["overview"]
        overview.request_scan.connect(self._on_request_scan)

        # 初始填充：任何一页出错都不影响窗口启动
        self.nav.setCurrentRow(0)
        self._initial_refresh()

    # ------------------------------------------------------------------ 侧栏
    def _build_sidebar(self) -> QWidget:
        side = QWidget()
        side.setObjectName("Sidebar")
        side.setFixedWidth(216)
        layout = QVBoxLayout(side)
        layout.setContentsMargins(12, 22, 12, 14)
        layout.setSpacing(0)

        title = QLabel("DiskLens 盘镜")
        title.setObjectName("SidebarTitle")
        layout.addWidget(title)
        subtitle = QLabel("离线磁盘空间管理器")
        subtitle.setObjectName("SidebarSub")
        layout.addWidget(subtitle)
        layout.addSpacing(24)

        section = QLabel("导航")
        section.setObjectName("SidebarSection")
        section.setContentsMargins(8, 0, 0, 6)
        layout.addWidget(section)

        self.nav = QListWidget()
        self.nav.setObjectName("NavList")
        self.nav.setFocusPolicy(Qt.NoFocus)
        self.nav.setCursor(Qt.PointingHandCursor)
        self.nav.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.nav.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        for title_text in PAGE_TITLES:
            item = QListWidgetItem(title_text)
            item.setSizeHint(QSize(0, 40))
            item.setToolTip(f"切换到「{title_text}」")
            self.nav.addItem(item)
        layout.addWidget(self.nav, 1)
        layout.addSpacing(10)

        foot1 = QLabel(f"v{paths.app_version()} · 本地离线")
        foot1.setObjectName("SidebarFoot")
        layout.addWidget(foot1)
        foot2 = QLabel("只读扫描 · 清理留痕 · 默认隔离区可恢复")
        foot2.setObjectName("SidebarFoot")
        foot2.setWordWrap(True)
        foot2.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        layout.addWidget(foot2)
        return side

    # ------------------------------------------------------------------ 导航
    def _on_nav_changed(self, row: int) -> None:
        if row < 0 or row >= self.stack.count():
            return
        self.stack.setCurrentIndex(row)
        page = self.pages[row] if row < len(self.pages) else None
        if page is not None and not self.is_closing:
            try:
                page.on_show()
            except Exception as exc:  # noqa: BLE001 - 页面错误不能拖垮窗口
                self.set_status(f"「{page.page_title}」刷新失败：{exc}")

    def switch_page(self, index: int) -> None:
        """切换到第 index 页（0..7），并触发该页 on_show()。"""
        if not (0 <= int(index) < self.stack.count()):
            return
        index = int(index)
        if self.nav.currentRow() != index:
            self.nav.setCurrentRow(index)  # 触发 _on_nav_changed
        else:
            self.stack.setCurrentIndex(index)
            page = self.pages[index]
            if not self.is_closing:
                try:
                    page.on_show()
                except Exception as exc:  # noqa: BLE001
                    self.set_status(f"「{page.page_title}」刷新失败：{exc}")

    # ------------------------------------------------------------------ 工作线程登记
    def register_worker(self, worker: BaseWorker) -> None:
        self._workers.add(worker)

        def _drop(*_args: Any) -> None:
            self._workers.discard(worker)

        worker.finished.connect(_drop)
        worker.failed.connect(_drop)
        worker.cancelled.connect(_drop)

    def running_workers(self) -> int:
        return sum(1 for w in list(self._workers) if w.isRunning())

    # ------------------------------------------------------------------ 页面间协作
    def add_extra_candidates(self, candidates: list[Candidate]) -> tuple[int, int]:
        """把手动加入的候选并入清理中心草稿（按 id 去重）；返回 (新增, 已存在)。"""
        existing = {c.id for c in self.extra_candidates}
        added = 0
        existed = 0
        for cand in candidates or []:
            if cand is None:
                continue
            cid = getattr(cand, "id", None)
            if cid in existing:
                existed += 1
                continue
            self.extra_candidates.append(cand)
            existing.add(cid)
            added += 1
        return added, existed

    def _on_request_scan(self, root: str) -> None:
        self.switch_page(1)
        analyze = self.page_by_key.get("analyze")
        if analyze is not None:
            analyze.start_scan(root)

    def refresh_page(self, key: str) -> None:
        page = self.page_by_key.get(key)
        if page is None or self.is_closing:
            return
        try:
            page.refresh()
        except Exception as exc:  # noqa: BLE001
            self.set_status(f"「{page.page_title}」刷新失败：{exc}")

    def set_status(self, text: str) -> None:
        try:
            self.statusBar().showMessage(str(text)[:300])
        except Exception:
            pass

    # ------------------------------------------------------------------ 初始化与关闭
    def _initial_refresh(self) -> None:
        for page in self.pages:
            try:
                page.refresh()
            except Exception as exc:  # noqa: BLE001 - 零快照 / 数据损坏也要能启动
                self.set_status(f"「{page.page_title}」初始化失败：{exc}")

    def _close_store(self) -> None:
        if self._store_closed:
            return
        self._store_closed = True
        try:
            self.store.close()
        except Exception:
            pass

    def closeEvent(self, event) -> None:  # noqa: N802
        self.is_closing = True
        pages = list(getattr(self, "pages", []))
        for page in pages:
            try:
                page.shutdown()
            except Exception:
                pass
        workers = list(getattr(self, "_workers", set()))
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
        try:
            self._workers.clear()
        except Exception:
            pass
        self._close_store()
        event.accept()
        try:
            super().closeEvent(event)
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    """GUI 入口：创建 QApplication、应用主题、显示主窗口并进入事件循环。"""
    parser = argparse.ArgumentParser(prog="disklens-gui", description="DiskLens 盘镜 · 离线开源磁盘空间管理器")
    parser.add_argument("--db", default=None, help="覆盖数据库文件路径（默认使用应用数据目录下的 disklens.db）")
    args, _unknown = parser.parse_known_args(list(argv) if argv is not None else None)

    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1] or ["disklens"])
    app.setApplicationName("DiskLens")
    app.setApplicationDisplayName("DiskLens 盘镜")
    app.setOrganizationName("DiskLens")
    apply_theme(app)

    window = MainWindow(db_path=args.db)
    window.show()
    return int(app.exec())


__all__ = ["MainWindow", "WINDOW_TITLE", "main", "PAGE_KEYS"]

if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
