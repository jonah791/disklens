"""自绘与通用控件：卡片 / 统计卡 / 使用率条 / 手绘矩形树图（squarified treemap）。

不依赖任何外部绘图库：树图与进度条都用 QPainter 直接绘制。
"""
from __future__ import annotations

import os
import zlib
from typing import Any

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetricsF,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from .theme import (
    COLORS,
    RISK_BG,
    RISK_COLORS,
    fmt_bytes,
    risk_label,
    truncate,
)

# --------------------------------------------------------------------------- 通用小工具


def set_role(widget: QWidget, role: str) -> QWidget:
    """设置动态属性 role（配合 QSS 的 ``[role="..."]`` 选择器）。"""
    widget.setProperty("role", role)
    return widget


def repolish(widget: QWidget) -> None:
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)
    widget.update()


def set_variant(button: QPushButton, variant: str | None) -> None:
    """切换按钮样式变体（primary / danger / chip / chipActive / plan / 空）。"""
    button.setProperty("variant", variant or "")
    repolish(button)


def make_label(
    text: str = "",
    role: str | None = None,
    *,
    wrap: bool = False,
    selectable: bool = False,
) -> QLabel:
    label = QLabel(text)
    if role:
        set_role(label, role)
    if wrap:
        label.setWordWrap(True)
        # 允许换行标签收缩到可用宽度（否则长路径会把最小宽度撑爆、导致横向截断）
        label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    if selectable:
        label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return label


def make_button(
    text: str,
    variant: str | None = None,
    *,
    tooltip: str | None = None,
    enabled: bool = True,
) -> QPushButton:
    button = QPushButton(text)
    if variant:
        button.setProperty("variant", variant)
    if tooltip:
        button.setToolTip(tooltip)
    button.setEnabled(enabled)
    button.setCursor(Qt.PointingHandCursor)
    return button


def make_card(padding: int = 16, spacing: int = 10) -> tuple[QFrame, QVBoxLayout]:
    """圆角白卡片 + 竖直布局。"""
    card = QFrame()
    card.setProperty("role", "card")
    layout = QVBoxLayout(card)
    layout.setContentsMargins(padding, padding, padding, padding)
    layout.setSpacing(spacing)
    return card, layout


def make_subcard(padding: int = 12, spacing: int = 6) -> tuple[QFrame, QVBoxLayout]:
    card = QFrame()
    card.setProperty("role", "subCard")
    layout = QVBoxLayout(card)
    layout.setContentsMargins(padding, padding, padding, padding)
    layout.setSpacing(spacing)
    return card, layout


def clear_layout(layout) -> None:
    """清空布局并销毁其中的控件 / 子布局（用于动态重建的卡片与面包屑）。"""
    if layout is None:
        return
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.setParent(None)
            widget.deleteLater()
            continue
        child = item.layout()
        if child is not None:
            clear_layout(child)
            child.deleteLater()


def make_table(
    headers: list[str],
    stretch_cols: tuple[int, ...] = (),
    widths: dict[int, int] | None = None,
) -> QTableWidget:
    """统一样式的只读表格：整行选择、交替底色、无竖表头。"""
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.verticalHeader().setVisible(False)
    table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectRows)
    table.setSelectionMode(QAbstractItemView.SingleSelection)
    table.setAlternatingRowColors(True)
    table.setShowGrid(False)
    table.setWordWrap(False)
    table.setTextElideMode(Qt.ElideMiddle)
    table.setFocusPolicy(Qt.StrongFocus)
    table.setMinimumHeight(140)
    header = table.horizontalHeader()
    header.setHighlightSections(False)
    header.setStretchLastSection(False)
    header.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    header.setSectionResizeMode(QHeaderView.ResizeToContents)
    header.setMinimumSectionSize(48)
    for col in stretch_cols:
        if 0 <= col < len(headers):
            header.setSectionResizeMode(col, QHeaderView.Stretch)
    if widths:
        for col, width in widths.items():
            if 0 <= col < len(headers) and col not in stretch_cols:
                header.setSectionResizeMode(col, QHeaderView.Interactive)
                header.resizeSection(col, int(width))
    # 数据行统一左对齐、垂直居中（对齐方式在 make_item 中设置）
    return table


def make_item(
    text: Any,
    *,
    tip: str | None = None,
    align: Qt.AlignmentFlag | None = None,
    color: str | None = None,
    bold: bool = False,
    data: Any = None,
) -> QTableWidgetItem:
    item = QTableWidgetItem("" if text is None else str(text))
    if tip:
        item.setToolTip(tip)
    item.setTextAlignment(align if align is not None else (Qt.AlignLeft | Qt.AlignVCenter))
    if color:
        item.setForeground(QBrush(QColor(color)))
    if bold:
        font = item.font()
        font.setBold(True)
        item.setFont(font)
    if data is not None:
        item.setData(Qt.UserRole, data)
    return item


def risk_item(risk: str | None) -> QTableWidgetItem:
    """风险徽标单元格：着色底 + 加粗前景 + 完整含义提示。"""
    code = str(risk or "—")
    item = QTableWidgetItem(code)
    item.setTextAlignment(Qt.AlignCenter)
    if risk in RISK_COLORS:
        item.setForeground(QBrush(QColor(RISK_COLORS[risk])))
        item.setBackground(QBrush(QColor(RISK_BG[risk])))
        font = item.font()
        font.setBold(True)
        item.setFont(font)
    item.setToolTip(f"{code} · {risk_label(risk)}" if risk else "未标注风险")
    return item


def fill_table(table: QTableWidget, rows: list[list[QTableWidgetItem]]) -> None:
    """整体替换表格内容（不逐格触发排序 / 抖动）。"""
    table.setUpdatesEnabled(False)
    try:
        table.clearContents()
        table.setRowCount(len(rows))
        for r, row_items in enumerate(rows):
            for c, item in enumerate(row_items):
                if item is not None:
                    table.setItem(r, c, item)
        table.resizeRowsToContents()
    finally:
        table.setUpdatesEnabled(True)


def shorten_middle(text: Any, maxlen: int = 48) -> str:
    s = "" if text is None else str(text)
    if len(s) <= maxlen:
        return s
    if maxlen <= 5:
        return s[:maxlen]
    head = max(2, (maxlen - 3) // 3)
    tail = maxlen - 3 - head
    return s[:head] + "…" + s[-tail:]


# --------------------------------------------------------------------------- 使用率条


class UsageBar(QWidget):
    """圆角使用率条（自绘，按阈值变色：正常蓝 / 偏高橙 / 告急红）。"""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._ratio = 0.0
        self.setMinimumHeight(8)
        self.setMaximumHeight(8)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_ratio(self, ratio: float) -> None:
        try:
            value = float(ratio)
        except (TypeError, ValueError):
            value = 0.0
        self._ratio = max(0.0, min(1.0, value))
        self.update()

    def ratio(self) -> float:
        return self._ratio

    def bar_color(self) -> str:
        if self._ratio >= 0.95:
            return "#EF4444"
        if self._ratio >= 0.85:
            return "#F59E0B"
        return COLORS["accent"]

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(self.rect())
        radius = rect.height() / 2.0
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#E3E8F0"))
        painter.drawRoundedRect(rect, radius, radius)
        fill_w = rect.width() * self._ratio
        if fill_w > 0.5:
            fill = QRectF(rect.x(), rect.y(), max(fill_w, rect.height()), rect.height())
            if fill.width() > rect.width():
                fill.setWidth(rect.width())
            painter.setBrush(QColor(self.bar_color()))
            painter.drawRoundedRect(fill, radius, radius)
        painter.end()


# --------------------------------------------------------------------------- 统计卡


class StatCard(QFrame):
    """小统计卡：标题 / 大数值 / 可选副说明。"""

    def __init__(self, title: str, value: str = "—", sub: str = "", parent: QWidget | None = None):
        super().__init__(parent)
        self.setProperty("role", "card")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(2)
        self.title_label = make_label(title, "statTitle")
        self.value_label = make_label(value, "statValue")
        self.value_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.sub_label = make_label(sub, "statSub")
        self.sub_label.setVisible(bool(sub))
        layout.addWidget(self.title_label)
        layout.addWidget(self.value_label)
        layout.addWidget(self.sub_label)

    def set_value(self, value: str, sub: str | None = None, tooltip: str | None = None) -> None:
        self.value_label.setText(value)
        if tooltip is not None:
            self.value_label.setToolTip(tooltip)
            self.setToolTip(tooltip)
        if sub is not None:
            self.sub_label.setText(sub)
            self.sub_label.setVisible(bool(sub))


# --------------------------------------------------------------------------- 手绘矩形树图

TREEMAP_PALETTE: list[tuple[int, int, int]] = [
    (59, 130, 246),   # 蓝
    (14, 165, 233),   # 天蓝
    (6, 182, 212),    # 青
    (20, 184, 166),   # 蓝绿
    (34, 197, 94),    # 绿
    (132, 204, 22),   # 黄绿
    (234, 179, 8),    # 黄
    (245, 158, 11),   # 琥珀
    (249, 115, 22),   # 橙
    (239, 68, 68),    # 红
    (236, 72, 153),   # 粉
    (168, 85, 247),   # 紫
    (99, 102, 241),   # 靛
    (100, 116, 139),  # 石板灰
]
_AGGREGATED_BASE = (148, 163, 184)
_WHITE = (255, 255, 255)


def _num(value: Any) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    if v != v or v in (float("inf"), float("-inf")):
        return 0.0
    return max(0.0, v)


def _mix(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return (
        int(round(c1[0] + (c2[0] - c1[0]) * t)),
        int(round(c1[1] + (c2[1] - c1[1]) * t)),
        int(round(c1[2] + (c2[2] - c1[2]) * t)),
    )


def _worst(row_areas: list[float], side: float) -> float:
    """一行的最差长宽比（squarified treemap 判据）。"""
    s = sum(row_areas)
    if s <= 0 or side <= 0:
        return float("inf")
    mx = max(row_areas)
    mn = min(row_areas)
    if mn <= 0:
        return float("inf")
    return max((side * side * mx) / (s * s), (s * s) / (side * side * mn))


def _squarify_rec(items: list[tuple[float, Any]], x: float, y: float, w: float, h: float, out: list) -> None:
    """递归摆行；``items`` 的面积为像素²（已按当前矩形缩放）。"""
    if not items or w <= 0.01 or h <= 0.01:
        return
    if len(items) == 1:
        out.append((x, y, w, h, items[0][1]))
        return
    side = min(w, h)
    row: list[tuple[float, Any]] = []
    i = 0
    while i < len(items):
        cand = items[i]
        if not row:
            row.append(cand)
            i += 1
            continue
        w_cur = _worst([a for a, _ in row], side)
        w_new = _worst([a for a, _ in row] + [cand[0]], side)
        if w_new <= w_cur:
            row.append(cand)
            i += 1
        else:
            break
    row = [r for r in row if r[0] > 0]
    if not row:
        return
    row_sum = sum(a for a, _ in row)
    rest = items[i:]
    if w <= h:
        strip = row_sum / w if w > 0 else 0.0
        if not rest:
            strip = h
        strip = min(max(strip, 0.0), h)
        if strip <= 0:
            return
        cx = x
        for j, (area, meta) in enumerate(row):
            if j == len(row) - 1:
                iw = (x + w) - cx
            else:
                iw = area / strip
            if iw > 0.01:
                out.append((cx, y, iw, strip, meta))
                cx += iw
        if rest and h - strip > 0.01:
            _squarify_rec(rest, x, y + strip, w, h - strip, out)
    else:
        strip = row_sum / h if h > 0 else 0.0
        if not rest:
            strip = w
        strip = min(max(strip, 0.0), w)
        if strip <= 0:
            return
        cy = y
        for j, (area, meta) in enumerate(row):
            if j == len(row) - 1:
                ih = (y + h) - cy
            else:
                ih = area / strip
            if ih > 0.01:
                out.append((x, cy, strip, ih, meta))
                cy += ih
        if rest and w - strip > 0.01:
            _squarify_rec(rest, x + strip, y, w - strip, h, out)


def squarify_rects(children: list[dict], x: float, y: float, w: float, h: float) -> list[tuple[float, float, float, float, dict]]:
    """把一组带 ``bytes`` 的子项铺满矩形（返回 (x, y, w, h, child) 列表）。"""
    items = [(float(c.get("bytes") or 0), c) for c in children if isinstance(c, dict) and float(c.get("bytes") or 0) > 0]
    if not items or w <= 0 or h <= 0:
        return []
    items.sort(key=lambda t: -t[0])
    total = sum(a for a, _ in items)
    if total <= 0:
        return []
    k = (w * h) / total
    scaled = [(a * k, c) for a, c in items]
    out: list[tuple[float, float, float, float, dict]] = []
    _squarify_rec(scaled, x, y, w, h, out)
    return out


class TreemapWidget(QWidget):
    """手绘矩形树图：面积 ∝ 占用字节；颜色由顶层名称哈希决定，层级越深越浅。

    - ``set_data(node)``：node 为 aggregate.treemap(...) 返回的字典。
    - 点击非聚合色块发出 ``clicked(rel_path)``（目录下钻由页面决定）。
    - 悬停显示完整路径、大小与占当前视图的百分比。
    """

    clicked = Signal(str)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._node: dict | None = None
        self._root_path: str = ""
        self._rects: list[dict] = []
        self._dirty = True
        self._last_size: tuple[int, int] = (-1, -1)
        self._hover: int = -1
        self._max_nesting = 12
        self.setMouseTracking(True)
        self.setMinimumHeight(340)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setAttribute(Qt.WA_OpaquePaintEvent, False)

    # ------------------------------------------------------------- 数据接口
    def set_root_path(self, root_path: str | None) -> None:
        self._root_path = str(root_path or "")
        self.update()

    def set_data(self, node: dict | None) -> None:
        self._node = node if isinstance(node, dict) else None
        self._hover = -1
        self._dirty = True
        self.setToolTip("")
        self.update()

    def node(self) -> dict | None:
        return self._node

    def layout_rects(self) -> list[dict]:
        """返回当前布局结果（供页面 / 测试读取）。"""
        self._ensure_layout()
        return list(self._rects)

    # ------------------------------------------------------------- 布局
    def _view_total(self) -> float:
        node = self._node
        if not isinstance(node, dict):
            return 0.0
        total = _num(node.get("bytes"))
        if total <= 0:
            total = sum(_num(c.get("bytes")) for c in (node.get("children") or []) if isinstance(c, dict))
        return total

    def _children_of(self, node: dict) -> list[dict]:
        kids = [c for c in (node.get("children") or []) if isinstance(c, dict) and _num(c.get("bytes")) > 0]
        kids.sort(key=lambda c: -_num(c.get("bytes")))
        return kids

    def _ensure_layout(self) -> None:
        w, h = max(0, self.width()), max(0, self.height())
        if not self._dirty and self._last_size == (w, h):
            return
        self._dirty = False
        self._last_size = (w, h)
        self._rects = []
        node = self._node
        if not isinstance(node, dict) or w <= 4 or h <= 4:
            return
        children = self._children_of(node)
        if not children:
            return
        self._layout_children(children, 0.0, 0.0, float(w), float(h), None, 0, self._rects)

    def _layout_children(
        self,
        children: list[dict],
        x: float,
        y: float,
        w: float,
        h: float,
        top_index: int | None,
        depth: int,
        out: list[dict],
    ) -> None:
        items = []
        for child in children:
            cbytes = _num(child.get("bytes"))
            if cbytes <= 0:
                continue
            aggregated = bool(child.get("aggregated"))
            if depth == 0:
                if aggregated:
                    ti = None
                else:
                    key = str(child.get("name") or child.get("rel_path") or "").encode("utf-8", "replace")
                    ti = zlib.crc32(key) % len(TREEMAP_PALETTE)
            else:
                ti = top_index
            items.append((cbytes, {"node": child, "top_index": ti, "aggregated": aggregated}))
        if not items:
            return
        items.sort(key=lambda t: -t[0])
        total = sum(a for a, _ in items)
        if total <= 0:
            return
        k = (w * h) / total
        scaled = [(a * k, m) for a, m in items]
        laid: list[tuple[float, float, float, float, Any]] = []
        _squarify_rec(scaled, x, y, w, h, laid)
        for rx, ry, rw, rh, meta in laid:
            child = meta["node"]
            entry = {
                "x": rx,
                "y": ry,
                "w": rw,
                "h": rh,
                "node": child,
                "depth": depth,
                "top_index": meta["top_index"],
                "aggregated": meta["aggregated"],
            }
            out.append(entry)
            if (
                not meta["aggregated"]
                and child.get("is_dir")
                and depth + 1 < self._max_nesting
                and rw >= 10.0
                and rh >= 10.0
            ):
                inner_kids = self._children_of(child)
                if inner_kids:
                    self._layout_children(
                        inner_kids,
                        rx + 1.0,
                        ry + 1.0,
                        rw - 2.0,
                        rh - 2.0,
                        meta["top_index"],
                        depth + 1,
                        out,
                    )

    # ------------------------------------------------------------- 着色
    def _color_for(self, entry: dict) -> QColor:
        node = entry["node"]
        aggregated = bool(entry.get("aggregated"))
        ti = entry.get("top_index")
        if aggregated or ti is None:
            base = _AGGREGATED_BASE
        else:
            base = TREEMAP_PALETTE[int(ti) % len(TREEMAP_PALETTE)]
        depth = int(entry.get("depth") or 0)
        is_dir = bool(node.get("is_dir"))
        if aggregated:
            rgb = _mix(base, _WHITE, 0.32)
        elif depth == 0:
            rgb = base
        elif is_dir:
            t = min(0.55, 0.13 * depth)
            rgb = _mix(base, _WHITE, t)
        else:
            t = min(0.64, 0.28 + 0.08 * (depth - 1))
            rgb = _mix(base, _WHITE, t)
        return QColor(rgb[0], rgb[1], rgb[2])

    @staticmethod
    def _text_color(color: QColor) -> QColor:
        lum = (0.299 * color.red() + 0.587 * color.green() + 0.114 * color.blue()) / 255.0
        return QColor("#FFFFFF") if lum < 0.60 else QColor("#13213A")

    def _abs_path(self, node: dict) -> str:
        rel = node.get("rel_path")
        if rel is None:
            return self._root_path or str(node.get("name") or "")
        rel_s = str(rel)
        if not self._root_path:
            return rel_s or self._root_path
        if not rel_s:
            return self._root_path
        try:
            return os.path.join(self._root_path, rel_s.replace("/", os.sep))
        except Exception:
            return self._root_path + rel_s

    def _tooltip_for(self, entry: dict) -> str:
        node = entry["node"]
        total = self._view_total()
        b = _num(node.get("bytes"))
        share = (b * 100.0 / total) if total > 0 else 0.0
        if entry.get("aggregated"):
            name = str(node.get("name") or "其他")
            return f"{name}\n大小：{fmt_bytes(b)}\n占当前视图：{share:.1f}%\n（合并显示，未展开）"
        path = self._abs_path(node)
        kind = "文件夹 · 点击下钻" if node.get("is_dir") else "文件"
        return f"{path}\n大小：{fmt_bytes(b)}\n占当前视图：{share:.1f}%\n{kind}"

    # ------------------------------------------------------------- 绘制
    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.TextAntialiasing, True)
        outer = self.rect()
        bg_path = QPainterPath()
        bg_path.addRoundedRect(QRectF(outer).adjusted(0.5, 0.5, -0.5, -0.5), 10.0, 10.0)
        painter.fillPath(bg_path, QColor("#EDF1F7"))

        self._ensure_layout()
        rects = self._rects
        if not rects:
            painter.setPen(QColor(COLORS["text_muted"]))
            font = QFont(self.font())
            font.setPixelSize(13)
            font.setBold(False)
            painter.setFont(font)
            painter.drawText(outer, Qt.AlignCenter, self._empty_text())
            painter.end()
            return

        painter.save()
        painter.setClipPath(bg_path)
        total = self._view_total()
        base_font = QFont(self.font())

        for idx, entry in enumerate(rects):
            x, y, w, h = entry["x"], entry["y"], entry["w"], entry["h"]
            if w < 0.6 or h < 0.6:
                continue
            inset = 1.0 if (w > 5.0 and h > 5.0) else 0.0
            rx, ry, rw, rh = x + inset, y + inset, w - 2.0 * inset, h - 2.0 * inset
            if rw <= 0.4 or rh <= 0.4:
                continue
            color = self._color_for(entry)
            path = QPainterPath()
            rect_f = QRectF(rx, ry, rw, rh)
            if rw >= 12.0 and rh >= 12.0:
                path.addRoundedRect(rect_f, 3.5, 3.5)
            else:
                path.addRect(rect_f)
            painter.fillPath(path, color)

            if idx == self._hover:
                painter.fillPath(path, QColor(255, 255, 255, 46))
                painter.setBrush(Qt.NoBrush)
                painter.setPen(QPen(QColor(19, 28, 43, 210), 1.6))
                painter.drawPath(path)

            # 只有足够大的格子才写字；极小矩形只填色
            if rw < 34.0 or rh < 15.0:
                continue
            node = entry["node"]
            is_dir = bool(node.get("is_dir"))
            depth = int(entry.get("depth") or 0)
            name = str(node.get("name") or "")
            if not name:
                name = "（根）" if depth == 0 else "（未命名）"
            available = max(4.0, rw - 8.0)
            text_color = self._text_color(color)
            big = rw >= 190.0 and rh >= 74.0
            name_font = QFont(base_font)
            name_font.setPixelSize(14 if big else 12)
            name_font.setBold(bool(is_dir) or depth == 0)
            metrics = QFontMetricsF(name_font)
            line_h = metrics.height()
            pct_val = (16.0 if big else 13.5)
            sub_font = QFont(base_font)
            sub_font.setPixelSize(11 if big else 10)
            sub_line_h = QFontMetricsF(sub_font).height()

            painter.save()
            painter.setClipRect(QRectF(rx + 3.0, ry + 2.0, rw - 6.0, rh - 4.0))
            painter.setFont(name_font)
            painter.setPen(text_color)
            elided = metrics.elidedText(name, Qt.ElideRight, available)
            painter.drawText(
                QRectF(rx + 4.0, ry + 3.0, rw - 8.0, line_h),
                int(Qt.AlignLeft | Qt.AlignVCenter),
                elided,
            )
            show_sub = rh >= (line_h + sub_line_h + 8.0) and rw >= 56.0
            if show_sub:
                b = _num(node.get("bytes"))
                share = (b * 100.0 / total) if total > 0 else 0.0
                if entry.get("aggregated") or not is_dir:
                    sub_text = fmt_bytes(b)
                else:
                    sub_text = fmt_bytes(b) if rw < 116.0 else f"{fmt_bytes(b)} · {share:.1f}%"
                sub_color = QColor(text_color)
                sub_color.setAlpha(205)
                painter.setFont(sub_font)
                painter.setPen(sub_color)
                sub_metrics = QFontMetricsF(sub_font)
                sub_elided = sub_metrics.elidedText(sub_text, Qt.ElideRight, available)
                painter.drawText(
                    QRectF(rx + 4.0, ry + 3.0 + line_h, rw - 8.0, sub_line_h + 1.0),
                    int(Qt.AlignLeft | Qt.AlignVCenter),
                    sub_elided,
                )
            painter.restore()
        painter.restore()
        painter.end()

    def _empty_text(self) -> str:
        if self._node is None:
            return "暂无数据 · 请先扫描磁盘或加载快照"
        return "当前目录没有可显示的子项（空目录或大小为 0）"

    # ------------------------------------------------------------- 尺寸变化
    def resizeEvent(self, event) -> None:  # noqa: N802
        self._dirty = True
        self._hover = -1
        super().resizeEvent(event)

    # ------------------------------------------------------------- 鼠标交互
    def _hit(self, x: float, y: float) -> int:
        self._ensure_layout()
        for idx in range(len(self._rects) - 1, -1, -1):
            r = self._rects[idx]
            if r["x"] <= x < r["x"] + r["w"] and r["y"] <= y < r["y"] + r["h"]:
                return idx
        return -1

    def _event_pos(self, event) -> QPointF:
        if hasattr(event, "position"):
            return event.position()
        return QPointF(event.pos())

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        pos = self._event_pos(event)
        idx = self._hit(pos.x(), pos.y())
        if idx != self._hover:
            self._hover = idx
            self.update()
            if idx >= 0:
                text = self._tooltip_for(self._rects[idx])
                self.setToolTip(text)
                global_pos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else event.globalPos()
                QToolTip.showText(global_pos, text, self)
            else:
                self.setToolTip("")
                QToolTip.hideText()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event: QEvent) -> None:  # noqa: N802
        if self._hover != -1:
            self._hover = -1
            self.update()
        self.setToolTip("")
        QToolTip.hideText()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            pos = self._event_pos(event)
            idx = self._hit(pos.x(), pos.y())
            if idx >= 0:
                entry = self._rects[idx]
                if not entry.get("aggregated"):
                    node = entry["node"]
                    rel = node.get("rel_path")
                    if rel is None:
                        rel = ""
                    self.clicked.emit(str(rel))
                    event.accept()
                    return
        super().mousePressEvent(event)


__all__ = [
    "COLORS",
    "RISK_BG",
    "RISK_COLORS",
    "StatCard",
    "TREEMAP_PALETTE",
    "TreemapWidget",
    "UsageBar",
    "clear_layout",
    "fill_table",
    "make_button",
    "make_card",
    "make_item",
    "make_label",
    "make_subcard",
    "make_table",
    "repolish",
    "risk_item",
    "set_role",
    "set_variant",
    "shorten_middle",
    "squarify_rects",
    "truncate",
]
