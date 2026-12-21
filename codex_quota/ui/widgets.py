"""GUI 自绘组件。"""

from __future__ import annotations

from typing import Optional

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import QWidget

from .appearance import Appearance, MINT

# 三档阈值（按剩余量百分比）：默认 绿 >30 / 黄 ≤30 / 红 ≤10，
# 可在 settings.json 或托盘菜单"告警阈值"调整（set_thresholds 即时生效）
WARN_THRESHOLD = 30.0
CRIT_THRESHOLD = 10.0
COLOR_OK = QColor("#3fb950")
COLOR_WARN = QColor("#d29922")
COLOR_CRIT = QColor("#f85149")
COLOR_UNKNOWN = QColor("#8b949e")


def quota_ink(color: QColor, theme: Appearance = MINT) -> str:
    """阈值含义不变，文字颜色按背景调整对比度。"""
    if theme.bar == "flat":
        return color.name()
    return {COLOR_OK.name(): theme.accent, COLOR_WARN.name(): theme.warning,
            COLOR_CRIT.name(): theme.critical}.get(color.name(), theme.muted)


def toolbar_icon(name: str, theme: Appearance = MINT) -> QIcon:
    """按两倍像素绘制，避免系统字体缺少工具栏字形。"""
    pixmap = QPixmap(48, 48)
    pixmap.setDevicePixelRatio(2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(theme.text), 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    if name == "display":
        for y, x in ((7, 9), (17, 15)):
            painter.drawLine(3, y, x - 3, y)
            painter.drawLine(x + 3, y, 21, y)
            painter.drawEllipse(QPointF(x, y), 2.6, 2.6)
    elif name == "add":
        painter.drawLine(4, 12, 20, 12)
        painter.drawLine(12, 4, 12, 20)
    elif name == "refresh":
        painter.drawArc(QRectF(4, 4, 16, 16), 35 * 16, 303 * 16)
        painter.drawLine(19, 3, 19, 8)
        painter.drawLine(14, 8, 19, 8)
    elif name == "hide":
        painter.drawLine(5, 5, 19, 19)
        painter.drawLine(5, 19, 19, 5)
    elif name == "brand":
        gradient = QLinearGradient(1, 0, 22, 24)
        gradient.setColorAt(0, QColor(theme.fill[0]))
        gradient.setColorAt(1, QColor(theme.fill[1]))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(gradient)
        painter.drawRoundedRect(QRectF(0, 0, 24, 24), 7, 7)
        pen.setColor(QColor("#ffffff"))
        pen.setWidthF(2.6)
        painter.setPen(pen)
        for x, y in ((6, 14), (12, 10), (18, 6)):
            painter.drawLine(x, 17, x, y)
    painter.end()
    return QIcon(pixmap)


def set_thresholds(warn: float, crit: float) -> None:
    """全局设置告警阈值（黄线/红线）。要求 0 < crit < warn ≤ 100，否则抛 ValueError。"""
    if not (0 < crit < warn <= 100):
        raise ValueError(f"无效阈值: warn={warn} crit={crit}（要求 0 < crit < warn ≤ 100）")
    global WARN_THRESHOLD, CRIT_THRESHOLD
    WARN_THRESHOLD = float(warn)
    CRIT_THRESHOLD = float(crit)


def threshold_color(remaining_percent: Optional[float]) -> QColor:
    if remaining_percent is None:
        return COLOR_UNKNOWN
    if remaining_percent <= CRIT_THRESHOLD:
        return COLOR_CRIT
    if remaining_percent <= WARN_THRESHOLD:
        return COLOR_WARN
    return COLOR_OK


def abs_level_color(level: Optional[str]) -> QColor:
    """余额型告警等级着色（crit/warn/ok）。"""
    return {"crit": COLOR_CRIT, "warn": COLOR_WARN, "ok": COLOR_OK}.get(
        level or "", COLOR_UNKNOWN)


class QuotaBar(QWidget):
    """圆角进度条，填充部分表示剩余额度。remaining 为 None 时显示灰色空槽（未知）。"""

    def __init__(self, parent: Optional[QWidget] = None, *, theme: Appearance = MINT):
        super().__init__(parent)
        self._remaining: Optional[float] = None
        self._stale = False
        self.theme = theme
        self.setFixedHeight({"flat": 10, "rule": 5}.get(theme.bar, 8))
        self.setMinimumWidth(120)

    def set_remaining(self, remaining_percent: Optional[float], *, stale: bool = False) -> None:
        self._remaining = remaining_percent
        self._stale = stale
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self.rect()
        radius = 0 if self.theme.bar in ("rule", "blocks") else rect.height() / 2
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(self.theme.track))
        p.drawRoundedRect(rect, radius, radius)
        if self._remaining is not None and self._remaining > 0:
            ratio = min(max(self._remaining, 0), 100) / 100
            fill = rect.adjusted(0, 0, 0, 0)
            if self.theme.bar == "flat":
                fill.setWidth(int(rect.width() * ratio))
            else:
                fill.setWidth(max(2, round(rect.width() * ratio)))
            # 进度极小时保证圆角不超出填充宽度
            r = min(radius, fill.width() / 2)
            if self._stale:
                p.setBrush(COLOR_UNKNOWN)
            elif self.theme.bar == "flat":
                p.setBrush(threshold_color(self._remaining))
            else:
                color = threshold_color(self._remaining)
                start, end = {
                    "#3fb950": self.theme.fill,
                    "#d29922": ("#ffc65c", "#e5891e"),
                    "#f85149": ("#fc8481", "#e04065"),
                }[color.name()]
                gradient = QLinearGradient(0, 0, fill.width(), 0)
                gradient.setColorAt(0, QColor(start))
                gradient.setColorAt(1, QColor(end))
                p.setBrush(gradient)
            p.drawRoundedRect(fill, r, r)
        if self.theme.bar in ("segments", "blocks"):
            step = 17 if self.theme.bar == "segments" else 7
            for x in range(step, rect.width(), step):
                p.fillRect(x, 0, 2, rect.height(), QColor(self.theme.card))
        p.end()
