"""Offscreen smoke tests for the DiskLens PySide6 desktop UI.

Contract: docs/architecture.md §4.11.
* QApplication + MainWindow 在 ``QT_QPA_PLATFORM=offscreen`` 下能启动（含零快照的全新数据库）。
* 八个页面齐全；有夹具数据时各表格被合理填充。
* TreemapWidget 手工布局、绘制到 QPixmap、悬停 / 点击信号、空数据与极小矩形都不崩。
* 后台 worker（扫描 / 方案 / 执行 / 恢复）走真实 QThread 路径并可等待完成。
* 所有会弹窗的按钮路径都在测试里用页面模块的 _info/_warn/_confirm 替身拦截，不出现模态阻塞。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

os.environ["QT_QPA_PLATFORM"] = "offscreen"


# --------------------------------------------------------------------------- fixtures / helpers
@pytest.fixture(scope="session")
def qapp():
    from PySide6.QtWidgets import QApplication

    from disklens.ui.theme import apply_theme

    app = QApplication.instance() or QApplication(["disklens-ui-test"])
    apply_theme(app)
    return app


def pump(app, seconds: float = 0.05) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.005)


def wait_until(app, predicate, timeout: float = 30.0, interval: float = 0.01) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if predicate():
            return True
        time.sleep(interval)
    app.processEvents()
    return bool(predicate())


def _write_bytes(path: Path, size: int, fill: bytes = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((fill * (size // len(fill) + 1))[:size])


def _make_probe_rule(root: Path) -> dict:
    return {
        "schema": "disklens.rule/v1",
        "id": "probe.cache",
        "software_id": "probeapp",
        "software_name": "ProbeApp",
        "title": "ProbeApp 缓存",
        "resource_type": "测试缓存",
        "purpose": "探针测试用缓存目录",
        "regenerability": "可重新生成",
        "cleanup_impact": "不影响已安装的程序",
        "recommended_action": "移入隔离区",
        "risk": "R0",
        "auto_clean": False,
        "confidence": "high",
        "patterns": [str(root / "cache")],
        "cleanup_method": "quarantine",
        "verify": "再次运行会重建缓存",
        "references": [],
        "notes": "探针规则：仅用于界面冒烟测试",
    }


def _build_tree(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _write_bytes(root / "docs" / "a.txt", 1000, b"a")
    _write_bytes(root / "docs" / "b.txt", 2000, b"b")
    _write_bytes(root / "docs" / "sub" / "c.txt", 3000, b"c")
    _write_bytes(root / "media" / "pic.bin", 50000, b"p")
    _write_bytes(root / "cache" / "x.dat", 40000, b"x")
    _write_bytes(root / "cache" / "y.dat", 15000, b"y")
    _write_bytes(root / "readme.md", 200, b"r")
    _write_bytes(root / "dup1.bin", 12000, b"d")
    _write_bytes(root / "dup2.bin", 12000, b"d")
    _write_bytes(root / "dup3.bin", 12000, b"d")


# --------------------------------------------------------------------------- 1) TreemapWidget
def test_treemap_widget_layout_paint_hover_click(qapp):
    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtTest import QTest

    from disklens.ui.widgets import TreemapWidget, squarify_rects

    node = {
        "name": "根",
        "rel_path": "",
        "bytes": 1000,
        "is_dir": True,
        "children": [
            {
                "name": "docs",
                "rel_path": "docs",
                "bytes": 500,
                "is_dir": True,
                "children": [
                    {"name": "a.txt", "rel_path": "docs/a.txt", "bytes": 300, "is_dir": False, "children": []},
                    {"name": "b.txt", "rel_path": "docs/b.txt", "bytes": 200, "is_dir": False, "children": []},
                ],
            },
            {"name": "media", "rel_path": "media", "bytes": 300, "is_dir": True, "children": []},
            {"name": "tiny.txt", "rel_path": "tiny.txt", "bytes": 1, "is_dir": False, "children": []},
            {
                "name": "其他 99 项",
                "rel_path": "",
                "bytes": 199,
                "is_dir": True,
                "aggregated": True,
                "children": [],
            },
            {"name": "zero", "rel_path": "zero", "bytes": 0, "is_dir": False, "children": []},
        ],
    }

    w = TreemapWidget()
    w.resize(640, 420)
    w.show()
    w.set_root_path("E:\\demo")
    w.set_data(node)
    qapp.processEvents()

    pix = w.grab()
    assert not pix.isNull()
    assert pix.width() == 640 and pix.height() == 420

    rects = w.layout_rects()
    kinds = {r["node"]["rel_path"]: r for r in rects if not r.get("aggregated")}
    assert "docs" in kinds and "media" in kinds
    # docs 内部被展开为子项，合计面积约等于 docs 自身面积
    docs_kids = [r for r in rects if r["node"]["rel_path"] in ("docs/a.txt", "docs/b.txt")]
    assert len(docs_kids) == 2
    docs_area = kinds["docs"]["w"] * kinds["docs"]["h"]
    kids_area = sum(r["w"] * r["h"] for r in docs_kids)
    assert abs(kids_area - docs_area) / docs_area < 0.05
    # 顶层面积之和约等于整个控件；全部矩形都在边界内且面积为正
    top = [r for r in rects if r["depth"] == 0]
    top_area = sum(r["w"] * r["h"] for r in top)
    assert abs(top_area - 640 * 420) / (640 * 420) < 0.01
    for r in rects:
        assert r["w"] > 0 and r["h"] > 0
        assert r["x"] >= -0.01 and r["y"] >= -0.01
        assert r["x"] + r["w"] <= 640 + 0.01
        assert r["y"] + r["h"] <= 420 + 0.01
    assert all(r["node"].get("name") != "zero" for r in rects)

    # 悬停：直接投递鼠标移动事件 → 悬停态 + tooltip 包含绝对路径与占比
    m = kinds["media"]
    cx, cy = m["x"] + m["w"] / 2, m["y"] + m["h"] / 2
    move = QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(cx, cy),
        QPointF(cx, cy),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    w.mouseMoveEvent(move)
    assert w._hover >= 0
    assert "E:\\demo" in w.toolTip()
    assert "media" in w.toolTip()
    assert "%" in w.toolTip()
    w.leaveEvent(QEvent(QEvent.Type.Leave))
    assert w._hover == -1
    assert w.toolTip() == ""

    # 点击普通色块 → clicked(rel_path)；点击聚合色块 → 不发出信号
    emitted: list[str] = []
    w.clicked.connect(emitted.append)
    QTest.mouseClick(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(int(cx), int(cy)))
    assert emitted == ["media"], emitted
    agg = next(r for r in rects if r.get("aggregated"))
    ax, ay = agg["x"] + min(agg["w"] / 2, 3.0), agg["y"] + min(agg["h"] / 2, 3.0)
    QTest.mouseClick(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(int(ax), int(ay)))
    assert emitted == ["media"], emitted

    # 极小尺寸 / 空数据 / 全部零字节：绘制不崩
    for wd, ht in ((40, 30), (8, 8), (1200, 24)):
        w.resize(wd, ht)
        w._dirty = True
        assert not w.grab().isNull()
    w.resize(640, 420)
    w.set_data(None)
    w._dirty = True
    assert not w.grab().isNull()
    w.set_data({"name": "空", "rel_path": "", "bytes": 0, "is_dir": True, "children": []})
    w._dirty = True
    assert not w.grab().isNull()
    assert w.layout_rects() == []

    # 纯布局函数：空输入 / 非正面积
    assert squarify_rects([], 0, 0, 100, 100) == []
    assert squarify_rects([{"bytes": 0}], 0, 0, 100, 100) == []
    w.close()


# --------------------------------------------------------------------------- 2) 零快照启动
def test_mainwindow_zero_snapshots(qapp, tmp_path, monkeypatch):
    from disklens.ui.app import WINDOW_TITLE, MainWindow
    from disklens.ui.pages import PAGE_KEYS, PAGE_TITLES

    monkeypatch.setenv("DISKLENS_DATA_DIR", str(tmp_path / "appdata"))
    monkeypatch.setenv("DISKLENS_VENDOR_DIR", str(tmp_path / "no-vendor"))

    win = MainWindow(db_path=tmp_path / "empty.db")
    try:
        assert win.windowTitle() == WINDOW_TITLE == "DiskLens 盘镜 — 离线磁盘空间管理器"
        assert len(win.pages) == 8
        assert win.stack.count() == 8
        assert [p.page_key for p in win.pages] == PAGE_KEYS
        assert [win.nav.item(i).text() for i in range(win.nav.count())] == PAGE_TITLES
        win.show()
        pump(qapp, 0.05)
        for i in range(8):
            win.switch_page(i)
            pump(qapp, 0.03)
            assert win.stack.currentIndex() == i
            assert win.nav.currentRow() == i

        # 各页在零快照下给出引导性中文空状态，不抛异常
        overview = win.page_by_key["overview"]
        analyze = win.page_by_key["analyze"]
        software = win.page_by_key["software"]
        history = win.page_by_key["history"]
        cleanup = win.page_by_key["cleanup"]
        operations = win.page_by_key["operations"]
        rules = win.page_by_key["rules"]

        assert overview.snap_main.text() == "还没有快照"
        assert overview.vol_grid.count() >= 1
        assert "查重引擎" in overview.engine_label.text()
        assert analyze.current_snapshot_id is None
        assert analyze.top_table.rowCount() == 0
        assert "还没有快照" in analyze.scan_status.text()
        assert analyze.treemap.node() is None
        assert "还没有快照" in software.status_label.text()
        assert not software.btn_analyze.isEnabled()
        assert "还没有快照" in history.status_label.text()
        assert not history.btn_compare.isEnabled()
        assert "还没有快照" in cleanup.status_label.text()
        assert not cleanup.btn_generate.isEnabled()
        assert not cleanup.chk_dup.isEnabled()
        assert "还没有操作记录" in operations.status_label.text()
        assert operations.ops_table.rowCount() == 0
        assert rules.rules_table.rowCount() >= 20  # 内置规则与快照无关
        assert "内置" in rules.count_label.text()

        for page in win.pages:
            win.switch_page(PAGE_KEYS.index(page.page_key))
            pump(qapp, 0.02)
            assert not page.grab().isNull()
        pix = win.grab()
        assert not pix.isNull() and pix.width() == 1280 and pix.height() == 820
    finally:
        win.close()
        pump(qapp, 0.05)
    assert win.running_workers() == 0
    assert win._store_closed is True


# --------------------------------------------------------------------------- 3) 夹具数据全页面
def test_mainwindow_pages_with_fixture(qapp, tmp_path, monkeypatch):
    from PySide6.QtCore import Qt

    import disklens.ui.pages as pages_mod
    from disklens import paths as dl_paths
    from disklens.core.db import Store
    from disklens.core.models import DuplicateFile, DuplicateGroup, DupRun
    from disklens.core.scan import scan
    from disklens.kb.loader import all_builtin_rules
    from disklens.kb.store import RuleStore
    from disklens.ui.app import MainWindow

    appdata = tmp_path / "appdata"
    monkeypatch.setenv("DISKLENS_DATA_DIR", str(appdata))
    monkeypatch.setenv("DISKLENS_VENDOR_DIR", str(tmp_path / "no-vendor"))
    root = tmp_path / "root"
    _build_tree(root)

    # ---- 弹窗替身：测试期间不出现模态阻塞，同时记录调用
    infos: list[tuple[str, str]] = []
    warns: list[tuple[str, str]] = []
    confirms: list[tuple[str, str]] = []

    def _fake_confirm(parent, title, text, *, default_no=True):
        confirms.append((title, text))
        return True

    monkeypatch.setattr(pages_mod, "_confirm", _fake_confirm)
    monkeypatch.setattr(pages_mod, "_info", lambda parent, title, text: infos.append((title, text)))
    monkeypatch.setattr(pages_mod, "_warn", lambda parent, title, text: warns.append((title, text)))

    class _DummyInputDialog:
        @staticmethod
        def getItem(*args, **kwargs):
            return ("隔离区（可恢复）", True)

    monkeypatch.setattr(pages_mod, "QInputDialog", _DummyInputDialog)

    # ---- 夹具：两次真实扫描 + 用户规则 + 一条查重记录 + 一条手工操作记录
    dbpath = tmp_path / "ui.db"
    store = Store(dbpath)
    r1 = scan(store, str(root))
    assert r1.status == "complete" and r1.snapshot_id == 1

    (root / "readme.md").unlink()
    _write_bytes(root / "new.bin", 9000, b"n")
    _write_bytes(root / "docs" / "a.txt", 4000, b"a")
    r2 = scan(store, str(root))
    assert r2.status == "complete" and r2.snapshot_id == 2

    pack = tmp_path / "pack.json"
    pack.write_text(json.dumps({"rules": [_make_probe_rule(root)]}, ensure_ascii=False), encoding="utf-8")
    imp = RuleStore(dl_paths.app_data_dir()).import_pack(pack)
    assert imp.get("imported") == 1

    dup_files = [DuplicateFile(str(root / f"dup{i}.bin"), 12000, 1000 + i) for i in (1, 2, 3)]
    dup_group = DuplicateGroup(digest="deadbeef" * 8, size_bytes=12000, files=dup_files, reclaimable_bytes=24000)
    dup_run = DupRun(
        run_id="runprobe123456",
        scope=[str(root)],
        groups=[dup_group],
        created_at="2026-12-19T23:00:00+08:00",
    )
    store.save_duplicate_groups(dup_run)

    old_op = store.create_operation("quarantine", planned_bytes=55000, volume_key="probe")
    store.add_operation_item(
        old_op, path=str(root / "cache" / "x.dat"), bytes=40000, status="done", risk="R0", rule_id="probe.cache"
    )
    store.add_operation_item(
        old_op,
        path=str(root / "cache" / "y.dat"),
        bytes=15000,
        status="failed",
        error="destination exists",
        risk="R0",
        rule_id="probe.cache",
    )
    store.update_operation(
        old_op,
        status="partial",
        executed_bytes=40000,
        freed_measured=0,
        manifest_path=str(tmp_path / "manifest-old.json"),
        finished_at="2026-12-19T23:00:05+08:00",
    )
    store.close()

    win = MainWindow(db_path=dbpath)
    try:
        win.show()
        pump(qapp, 0.1)

        # ---------------- 总览
        overview = win.page_by_key["overview"]
        assert len(win.pages) == 8
        assert overview.vol_grid.count() >= 1
        assert "去重后占用" in overview.snap_main.text()
        assert "快照 #2" in overview.snap_detail.text()
        assert str(appdata) in overview.data_label.text()
        assert "Czkawka" in overview.engine_label.text()

        # ---------------- 空间分析
        analyze = win.page_by_key["analyze"]
        assert analyze.current_snapshot_id == 2
        assert analyze.top_table.rowCount() == 10
        assert analyze.dir_table.rowCount() == 4
        node = analyze.treemap.node()
        assert node is not None and node["rel_path"] == ""
        assert len(analyze.treemap.layout_rects()) >= 4
        assert analyze.top_hint.text().endswith("个文件")
        assert analyze.top_table.horizontalHeaderItem(0).text() == "名称"
        assert analyze.dir_table.horizontalHeaderItem(0).text() == "目录"
        # 下钻 docs（树图点击）→ 面包屑增长 → 回到根
        analyze._on_treemap_clicked("docs")
        pump(qapp, 0.03)
        assert analyze.current_rel == "docs"
        assert analyze.treemap.node() is not None and analyze.treemap.node()["rel_path"] == "docs"
        assert analyze.crumb_layout.count() >= 4  # 根目录 › docs + stretch
        analyze._set_rel("")
        pump(qapp, 0.03)
        assert analyze.current_rel == ""
        analyze._set_rel("docs/sub")
        pump(qapp, 0.03)
        assert analyze.current_rel == "docs/sub"
        analyze._set_rel("")
        pump(qapp, 0.03)

        # ---------------- 重复文件
        dupes = win.page_by_key["duplicates"]
        win.switch_page(2)
        pump(qapp, 0.05)
        assert dupes.roots_edit.text() == str(root)  # 默认最近快照根路径
        assert dupes.history_table.rowCount() == 1
        dupes.history_table.selectRow(0)
        pump(qapp, 0.02)
        assert dupes.btn_load_run.isEnabled()
        dupes._load_selected_history()
        pump(qapp, 0.03)
        assert dupes.groups_table.rowCount() == 1
        assert dupes.files_table.rowCount() == 3
        assert "共 1 组" in dupes.summary_label.text()
        assert dupes.btn_add.isEnabled()
        assert dupes.files_table.item(0, 2).text().startswith("建议保留")
        dupes._add_candidates()
        pump(qapp, 0.03)
        assert len(win.extra_candidates) == 1
        assert infos and "已加入 1 项" in infos[-1][1]
        # 再次加入：去重，不重复追加
        dupes._add_candidates()
        pump(qapp, 0.03)
        assert len(win.extra_candidates) == 1
        assert "已加入 0 项" in infos[-1][1]

        # ---------------- 软件资源
        software = win.page_by_key["software"]
        win.switch_page(3)
        pump(qapp, 0.05)
        assert software.snap_combo.count() == 2
        software._analyze()
        pump(qapp, 0.05)
        assert software.software_table.rowCount() == 1
        assert software.software_table.item(0, 0).text() == "ProbeApp"
        assert software.detail_table.rowCount() == 1
        assert software.detail_table.item(0, 6).text().replace("/", "\\") == "cache"
        assert software.detail_table.item(0, 4).text() == "R0"
        assert "未归属空间" in software.unattributed_label.text()
        assert "分析完成" in software.status_label.text()

        # ---------------- 变化追踪
        history = win.page_by_key["history"]
        win.switch_page(4)
        pump(qapp, 0.05)
        assert history.vol_combo.count() == 1
        assert history.a_combo.count() == 2 and history.b_combo.count() == 2
        assert history.a_combo.currentData() == 1 and history.b_combo.currentData() == 2
        assert history.btn_compare.isEnabled()
        assert history.history_table.rowCount() == 2
        history._compare()
        pump(qapp, 0.05)
        assert history.card_delta.value_label.text().startswith("+")
        assert history.card_added.value_label.text().startswith("+")
        assert history.card_removed.value_label.text().startswith("-")
        assert history.grew_dirs_table.rowCount() >= 1
        assert history.grew_files_table.rowCount() >= 1
        assert history.added_files_table.rowCount() == 1
        assert history.removed_files_table.rowCount() == 1
        assert history.top_dirs_table.rowCount() >= 1
        assert history.added_files_table.item(0, 0).text() == "new.bin"
        assert history.removed_files_table.item(0, 0).text() == "readme.md"
        # 相同快照 → 温和提示、不崩
        history.b_combo.setCurrentIndex(history.b_combo.findData(1))
        history._compare()
        pump(qapp, 0.02)
        assert "不同的快照" in history.status_label.text()

        # ---------------- 知识库（先看规则列表；回滚放到最后）
        rules = win.page_by_key["rules"]
        win.switch_page(7)
        pump(qapp, 0.05)
        builtin_n = len(all_builtin_rules())
        assert builtin_n >= 20
        assert rules.rules_table.rowCount() == builtin_n + 1
        assert f"内置 {builtin_n} 条 + 用户 1 条" in rules.count_label.text()
        assert str(dl_paths.user_rules_dir()) in rules.user_dir_label.text()
        rule_ids = [rules.rules_table.item(r, 0).text() for r in range(rules.rules_table.rowCount())]
        assert "probe.cache" in rule_ids
        probe_row = rule_ids.index("probe.cache")
        assert rules.rules_table.item(probe_row, 3).text() == "R0"
        assert rules.rules_table.item(probe_row, 4).text() == "隔离区"

        # ---------------- 清理中心：生成三档方案（真实 PlanWorker 线程）
        cleanup = win.page_by_key["cleanup"]
        win.switch_page(5)
        pump(qapp, 0.08)
        assert cleanup.chk_dup.isEnabled() and cleanup.chk_dup.isChecked()
        assert cleanup.btn_generate.isEnabled()
        assert len(win.extra_candidates) == 1
        cleanup._generate()
        assert wait_until(qapp, lambda: not cleanup._busy, timeout=30.0), "PlanWorker 超时"
        pump(qapp, 0.05)
        assert warns == [], warns
        assert len(cleanup._plans) == 3
        assert [p.label for p in cleanup._plans] == ["保守方案", "均衡方案", "深度方案"]
        assert len(cleanup._plan_buttons) == 3
        conservative = cleanup._plans[0]
        assert conservative.items and all(c.risk == "R0" for c in conservative.items)
        assert cleanup.items_table.rowCount() == len(conservative.items)
        first = cleanup.items_table.item(0, 0)
        assert bool(first.flags() & Qt.ItemIsUserCheckable)
        assert first.checkState() == Qt.Checked
        assert cleanup.btn_execute.isEnabled()
        assert cleanup.explanation.toPlainText().strip() != ""
        # 均衡方案包含 R2（重复候选）且默认勾选；同一重复候选即使手动加入过也不重复
        cleanup._select_plan(1)
        pump(qapp, 0.03)
        assert cleanup.items_table.rowCount() == len(cleanup._plans[1].items)
        risks = [cleanup.items_table.item(r, 1).text() for r in range(cleanup.items_table.rowCount())]
        assert "R2" in risks
        assert risks.count("R2") == 1
        selected = cleanup._selected_candidates()
        assert selected and all(c.risk in ("R0", "R1", "R2") for c in selected)
        assert cleanup.items_table.item(0, 3).text() in ("隔离区", "回收站", "永久删除", "原生工具", "仅信息")
        assert "已选" in cleanup.selection_label.text()

        # 回到保守方案并执行（隔离区模式，真实 ExecuteWorker）
        cleanup._select_plan(0)
        pump(qapp, 0.03)
        cleanup._execute_clicked()
        assert wait_until(qapp, lambda: not cleanup._busy, timeout=30.0), "ExecuteWorker 超时"
        pump(qapp, 0.08)
        assert warns == [], warns
        assert any("执行完成" in title for title, _text in infos), infos
        assert confirms and "确认执行清理" in confirms[-1][0]
        assert cleanup.items_table.rowCount() >= 1
        assert all(
            cleanup.items_table.item(r, 0).checkState() == Qt.Unchecked
            for r in range(cleanup.items_table.rowCount())
        )
        # 规则目录已被移入隔离区
        assert not (root / "cache").exists()
        qdir = dl_paths.quarantine_dir()
        stored = list(qdir.glob("op-*/files/*"))
        assert stored, f"隔离区目录为空：{list(qdir.glob('**/*'))[:10]}"

        # R3（需审核）候选项默认不勾选，并在说明列标注「需审核」
        from disklens.core.models import Candidate, CleanupPlan

        saved_plans = cleanup._plans
        r3_cand = Candidate(
            id="stat:r3.bin",
            kind="stat",
            title="超大文件（需审核）：r3.bin",
            detail="r3.bin",
            bytes=2 * 1024**3,
            risk="R3",
            paths=[str(root / "r3.bin")],
            file_count=1,
            method="quarantine",
            explanation="R3 候选示例说明：需人工审核用途后再决定。",
            meta={"requires_review": True},
        )
        r3_plan = CleanupPlan(
            id="deep-x",
            profile="deep",
            label="深度方案",
            target_bytes=3 * 1024**3,
            total_bytes=r3_cand.bytes,
            items=[r3_cand],
            notes=["含需审核项"],
            feasible=False,
        )
        cleanup._plans = [r3_plan]
        cleanup._select_plan(0)
        pump(qapp, 0.03)
        assert cleanup.items_table.rowCount() == 1
        assert cleanup.items_table.item(0, 0).checkState() == Qt.Unchecked
        assert cleanup.items_table.item(0, 1).text() == "R3"
        assert "需审核" in cleanup.items_table.item(0, 4).text()
        assert not cleanup.btn_execute.isEnabled()
        assert "R3" in cleanup.explanation.toPlainText()
        cleanup._plans = saved_plans
        cleanup._select_plan(0)
        pump(qapp, 0.03)

        # ---------------- 操作记录：列表、明细、恢复（真实 RestoreWorker）
        operations = win.page_by_key["operations"]
        win.switch_page(6)
        pump(qapp, 0.08)
        assert operations.ops_table.rowCount() == 2
        assert operations.ops_table.item(0, 0).text() == "#2"
        assert operations.ops_table.item(1, 0).text() == "#1"
        assert operations.ops_table.item(0, 2).text() == "隔离区"
        assert operations.items_table.rowCount() >= 1
        operations.ops_table.selectRow(1)  # 手工造的记录（含失败明细）
        pump(qapp, 0.05)
        assert operations.items_table.rowCount() == 2
        assert operations.items_table.item(1, 3).text() == "destination exists"
        assert operations.items_table.item(1, 4).text() == "R0"
        assert operations.btn_restore.isEnabled() and operations.btn_purge.isEnabled()

        operations.ops_table.selectRow(0)  # 新操作：可恢复
        pump(qapp, 0.05)
        assert operations.btn_restore.isEnabled()
        assert operations.btn_purge.isEnabled()
        operations._restore_clicked()
        assert wait_until(qapp, lambda: not operations._busy, timeout=30.0), "RestoreWorker 超时"
        pump(qapp, 0.08)
        assert warns == [], warns
        assert any("恢复操作" in text for _t, text in infos), infos
        assert (root / "cache" / "x.dat").is_file() and (root / "cache" / "y.dat").is_file()
        st_col = [operations.items_table.item(r, 2).text() for r in range(operations.items_table.rowCount())]
        assert "已恢复" in st_col, st_col

        # ---------------- 总览扫描入口 → 空间分析（真实 ScanWorker）
        overview.request_scan.emit(str(root))
        pump(qapp, 0.05)
        assert win.stack.currentIndex() == 1
        assert wait_until(qapp, lambda: not analyze._scanning, timeout=30.0), "ScanWorker 超时"
        pump(qapp, 0.08)
        assert analyze.current_snapshot_id == 3
        assert "扫描完成" in analyze.scan_status.text()
        assert analyze.top_table.rowCount() >= 10

        # ---------------- 变化追踪：删除快照（只删记录，不动磁盘文件）
        win.switch_page(4)
        pump(qapp, 0.08)
        assert history.history_table.rowCount() == 3
        ids_shown = [history.history_table.item(r, 0).text() for r in range(history.history_table.rowCount())]
        assert ids_shown == ["#3", "#2", "#1"]
        history.history_table.selectRow(2)  # #1
        pump(qapp, 0.03)
        assert history.btn_delete.isEnabled()
        history._delete_selected()  # _confirm 替身返回 True
        pump(qapp, 0.05)
        assert history.history_table.rowCount() == 2
        ids_after = [history.history_table.item(r, 0).text() for r in range(history.history_table.rowCount())]
        assert ids_after == ["#3", "#2"]
        assert root.is_dir()  # 磁盘文件未被删除

        # ---------------- 知识库：版本与回滚（最后执行：把用户规则恢复为空基线）
        from disklens.ui.pages import RuleVersionsDialog

        win.switch_page(7)
        pump(qapp, 0.05)
        rs = RuleStore(dl_paths.app_data_dir())
        dlg = RuleVersionsDialog(rules, rs, rules.refresh)
        try:
            assert dlg.table.rowCount() >= 1
            dlg.table.selectRow(0)
            pump(qapp, 0.02)
            assert dlg.btn_rollback.isEnabled()
            dlg._rollback()  # 回滚到导入前的空基线
            pump(qapp, 0.03)
        finally:
            dlg.close()
        pump(qapp, 0.03)
        assert rules.rules_table.rowCount() == builtin_n
        assert "用户 0 条" in rules.count_label.text()
        assert any("回滚完成" in title for title, _text in infos)

        # 刷新各页仍然无异常
        for key in ("overview", "duplicates", "software", "history", "cleanup", "operations", "rules"):
            win.refresh_page(key)
            pump(qapp, 0.03)
        assert warns == [], f"意外的 _warn 调用：{warns}"
    finally:
        win.close()
        pump(qapp, 0.1)
    assert win.running_workers() == 0
    assert win._store_closed is True


# --------------------------------------------------------------------------- 4) 知识库导入 / 导出
def test_rules_import_export_dialogs(qapp, tmp_path, monkeypatch):
    import disklens.ui.pages as pages_mod
    from disklens.core.db import Store
    from disklens.ui.app import MainWindow

    monkeypatch.setenv("DISKLENS_DATA_DIR", str(tmp_path / "appdata"))
    monkeypatch.setenv("DISKLENS_VENDOR_DIR", str(tmp_path / "no-vendor"))
    db = tmp_path / "rules.db"
    Store(db).close()

    root = tmp_path / "root"
    root.mkdir()
    pack = tmp_path / "pack.json"
    pack.write_text(json.dumps({"rules": [_make_probe_rule(root)]}, ensure_ascii=False), encoding="utf-8")
    bad_pack = tmp_path / "bad.json"
    bad_pack.write_text("{not valid json", encoding="utf-8")
    out_path = tmp_path / "exported.json"

    infos: list[tuple[str, str]] = []
    warns: list[tuple[str, str]] = []
    monkeypatch.setattr(pages_mod, "_info", lambda parent, title, text: infos.append((title, text)))
    monkeypatch.setattr(pages_mod, "_warn", lambda parent, title, text: warns.append((title, text)))

    class _DummyFileDialog:
        open_path = str(pack)

        @staticmethod
        def getOpenFileName(*args, **kwargs):
            return (_DummyFileDialog.open_path, "规则包 (*.json)")

        @staticmethod
        def getSaveFileName(*args, **kwargs):
            return (str(out_path), "规则包 (*.json)")

    monkeypatch.setattr(pages_mod, "QFileDialog", _DummyFileDialog)

    win = MainWindow(db_path=db)
    try:
        win.show()
        pump(qapp, 0.05)
        rules = win.page_by_key["rules"]
        win.switch_page(7)
        pump(qapp, 0.05)
        n0 = rules.rules_table.rowCount()
        assert n0 >= 20

        rules._import_clicked()
        pump(qapp, 0.05)
        assert infos and infos[-1][0] == "导入成功", infos
        assert rules.rules_table.rowCount() == n0 + 1
        assert "用户 1 条" in rules.count_label.text()

        # 非法规则包：不修改现有规则、不抛异常、给出错误提示
        _DummyFileDialog.open_path = str(bad_pack)
        rules._import_clicked()
        pump(qapp, 0.03)
        assert warns and warns[-1][0] == "导入失败", warns
        assert rules.rules_table.rowCount() == n0 + 1

        # 取消文件对话框：什么都不做
        _DummyFileDialog.open_path = ""
        rules._import_clicked()
        pump(qapp, 0.02)
        assert rules.rules_table.rowCount() == n0 + 1

        # 导出到 JSON
        rules._export_clicked()
        pump(qapp, 0.03)
        assert out_path.is_file()
        exported = json.loads(out_path.read_text(encoding="utf-8"))
        ids = [r.get("id") for r in exported.get("rules", [])]
        assert "probe.cache" in ids
        assert len(ids) == rules.rules_table.rowCount()
        assert any("已导出" in text for _t, text in infos)
    finally:
        win.close()
        pump(qapp, 0.05)
    assert win.running_workers() == 0
