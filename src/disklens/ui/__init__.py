"""DiskLens 桌面界面（PySide6 Essentials，不使用 WebEngine）。

- ``theme.py``   配色 / 全局 QSS / 格式化辅助
- ``widgets.py`` 卡片、统计卡、使用率条与手绘矩形树图
- ``workers.py`` QThread 后台任务（扫描 / 查重 / 方案 / 执行 / 恢复 / 清除）
- ``pages.py``   八个页面（总览 / 空间分析 / 重复文件 / 软件资源 / 变化追踪 / 清理中心 / 操作记录 / 知识库）
- ``app.py``     MainWindow 与 ``main(argv=None) -> int``
"""
from __future__ import annotations

__all__ = ["main"]


def main(argv: list[str] | None = None) -> int:
    from .app import main as _main

    return _main(argv)
