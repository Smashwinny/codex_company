"""ntfy 订阅指引对话框：把"手机上要做什么"一次说清。

首次生成主题时自动弹出一次（订阅关系刚建立，正是用户最需要指引的时刻）；
之后随时可从托盘菜单"手机通知（ntfy）订阅指引"再次打开。
主题即凭证：每个可复制项旁边都有复制按钮，最后给"发送测试推送"验证链路。
"""

from __future__ import annotations

import threading

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..i18n import tr
from ..notify import NtfyNotifier
from ..reset_channels import configure_channels, send_reset, valid_channel
from ..scan_channels import ImageError, WeixinError, forget_session, send_direct
from ..settings import Settings
from .quota_image import quota_png
from .scan_dialog import ScanDialog
from .theme import DIALOG_STYLE, FG_DIM, style_section, style_subtitle, style_title


def _card() -> tuple[QFrame, QVBoxLayout]:
    card = QFrame()
    card.setProperty("card", True)
    lay = QVBoxLayout(card)
    lay.setContentsMargins(14, 10, 14, 10)
    lay.setSpacing(8)
    return card, lay


class NotifyGuideDialog(QDialog):
    tested = pyqtSignal(str, bool, str)

    def __init__(self, notifier: NtfyNotifier, parent: QWidget | None = None, *, first_run: bool = False):
        super().__init__(parent)
        self.setWindowTitle(tr("手机通知（ntfy）订阅指引"))
        self.setModal(True)
        self.setMinimumWidth(600)
        self.setStyleSheet(DIALOG_STYLE)
        self._notifier = notifier
        self._settings = getattr(parent, "_settings", None) or Settings()
        self.tested.connect(self._tested)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)

        title = QLabel(style_title("📱 " + tr("手机通知（ntfy）")))
        title.setTextFormat(Qt.TextFormat.RichText)
        subtitle = QLabel(style_subtitle(
            tr("此框只在首次生成主题时自动弹出一次；之后可从托盘菜单再次打开")))
        subtitle.setTextFormat(Qt.TextFormat.RichText)
        lay.addWidget(title)
        lay.addWidget(subtitle)

        tabs = QTabWidget()
        tabs.setStyleSheet("""
            QTabWidget::pane {border: none;}
            QTabBar::tab {padding: 8px 16px; color: #aab9cc; background: #161b22;}
            QTabBar::tab:selected {color: #ffffff; background: #245db3;}
        """)
        lay.addWidget(tabs)
        guide = QWidget()
        guide_lay = QVBoxLayout(guide)
        guide_lay.setContentsMargins(0, 8, 0, 0)
        # ① 订阅：收推送
        sub_card, sub_lay = _card()
        sub_lay.addWidget(self._section(tr("① 订阅（收额度重置 / 访问地址推送）")))
        sub_lay.addWidget(self._hint(tr(
            "手机安装 ntfy App → 添加订阅下面这个主题；"
            "或在手机浏览器直接打开订阅链接，按提示跳转 App")))
        sub_lay.addLayout(self._copy_row(tr("主题"), notifier.topic))
        sub_lay.addLayout(self._copy_row(tr("订阅链接"), notifier.subscribe_url))
        guide_lay.addWidget(sub_card)

        # ② 反向触发：要访问地址
        cmd_topic = notifier.topic + "-cmd"
        cmd_card, cmd_lay = _card()
        cmd_lay.addWidget(self._section(tr("② 反向触发（想用手机看时，主动要地址）")))
        cmd_lay.addWidget(self._hint(tr(
            "在 ntfy App 里再订阅下面的命令主题。想用手机看仪表盘时向它发送 url "
            "——电脑回推当前地址，点通知直达网页；发送 列表 查看各额度提醒开关；"
            "链接失效时发送 urlrestartcmd 重建公网地址；发送 zai5 on / zai5 off 开关 GLM 5小时重置提醒，zai on / zai off 开关 GLM 全部提醒；发送 help 查看指令")))
        cmd_lay.addLayout(self._copy_row(tr("命令主题"), cmd_topic))
        guide_lay.addWidget(cmd_card)

        # ③ 验证链路
        test_card, test_lay = _card()
        config = self._settings.get("reset_channels")
        if not isinstance(config, dict):
            config = {}
        disabled = config.get("disabled", [])
        if not isinstance(disabled, list):
            disabled = []
        self.fields = {}
        self.buttons = {}
        self.checks = {}
        self.bindings = {}
        self.images = {}
        self.image_buttons = {}
        image_channels = config.get("images", [])
        if not isinstance(image_channels, list):
            image_channels = []
        self.bind_buttons = {}
        self.remove_buttons = {}
        test_lay.addWidget(self._section(tr("额度重置提醒")))
        test_lay.addWidget(self._hint(tr("可同时勾选多个通道。停用保留绑定，手机命令和网址仍走 ntfy。")))
        for channel, label in (("ntfy", "ntfy"), ("feishu_dm", tr("飞书私聊")), ("weixin", tr("微信 ClawBot"))):
            row = QHBoxLayout()
            check = self.checks[channel] = QCheckBox(label)
            row.addWidget(check, 1)
            if channel != "ntfy":
                bind = self.bind_buttons[channel] = QPushButton()
                bind.setAutoDefault(False)
                bind.clicked.connect(lambda _, c=channel: self._bind(c))
                row.addWidget(bind)
                remove = self.remove_buttons[channel] = QPushButton(tr("移除"))
                remove.setAutoDefault(False)
                remove.clicked.connect(lambda _, c=channel: self._update_binding(c, None))
                row.addWidget(remove)
            btn = self.buttons[channel] = QPushButton(tr("发送测试推送"))
            btn.setAutoDefault(False)
            btn.clicked.connect(lambda _, c=channel: self._send_test(c))
            row.addWidget(btn)
            if channel != "ntfy":
                image = self.images[channel] = QCheckBox(tr("重置时发长图"))
                image.setChecked(channel in image_channels)
                image_btn = self.image_buttons[channel] = QPushButton(tr("发送额度图"))
                image_btn.setAutoDefault(False)
                image_btn.clicked.connect(lambda _, c=channel: self._send_test(c, image=True))
                self._update_binding(channel, config.get(channel))
            check.setChecked(check.isEnabled() and channel not in disabled)
            test_lay.addLayout(row)
            if channel != "ntfy":
                extra = QHBoxLayout()
                extra.setContentsMargins(24, 0, 0, 5)
                extra.addWidget(image)
                extra.addStretch()
                extra.addWidget(image_btn)
                test_lay.addLayout(extra)
        test_lay.addWidget(self._hint(tr("长图包含所有未隐藏的额度和余额。手动发送无需保存。")))
        test_lay.addWidget(self._hint(tr("微信绑定后先给机器人发一条消息。长期不互动可能停推。")))
        test_lay.addWidget(self._hint(tr("授权信息以明文保存在本机。移除仅清除本机配置。")))
        manual, manual_lay = _card()
        manual_lay.addWidget(self._section(tr("同时推送额度重置（可选）")))
        manual_lay.addWidget(self._hint(tr("仅发送额度提醒。凭据保存在本机，清空并保存即可停用。")))
        for channel, label in (("feishu", tr("飞书群机器人 Webhook")), ("serverchan", tr("微信 · Server酱 Turbo SendKey"))):
            row = QHBoxLayout()
            field = QLineEdit()
            field.setMinimumHeight(34)
            field.setPlaceholderText("https://open.feishu.cn/…" if channel == "feishu" else "SCT…")
            field.setAccessibleName(label)
            field.setEchoMode(QLineEdit.EchoMode.Password)
            if isinstance(config, dict) and valid_channel(channel, config.get(channel)):
                field.setText(config[channel])
            self.fields[channel] = field
            btn = QPushButton(tr("发送测试推送"))
            btn.setAutoDefault(False)
            btn.clicked.connect(lambda _, c=channel: self._send_test(c))
            self.buttons[channel] = btn
            check = self.checks[channel] = QCheckBox(label)
            check.setChecked(bool(field.text()) and channel not in disabled)
            field.textChanged.connect(lambda text, box=check: box.setChecked(bool(text.strip())))
            row.addWidget(check)
            row.addWidget(field, 1)
            row.addWidget(btn)
            manual_lay.addLayout(row)
        manual_lay.addStretch()
        self.feedback = QLabel()
        self.feedback.setWordWrap(True)
        lay.addWidget(self.feedback)
        test_lay.addStretch()
        tabs.addTab(test_card, tr("推送通道"))
        tabs.addTab(manual, tr("手动配置"))
        tabs.addTab(guide, tr("ntfy 订阅与命令"))
        if first_run:
            tabs.setCurrentWidget(guide)

        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel = QPushButton(tr("取消"))
        cancel.clicked.connect(self.reject)
        btns.addWidget(cancel)
        close = QPushButton(tr("保存"))
        close.setProperty("primary", True)
        close.setDefault(True)
        close.clicked.connect(self._save)
        btns.addWidget(close)
        lay.addLayout(btns)
        self.adjustSize()

    # ---------- 构建 ----------

    @staticmethod
    def _section(text: str) -> QLabel:
        lbl = QLabel(style_section(text))
        lbl.setTextFormat(Qt.TextFormat.RichText)
        return lbl

    @staticmethod
    def _hint(text: str) -> QLabel:
        lbl = QLabel(f"<span style='color:{FG_DIM}'>{text}</span>")
        lbl.setTextFormat(Qt.TextFormat.RichText)
        lbl.setWordWrap(True)
        return lbl

    @staticmethod
    def _copy_row(name: str, value: str) -> QHBoxLayout:
        row = QHBoxLayout()
        lbl = QLabel(f"<b>{name}</b>：<span style='color:{FG_DIM}'>{value}</span>")
        lbl.setTextFormat(Qt.TextFormat.RichText)
        lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lbl.setWordWrap(True)
        btn = QPushButton(tr("复制"))
        btn.clicked.connect(lambda _=False, v=value, b=btn: NotifyGuideDialog._copy(v, b))
        row.addWidget(lbl, stretch=1)
        row.addWidget(btn)
        return row

    @staticmethod
    def _copy(value: str, btn: QPushButton) -> None:
        QGuiApplication.clipboard().setText(value)
        btn.setText(tr("已复制"))

    # ---------- 动作 ----------

    def _bind(self, channel):
        dialog = ScanDialog(channel, self)
        if dialog.exec():
            self._update_binding(channel, dialog.binding)
            self.feedback.setText(tr("已授权，请测试后保存"))
        dialog.deleteLater()

    def _update_binding(self, channel, data):
        bound = valid_channel(channel, data)
        if bound:
            self.bindings[channel] = data
        else:
            self.bindings.pop(channel, None)
        self.checks[channel].setEnabled(bound)
        self.checks[channel].setChecked(bound)
        self.bind_buttons[channel].setText(tr("重新扫码") if bound else tr("扫码绑定"))
        self.remove_buttons[channel].setVisible(bound)
        self.buttons[channel].setEnabled(bound)
        self.images[channel].setEnabled(bound)
        if not bound:
            self.images[channel].setChecked(False)
        self.image_buttons[channel].setEnabled(bound and hasattr(self.parent(), "_current_views"))

    def _save(self) -> None:
        config = {k: field.text().strip() for k, field in self.fields.items() if field.text().strip()}
        for name, value in config.items():
            if not valid_channel(name, value):
                self.feedback.setText(tr("请检查机器人地址或 SendKey 格式"))
                self.fields[name].setFocus()
                return
        config.update(self.bindings)
        config["images"] = [k for k, box in self.images.items() if box.isChecked() and k in self.bindings]
        config["disabled"] = [k for k, box in self.checks.items()
                              if not box.isChecked() and (k == "ntfy" or k in config)]
        old = self._settings.get("reset_channels")
        previous = old.get("weixin") if isinstance(old, dict) else None
        if not self._settings.set("reset_channels", config):
            self.feedback.setText(tr("无法保存设置，请检查目录权限"))
            return
        configure_channels(self._notifier, config)
        if valid_channel("weixin", previous) and previous != config.get("weixin"):
            forget_session(previous)
        self.accept()

    def _send_test(self, channel: str, *, image: bool = False) -> None:
        value = self.fields[channel].text().strip() if channel in self.fields else self.bindings.get(channel)
        if channel != "ntfy" and not valid_channel(channel, value):
            self.feedback.setText(tr("请检查机器人地址或 SendKey 格式"))
            return
        png = None
        if image:
            try:
                png = quota_png(self.parent()._current_views(), self._settings)
            except Exception:
                self.feedback.setText(tr("无法生成长图，请检查可见额度"))
                return
        self.buttons[channel].setEnabled(False)
        if channel in self.image_buttons:
            self.image_buttons[channel].setEnabled(False)
        self.feedback.setText(tr("正在发送额度图…") if image else tr("测试中…"))
        body = tr("额度提醒 · 测试推送")

        def run():
            detail = ""
            try:
                if channel == "ntfy":
                    ok = self._notifier.publish("codex-quota", body)
                elif channel in ("weixin", "feishu_dm"):
                    ok = send_direct(channel, value, body, 12, png=png)
                else:
                    ok = send_reset(channel, value, "codex-quota", body)
            except (WeixinError, ImageError) as exc:
                ok, detail = False, str(exc)
            except Exception:
                ok = False
            try:
                self.tested.emit(channel, ok, detail)
            except RuntimeError:
                pass  # 用户在网络返回前关闭了窗口

        threading.Thread(target=run, daemon=True).start()

    def _tested(self, channel: str, ok: bool, detail: str) -> None:
        self.buttons[channel].setEnabled(channel not in self.bind_buttons or channel in self.bindings)
        if channel in self.image_buttons:
            self.image_buttons[channel].setEnabled(channel in self.bindings and hasattr(self.parent(), "_current_views"))
        status = tr("服务端已接收，请核对手机") if ok else tr("发送失败，请检查网络和配置")
        if channel in self.image_buttons:
            channel = self.checks[channel].text()
            if detail:
                status = tr(detail)
        self.feedback.setText(f"{channel} · {status}")
