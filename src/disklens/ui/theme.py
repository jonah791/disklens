"""DiskLens 界面主题：配色、全局样式表与格式化辅助函数。

八个页面共用这里的色板、风险色与格式函数，保证视觉与措辞一致。
不依赖任何外部资源（图片 / 字体文件 / 网络）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from PySide6.QtGui import QFont

from ..core.models import RISK_DEFAULT_ACTION, RISK_LABELS

FONT_FAMILY = "Microsoft YaHei UI"
FONT_STACK = '"Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI", "PingFang SC", sans-serif'

# --------------------------------------------------------------------------- 色板
COLORS: dict[str, str] = {
    "bg": "#F3F5F9",
    "sidebar": "#131C2B",
    "sidebar_hover": "#1D2A3D",
    "sidebar_text": "#A9B6C9",
    "sidebar_muted": "#5E6E86",
    "accent": "#2563EB",
    "accent_hover": "#1D4ED8",
    "accent_soft": "#E8F0FE",
    "card": "#FFFFFF",
    "border": "#E3E8F0",
    "text": "#1B2430",
    "text_strong": "#131C2B",
    "text_secondary": "#5B6778",
    "text_muted": "#8A96A8",
    "success": "#16A34A",
    "warning": "#D97706",
    "danger": "#DC2626",
    "header_bg": "#F1F4F9",
    "row_alt": "#F8FAFD",
}

# 风险等级色：R0 绿 / R1 蓝 / R2 青 / R3 橙 / R4 灰 / R5 红
RISK_COLORS: dict[str, str] = {
    "R0": "#16A34A",
    "R1": "#2563EB",
    "R2": "#0D9488",
    "R3": "#EA580C",
    "R4": "#6B7280",
    "R5": "#DC2626",
}
RISK_BG: dict[str, str] = {
    "R0": "#DCFCE7",
    "R1": "#DBEAFE",
    "R2": "#CCFBF1",
    "R3": "#FFEDD5",
    "R4": "#E5E7EB",
    "R5": "#FEE2E2",
}
RISK_ORDER = ["R0", "R1", "R2", "R3", "R4", "R5"]

CONFIDENCE_LABELS: dict[str, str] = {"high": "高", "medium": "中", "low": "低"}
CLEANUP_METHOD_LABELS: dict[str, str] = {
    "quarantine": "隔离区",
    "trash": "回收站",
    "delete": "永久删除",
    "native_cli": "原生工具",
    "informational": "仅信息",
}
OP_MODE_LABELS: dict[str, str] = {
    "quarantine": "隔离区",
    "trash": "回收站",
    "delete": "永久删除",
    "native_cli": "原生工具",
}
OP_STATUS_LABELS: dict[str, str] = {
    "running": "运行中",
    "done": "完成",
    "partial": "部分完成",
    "failed": "失败",
    "cancelled": "已取消",
}
ITEM_STATUS_LABELS: dict[str, str] = {
    "done": "完成",
    "failed": "失败",
    "skipped": "跳过",
    "restored": "已恢复",
    "purged": "已清除",
    "cancelled": "已取消",
}


# --------------------------------------------------------------------------- 风险 / 映射
def risk_color(risk: str | None) -> str:
    return RISK_COLORS.get(str(risk or ""), COLORS["text_secondary"])


def risk_bg(risk: str | None) -> str:
    return RISK_BG.get(str(risk or ""), "#EEF1F5")


def risk_label(risk: str | None) -> str:
    return RISK_LABELS.get(str(risk or ""), "未知风险")


def risk_default_action(risk: str | None) -> str:
    return RISK_DEFAULT_ACTION.get(str(risk or ""), "")


def risk_text(risk: str | None) -> str:
    """完整描述，例如 ``R1 · 存在重新下载或生成成本``。"""
    if not risk:
        return "—"
    return f"{risk} · {risk_label(risk)}"


def method_label(method: str | None) -> str:
    if not method:
        return "—"
    return CLEANUP_METHOD_LABELS.get(method, str(method))


def mode_label(mode: str | None) -> str:
    if not mode:
        return "—"
    return OP_MODE_LABELS.get(mode, str(mode))


def op_status_label(status: str | None) -> str:
    if not status:
        return "—"
    return OP_STATUS_LABELS.get(status, str(status))


def item_status_label(status: str | None) -> str:
    if not status:
        return "—"
    return ITEM_STATUS_LABELS.get(status, str(status))


def confidence_label(conf: str | None) -> str:
    if not conf:
        return "—"
    return CONFIDENCE_LABELS.get(conf, str(conf))


# --------------------------------------------------------------------------- 格式化
def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def fmt_bytes(n: Any) -> str:
    """人类可读的字节数（1024 进制，与资源管理器口径一致）。"""
    if n is None:
        return "—"
    try:
        v = float(n)
    except (TypeError, ValueError):
        return str(n)
    neg = v < 0
    v = abs(v)
    units = ["B", "KB", "MB", "GB", "TB", "PB", "EB"]
    if v < 1024:
        text = f"{int(round(v))} B"
    else:
        idx = 0
        while v >= 1024 and idx < len(units) - 1:
            v /= 1024.0
            idx += 1
        text = f"{v:.2f} {units[idx]}"
    return f"-{text}" if neg else text


def fmt_signed_bytes(n: Any) -> str:
    """带符号的字节数：增长 ``+1.23 GB``，减少 ``-1.23 GB``，零 ``0 B``。"""
    if n is None:
        return "—"
    try:
        v = int(n)
    except (TypeError, ValueError):
        return str(n)
    if v > 0:
        return "+" + fmt_bytes(v)
    return fmt_bytes(v)


def fmt_int(n: Any) -> str:
    v = _to_int(n)
    if v is None:
        return "—"
    return f"{v:,}"


def fmt_time(value: Any) -> str:
    """ISO8601 字符串 → 本地 ``YYYY-MM-DD HH:MM:SS``；解析失败保留原串。"""
    if not value:
        return "—"
    text = str(value)
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return text


def fmt_mtime_ns(ns: Any) -> str:
    v = _to_int(ns)
    if v is None:
        return "—"
    try:
        return datetime.fromtimestamp(v / 1_000_000_000.0).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return "—"


def truncate(text: Any, limit: int = 60) -> str:
    """压平空白并截断到 limit 个字符（超出加省略号）。"""
    if text is None:
        return ""
    s = " ".join(str(text).split())
    if limit <= 0 or len(s) <= limit:
        return s
    if limit == 1:
        return "…"
    return s[: limit - 1] + "…"


def shorten_path(path: Any, maxlen: int = 48) -> str:
    """中间省略的路径，保留开头与更有辨识度的结尾。"""
    if path is None:
        return "—"
    p = str(path)
    if len(p) <= maxlen:
        return p
    if maxlen <= 5:
        return p[:maxlen]
    head = max(2, (maxlen - 3) // 3)
    tail = maxlen - 3 - head
    return p[:head] + "…" + p[-tail:]


def pct(part: Any, total: Any) -> float:
    try:
        p = float(part or 0)
        t = float(total or 0)
    except (TypeError, ValueError):
        return 0.0
    if t <= 0:
        return 0.0
    return max(0.0, min(100.0, p * 100.0 / t))


# --------------------------------------------------------------------------- 样式表
QSS = f"""
* {{
    font-family: {FONT_STACK};
    font-size: 13px;
}}
QWidget {{
    color: {COLORS["text"]};
}}
QMainWindow, QWidget#Root {{
    background: {COLORS["bg"]};
}}
QDialog {{
    background: {COLORS["bg"]};
}}
QStatusBar {{
    background: #FFFFFF;
    color: {COLORS["text_secondary"]};
    border-top: 1px solid {COLORS["border"]};
    padding: 2px 10px;
}}
QStatusBar::item {{ border: none; }}

/* ------------------------------- 左侧导航 */
QWidget#Sidebar {{
    background: {COLORS["sidebar"]};
}}
QLabel#SidebarTitle {{
    color: #FFFFFF;
    font-size: 21px;
    font-weight: bold;
}}
QLabel#SidebarSub {{
    color: #7F8EA6;
    font-size: 12px;
}}
QLabel#SidebarSection {{
    color: {COLORS["sidebar_muted"]};
    font-size: 11px;
    font-weight: bold;
}}
QLabel#SidebarFoot {{
    color: {COLORS["sidebar_muted"]};
    font-size: 11px;
}}
QListWidget#NavList {{
    background: transparent;
    border: none;
    outline: none;
    padding: 0px;
}}
QListWidget#NavList::item {{
    color: {COLORS["sidebar_text"]};
    padding: 10px 14px;
    margin: 2px 0px;
    border-radius: 8px;
}}
QListWidget#NavList::item:hover {{
    background: {COLORS["sidebar_hover"]};
    color: #FFFFFF;
}}
QListWidget#NavList::item:selected {{
    background: {COLORS["accent"]};
    color: #FFFFFF;
    font-weight: bold;
}}

/* ------------------------------- 滚动区域 */
QScrollArea {{
    background: transparent;
    border: none;
}}
QScrollArea > QWidget > QWidget {{
    background: transparent;
}}
QWidget#PageContent {{
    background: transparent;
}}
QScrollBar:vertical {{
    background: transparent;
    width: 10px;
    margin: 0px;
}}
QScrollBar::handle:vertical {{
    background: #C7D0DD;
    border-radius: 5px;
    min-height: 30px;
}}
QScrollBar::handle:vertical:hover {{ background: #A9B6C9; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
QScrollBar:horizontal {{
    background: transparent;
    height: 10px;
    margin: 0px;
}}
QScrollBar::handle:horizontal {{
    background: #C7D0DD;
    border-radius: 5px;
    min-width: 30px;
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0px; }}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{ background: transparent; }}

/* ------------------------------- 卡片与文字 */
QFrame[role="card"] {{
    background: {COLORS["card"]};
    border: 1px solid {COLORS["border"]};
    border-radius: 12px;
}}
QFrame[role="subCard"], QFrame[role="volumeCard"] {{
    background: #F8FAFD;
    border: 1px solid #E9EEF5;
    border-radius: 10px;
}}
QFrame[role="divider"] {{
    background: #E9EEF5;
    border: none;
    max-height: 1px;
    min-height: 1px;
}}
QLabel#PageTitle {{
    font-size: 22px;
    font-weight: bold;
    color: {COLORS["text_strong"]};
}}
QLabel#PageSubtitle {{
    font-size: 13px;
    color: {COLORS["text_secondary"]};
}}
QLabel[role="sectionTitle"] {{
    font-size: 15px;
    font-weight: bold;
    color: {COLORS["text_strong"]};
}}
QLabel[role="muted"] {{
    color: {COLORS["text_secondary"]};
}}
QLabel[role="hint"] {{
    color: {COLORS["text_muted"]};
    font-size: 12px;
}}
QLabel[role="statTitle"] {{
    color: {COLORS["text_secondary"]};
    font-size: 12px;
}}
QLabel[role="statValue"] {{
    color: {COLORS["text_strong"]};
    font-size: 20px;
    font-weight: bold;
}}
QLabel[role="statSub"] {{
    color: {COLORS["text_muted"]};
    font-size: 11px;
}}
QLabel[role="errorText"] {{
    color: {COLORS["danger"]};
}}
QLabel[role="successText"] {{
    color: #15803D;
}}
QLabel[role="warningText"] {{
    color: #B45309;
}}
QLabel[role="driveLetter"] {{
    color: {COLORS["text_strong"]};
    font-size: 20px;
    font-weight: bold;
}}
QLabel[role="badge"] {{
    border-radius: 8px;
    padding: 2px 8px;
    font-size: 12px;
    font-weight: bold;
}}

/* ------------------------------- 按钮 */
QPushButton {{
    background: #FFFFFF;
    color: {COLORS["text"]};
    border: 1px solid #D3DAE5;
    border-radius: 8px;
    padding: 6px 14px;
    min-height: 18px;
}}
QPushButton:hover {{
    background: #F1F5FB;
    border-color: #B9C6DA;
}}
QPushButton:pressed {{
    background: #E4EBF6;
}}
QPushButton:disabled {{
    color: #A3AEBD;
    background: #F5F7FA;
    border-color: #E5E9F0;
}}
QPushButton[variant="primary"] {{
    background: {COLORS["accent"]};
    color: #FFFFFF;
    border: 1px solid {COLORS["accent"]};
    font-weight: bold;
}}
QPushButton[variant="primary"]:hover {{
    background: {COLORS["accent_hover"]};
    border-color: {COLORS["accent_hover"]};
}}
QPushButton[variant="primary"]:pressed {{ background: #1E40AF; }}
QPushButton[variant="primary"]:disabled {{
    background: #A9C1F5;
    border-color: #A9C1F5;
    color: #F0F5FF;
}}
QPushButton[variant="danger"] {{
    background: {COLORS["danger"]};
    color: #FFFFFF;
    border: 1px solid {COLORS["danger"]};
    font-weight: bold;
}}
QPushButton[variant="danger"]:hover {{
    background: #B91C1C;
    border-color: #B91C1C;
}}
QPushButton[variant="danger"]:disabled {{
    background: #F2B8B8;
    border-color: #F2B8B8;
    color: #FFF5F5;
}}
QPushButton[variant="chip"] {{
    background: #EEF4FF;
    color: #1D4ED8;
    border: 1px solid #D6E4FF;
    border-radius: 7px;
    padding: 4px 10px;
}}
QPushButton[variant="chip"]:hover {{ background: #DFEAFE; }}
QPushButton[variant="chipActive"] {{
    background: {COLORS["accent"]};
    color: #FFFFFF;
    border: 1px solid {COLORS["accent"]};
    border-radius: 7px;
    padding: 4px 10px;
    font-weight: bold;
}}
QPushButton[variant="plan"] {{
    text-align: left;
    padding: 12px 14px;
    border-radius: 10px;
    background: #F8FAFD;
    border: 1px solid {COLORS["border"]};
}}
QPushButton[variant="plan"]:hover {{
    background: #F0F5FD;
    border-color: #C7D7F2;
}}
QPushButton[variant="plan"]:checked {{
    background: #EAF2FF;
    border: 2px solid {COLORS["accent"]};
    color: {COLORS["text_strong"]};
}}

/* ------------------------------- 输入控件 */
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    background: #FFFFFF;
    border: 1px solid #D3DAE5;
    border-radius: 7px;
    padding: 5px 8px;
    min-height: 18px;
    selection-background-color: {COLORS["accent"]};
    selection-color: #FFFFFF;
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
    border: 1px solid {COLORS["accent"]};
}}
QSpinBox, QDoubleSpinBox {{
    padding: 5px 24px 5px 8px;
}}
QSpinBox::up-button, QDoubleSpinBox::up-button {{
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 18px;
    height: 14px;
    margin: 1px 1px 0px 0px;
    border-left: 1px solid {COLORS["border"]};
    border-top-right-radius: 6px;
    background: #F8FAFD;
}}
QSpinBox::down-button, QDoubleSpinBox::down-button {{
    subcontrol-origin: border;
    subcontrol-position: bottom right;
    width: 18px;
    height: 14px;
    margin: 0px 1px 1px 0px;
    border-left: 1px solid {COLORS["border"]};
    border-bottom-right-radius: 6px;
    background: #F8FAFD;
}}
QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,
QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {{
    background: #E8EEF9;
}}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{
    width: 6px;
    height: 6px;
}}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{
    width: 6px;
    height: 6px;
}}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled {{
    background: #F3F5F9;
    color: #A3AEBD;
}}
QComboBox::drop-down {{
    border: none;
    width: 22px;
}}
QComboBox QAbstractItemView {{
    background: #FFFFFF;
    border: 1px solid #D3DAE5;
    selection-background-color: #E3EDFF;
    selection-color: {COLORS["text"]};
    outline: none;
}}
QCheckBox {{
    spacing: 6px;
    color: {COLORS["text"]};
}}
QCheckBox:disabled {{ color: #A3AEBD; }}

/* ------------------------------- 进度条 */
QProgressBar {{
    border: none;
    background: #E6EBF2;
    border-radius: 5px;
    min-height: 10px;
    max-height: 10px;
    text-align: center;
    color: transparent;
}}
QProgressBar::chunk {{
    background: {COLORS["accent"]};
    border-radius: 5px;
}}

/* ------------------------------- 表格 */
QTableWidget, QTableView {{
    background: #FFFFFF;
    alternate-background-color: #F8FAFD;
    border: 1px solid {COLORS["border"]};
    border-radius: 10px;
    gridline-color: #EEF1F6;
    selection-background-color: #E3EDFF;
    selection-color: {COLORS["text"]};
    outline: none;
}}
QTableView::item {{
    padding: 4px 6px;
    border: none;
}}
QHeaderView {{ background: transparent; }}
QHeaderView::section {{
    background: {COLORS["header_bg"]};
    color: {COLORS["text_secondary"]};
    border: none;
    border-bottom: 1px solid {COLORS["border"]};
    padding: 7px 8px;
    font-weight: bold;
}}
QTableCornerButton::section {{
    background: {COLORS["header_bg"]};
    border: none;
}}
QTableWidget:disabled {{ color: #A3AEBD; }}

/* ------------------------------- 其它 */
QTextBrowser, QPlainTextEdit {{
    background: #F8FAFD;
    border: 1px solid #E9EEF5;
    border-radius: 8px;
    padding: 6px;
}}
QToolTip {{
    background: {COLORS["sidebar"]};
    color: #FFFFFF;
    border: none;
    padding: 6px 8px;
}}
"""


def apply_theme(app) -> None:
    """设置 Fusion 风格、全局字体与 QSS（幂等，可重复调用）。"""
    if app is None:
        return
    try:
        app.setStyle("Fusion")
    except Exception:
        pass
    app.setFont(QFont(FONT_FAMILY, 10))
    app.setStyleSheet(QSS)
