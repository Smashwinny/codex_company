"""临时授权码只在当前对话框中展示，不写入日志、缓存或剪贴板。"""
from __future__ import annotations

import threading

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QPainter, QPixmap
from PyQt6.QtWidgets import QDialog, QLabel, QLineEdit, QPushButton, QVBoxLayout

from ..i18n import tr
from ..scan_channels import PairError, pair


def qr_pixmap(text: str) -> QPixmap:
    import qrcode

    qr = qrcode.QRCode(border=4)
    qr.add_data(text)
    matrix = qr.get_matrix()
    scale = max(1, 288 // len(matrix))
    pix = QPixmap(len(matrix) * scale, len(matrix) * scale)
    pix.fill(Qt.GlobalColor.white)
    painter = QPainter(pix)
    for y, row in enumerate(matrix):
        for x, dark in enumerate(row):
            if dark:
                painter.fillRect(x * scale, y * scale, scale, scale, Qt.GlobalColor.black)
    painter.end()
    return pix


class ScanDialog(QDialog):
    ready = pyqtSignal(str)
    verify = pyqtSignal()
    result_ready = pyqtSignal(dict, str)

    def __init__(self, channel, parent):
        super().__init__(parent)
        self.setWindowTitle(tr("飞书私聊") if channel == "feishu_dm" else tr("微信 ClawBot"))
        self.setFixedWidth(392)
        self.channel = channel
        self.binding = None
        self.stop = threading.Event()
        self.submitted = threading.Event()
        self.code = ""
        layout = QVBoxLayout(self)
        self.hint = QLabel(tr("正在获取二维码…"))
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        self.image = QLabel()
        self.image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image.setFixedHeight(296)
        layout.addWidget(self.image)
        self.entry = QLineEdit()
        self.entry.setEchoMode(QLineEdit.EchoMode.Password)
        self.entry.setMaxLength(16)
        self.submit = QPushButton(tr("确认验证码"))
        self.submit.clicked.connect(self._submit)
        self.entry.returnPressed.connect(self._submit)
        for widget in (self.entry, self.submit):
            layout.addWidget(widget)
            widget.hide()
        cancel = QPushButton(tr("取消"))
        cancel.setAutoDefault(False)
        cancel.clicked.connect(self.reject)
        layout.addWidget(cancel)
        self.ready.connect(self._show_code)
        self.verify.connect(self._verify)
        self.result_ready.connect(self._finish)
        self.finished.connect(self._stop)
        threading.Thread(target=self._run, daemon=True).start()

    def _stop(self):
        self.stop.set()
        self.submitted.set()
        self.image.clear()
        self.entry.clear()
        self.code = ""

    def _show_code(self, text):
        if self.stop.is_set():
            return
        try:
            self.image.setPixmap(qr_pixmap(text))
        except Exception:
            self._finish({}, "无法生成二维码，请更新安装依赖")
            return
        self.hint.setText(tr("用飞书扫码创建个人应用。请核对授权范围后确认。")
                          if self.channel == "feishu_dm" else
                          tr("用微信扫码。可能替换已有 ClawBot 绑定，请先核对。"))

    def _verify(self):
        if self.stop.is_set():
            return
        self.hint.setText(tr("请在此输入微信显示的验证码"))
        self.entry.show()
        self.submit.show()
        self.entry.setFocus()
        self.adjustSize()

    def _submit(self):
        if self.entry.text().strip():
            self.code = self.entry.text().strip()
            self.entry.clear()
            self.entry.hide()
            self.submit.hide()
            self.hint.setText(tr("请在手机上确认"))
            self.submitted.set()

    def _wait_code(self):
        self.submitted.clear()
        if self.stop.is_set():
            return ""
        self.verify.emit()
        return self.code if self.submitted.wait(120) else ""

    def _run(self):
        try:
            data = pair(self.channel, self.stop, self.ready.emit, self._wait_code)
            error = ""
        except PairError as exc:
            data, error = {}, str(exc)
        except Exception:
            data, error = {}, "绑定失败，请检查网络或重试"
        if not self.stop.is_set():
            try:
                self.result_ready.emit(data, error)
            except RuntimeError:
                pass  # 父窗口已退出

    def _finish(self, data, error):
        if self.stop.is_set():
            return
        if error:
            self._stop()
            self.hint.setText(tr(error))
            self.image.hide()
            self.entry.hide()
            self.submit.hide()
            self.adjustSize()
            return
        self.binding = data
        self.accept()
