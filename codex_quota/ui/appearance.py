"""桌面外观预设。只改变绘制，不影响告警阈值或额度含义。"""
from __future__ import annotations

from dataclasses import dataclass

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPixmap


@dataclass(frozen=True)
class Appearance:
    names: tuple[str, str, str]  # 中、英、日
    background: tuple[str, str, str]
    card: str
    border: str
    text: str
    muted: str
    accent: str
    track: str
    fill: tuple[str, str]
    radius: int
    bar: str = "round"
    dark: bool = False

    @property
    def warning(self) -> str:
        if self.bar == "flat":
            return "#d29922"
        return "#ffca69" if self.dark else "#995308"

    @property
    def critical(self) -> str:
        return "#ff8792" if self.dark else "#ba3050"

    def gradient(self, width: int, height: int) -> QLinearGradient:
        gradient = QLinearGradient(0, 0, width, height)
        for stop, color in zip((0, 0.55, 1), self.background):
            gradient.setColorAt(stop, QColor(color))
        return gradient

    def preview(self) -> QIcon:
        pix = QPixmap(112, 68)
        pix.setDevicePixelRatio(2)
        pix.fill(Qt.GlobalColor.transparent)
        p = QPainter(pix)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self.gradient(56, 34))
        p.drawRoundedRect(0, 0, 56, 34, 5, 5)
        p.setBrush(QColor(self.card))
        p.drawRoundedRect(4, 5, 48, 24, self.radius / 4, self.radius / 4)
        p.fillRect(9, 10, 16, 3, QColor(self.text))
        p.fillRect(9, 18, 38, 4, QColor(self.track))
        p.fillRect(9, 18, 25, 4, QColor(self.fill[0]))
        p.end()
        return QIcon(pix)


MINT = Appearance(
    ("薄荷蓝", "Mint", "ミント"), ("#bcf2e6", "#d7f1fd", "#bedaef"),
    "#ffffff", "#ffffff", "#123647", "#58717e", "#007669", "#e4eff2",
    ("#12b99c", "#158dbc"), 13,
)
THEMES = {
    "mint": MINT,
    "classic": Appearance(
        ("经典黑", "Classic", "クラシック"), ("#0d1117",) * 3,
        "transparent", "transparent", "#e6edf3", "#8b949e", "#3fb950", "#30363d",
        ("#3fb950", "#3fb950"), 0, "flat", True,
    ),
    "aurora": Appearance(
        ("极光", "Aurora", "オーロラ"), ("#162c51", "#124254", "#302655"),
        "#111e36", "#36506a", "#f2f8ff", "#a7bad4", "#6ceddf", "#2b3b57",
        ("#44ead6", "#8993ff"), 14, "segments", True,
    ),
    "paper": Appearance(
        ("暖纸", "Linen", "生成り"), ("#fff5dd", "#f6edda", "#f4e0bc"),
        "#fffaf0", "#dac7a6", "#473625", "#79614a", "#366548", "#eae0cc",
        ("#49876c", "#347056"), 3, "rule",
    ),
    "iris": Appearance(
        ("紫藤", "Iris", "藤色"), ("#e4dbff", "#f9ddea", "#d8defd"),
        "#fffaff", "#ffffff", "#392654", "#716080", "#7241ae", "#ece4f5",
        ("#8666df", "#cb65ad"), 18,
    ),
    "terminal": Appearance(
        ("终端", "Terminal", "端末"), ("#071c18", "#061615", "#071e20"),
        "#09221e", "#256253", "#d8fff0", "#91bcaf", "#67f5ac", "#183c35",
        ("#48ed97", "#48ed97"), 1, "blocks", True,
    ),
}


def resolve_theme(value: object) -> str:
    return value if isinstance(value, str) and value in THEMES else "mint"
