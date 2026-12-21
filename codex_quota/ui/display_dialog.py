"""连续选择额度窗口；与原生托盘菜单解耦，避免点一次便收起。"""
from __future__ import annotations

from PyQt6.QtCore import QPoint, QSize, Qt
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import (
    QButtonGroup, QToolButton, QCheckBox, QComboBox, QDialog, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QTabBar, QVBoxLayout, QWidget,
)

from ..i18n import language, tr
from .appearance import THEMES
from ..state import key_excluded, toggle_window, window_keys

TABS = (
    ("hud_hidden", "悬浮窗", "勾选的额度项显示在悬浮窗里"),
    ("tray_color_excludes", "托盘取色", "勾选参与取色，图标按勾选项的最低剩余量变色"),
    ("notify_excludes", "重置提醒", "勾选的额度桶回满 100% 时推送手机通知"),
)
LANGUAGES = (("zh", "简体中文"), ("en", "English"), ("ja", "日本語"))


class _Choice(QCheckBox):
    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.translate(11, (self.height() - 17) // 2)
        painter.setPen(QPen(QColor("#08776c" if self.isChecked() else "#97b6bf"), 1.2))
        painter.setBrush(QColor("#08776c" if self.isChecked() else "#ffffff"))
        painter.drawRoundedRect(0, 0, 17, 17, 5, 5)
        if self.isChecked():
            painter.setPen(QPen(QColor("white"), 2, cap=Qt.PenCapStyle.RoundCap))
            painter.drawPolyline(QPoint(4, 9), QPoint(7, 12), QPoint(13, 5))
        painter.end()

    def hitButton(self, pos: QPoint) -> bool:  # noqa: N802
        return self.rect().contains(pos)


class DisplayDialog(QDialog):
    def __init__(self, hud):
        super().__init__(hud)
        self.hud = hud
        self.resize(476, 640)
        self.setStyleSheet("""
            QDialog, QScrollArea, #rows { background: #f0f8f8; border: none; }
            QLabel, QCheckBox, QComboBox, QPushButton, QTabBar { color:#19394b; font-size:13px; }
            QLabel#heading { font-weight:700; font-size:19px; }
            QLabel#hint { color:#536d7b; }
            QToolButton { background:white; border:2px solid transparent; border-radius:9px;
                          font-size:11px; color:#385667; padding:2px; }
            QToolButton:hover, QToolButton:focus { border-color:#7dbcb9; }
            QToolButton:checked { border-color:#08776c; color:#006458; background:#e1f7f3; }
            QTabBar::tab { padding:10px 6px; background:#dfeeee; border-bottom:3px solid transparent; }
            QTabBar::tab:selected { background:white; color:#006961; border-bottom-color:#008879; }
            QPushButton, QComboBox { background:white; border:1px solid #c3dadd; border-radius:8px; padding:7px 12px; }
            QComboBox QAbstractItemView { background:white; color:#19394b; selection-background-color:#12756e; selection-color:white; }
            QPushButton:hover, QCheckBox:hover { background:#def6ef; }
            QPushButton:disabled { color:#829aa3; }
            QPushButton#done { background:#08776c; color:white; padding:8px 24px; }
            QCheckBox { background:white; border-radius:8px; padding:10px; spacing:10px; }
            QCheckBox::indicator { width:19px; height:17px; background:transparent; border:none; }
            QScrollBar:vertical { width:6px; background:transparent; }
            QScrollBar::handle:vertical { background:#93bebe; border-radius:3px; min-height:24px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; }
            QCheckBox:focus, QPushButton:focus, QComboBox:focus { border:1px solid #098579; }
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 16)
        layout.setSpacing(12)
        head = QHBoxLayout()
        self.title = QLabel()
        self.title.setObjectName("heading")
        head.addWidget(self.title, 1)
        self.lang = QComboBox()
        for code, name in LANGUAGES:
            self.lang.addItem(name, code)
        head.addWidget(self.lang)
        layout.addLayout(head)
        self.theme_title = QLabel()
        layout.addWidget(self.theme_title)
        choices = QHBoxLayout()
        choices.setSpacing(5)
        self.theme_group = QButtonGroup(self)
        self.theme_buttons = {}
        for key, theme in THEMES.items():
            button = QToolButton()
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            button.setIcon(theme.preview())
            button.setIconSize(QSize(56, 34))
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setFixedSize(68, 64)
            button.setCheckable(True)
            button.setChecked(key == hud.theme_id)
            button.clicked.connect(lambda _, k=key: hud.change_theme(k))
            self.theme_group.addButton(button)
            self.theme_buttons[key] = button
            choices.addWidget(button)
        layout.addLayout(choices)
        self.tabs = QTabBar()
        self.tabs.setExpanding(True)
        for _, title, _ in TABS:
            self.tabs.addTab(tr(title))
        layout.addWidget(self.tabs)
        self.hint = QLabel()
        self.hint.setObjectName("hint")
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        bar = QHBoxLayout()
        self.count = QLabel()
        bar.addWidget(self.count, 1)
        self.all_btn = QPushButton()
        self.none_btn = QPushButton()
        for btn in (self.all_btn, self.none_btn):
            bar.addWidget(btn)
        layout.addLayout(bar)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.rows = QWidget()
        self.rows.setObjectName("rows")
        self.listing = QVBoxLayout(self.rows)
        self.listing.setContentsMargins(0, 0, 0, 0)
        self.listing.setSpacing(5)
        self.listing.setAlignment(Qt.AlignmentFlag.AlignTop)
        scroll.setWidget(self.rows)
        layout.addWidget(scroll, 1)
        self.boxes: dict[str, QCheckBox] = {}
        self.empty = QLabel()
        self.listing.addWidget(self.empty)
        bottom = QHBoxLayout()
        self.saved = QLabel()
        bottom.addWidget(self.saved, 1)
        self.done_btn = QPushButton()
        self.done_btn.setObjectName("done")
        bottom.addWidget(self.done_btn)
        layout.addLayout(bottom)
        for btn in self.findChildren(QPushButton):
            btn.setAutoDefault(False)
        self.tabs.currentChanged.connect(self.sync)
        self.lang.activated.connect(lambda _: hud.change_language(self.lang.currentData()))
        self.all_btn.clicked.connect(lambda: self._change(True))
        self.none_btn.clicked.connect(lambda: self._change(False))
        self.done_btn.clicked.connect(self.accept)
        hud.state_changed.connect(self._on_state)
        hud.language_changed.connect(self.retranslate)
        self.retranslate()

    def retranslate(self) -> None:
        self.setWindowTitle(tr("显示与提醒"))
        self.title.setText(self.windowTitle())
        self.theme_title.setText(tr("悬浮窗主题"))
        locale = [code for code, _ in LANGUAGES].index(language())
        for key, button in self.theme_buttons.items():
            name = THEMES[key].names[locale]
            button.setText(name)
            button.setAccessibleName(name)
        self.lang.setAccessibleName(tr("界面语言"))
        self.lang.setCurrentIndex(self.lang.findData(language()))
        for i, (_, title, _) in enumerate(TABS):
            self.tabs.setTabText(i, tr(title))
        self.all_btn.setText(tr("全选"))
        self.none_btn.setText(tr("全不选"))
        self.done_btn.setText(tr("完成"))
        self.saved.setText(tr("自动保存"))
        self.empty.setText(tr("等待额度数据"))
        self.sync()

    def _on_state(self, _views) -> None:
        if self.isVisible():
            self.sync()

    def sync(self) -> None:
        field, _, hint = TABS[self.tabs.currentIndex()]
        self.hint.setText(tr(hint))
        items = dict(window_keys(self.hud._current_views()))
        excluded = self.hud._settings.get(field) or []
        for key in self.boxes.keys() - items.keys():
            box = self.boxes.pop(key)
            self.listing.removeWidget(box)
            box.hide()
            box.deleteLater()
        selected = 0
        for index, (key, label) in enumerate(items.items()):
            box = self.boxes.get(key)
            if box is None:
                box = self.boxes[key] = _Choice()
                box.setCursor(Qt.CursorShape.PointingHandCursor)
                box.clicked.connect(lambda checked, k=key: self._change(checked, k))
                self.listing.insertWidget(index, box)
            box.setText(label.replace("&", "&&"))
            box.setChecked(not key_excluded(key, excluded))
            selected += int(box.isChecked())
        self.empty.setVisible(not items)
        self.count.setText(tr("已选 {n} / {total}").format(n=selected, total=len(items)))
        self.none_btn.setEnabled(selected > 0)
        self.all_btn.setEnabled(selected < len(items))

    def _change(self, checked: bool, key: str | None = None) -> None:
        field = TABS[self.tabs.currentIndex()][0]
        excluded = set(self.hud._settings.get(field) or [])
        keys = list(self.boxes)
        for item in ([key] if key else keys):
            if key_excluded(item, excluded) == checked:
                excluded = toggle_window(excluded, item, keys)
        self.hud._settings.set(field, sorted(excluded))
        self.hud._apply()
