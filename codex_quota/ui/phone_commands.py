"""手机命令的 Qt 线程边界：状态操作在主线程，通知网络发送在后台。"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from PyQt6.QtCore import QObject, Qt, pyqtSignal, pyqtSlot


class PhoneCommandBridge(QObject):
    """在 UI 线程创建；监听线程只能调用 received.emit。"""

    received = pyqtSignal(str)

    def __init__(self, handle: Callable[[str], tuple[str, str]], publish: Callable,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._handle = handle
        self._publish = publish
        self._closed = False
        self._sender = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ntfy-reply")
        self.received.connect(self._dispatch, Qt.ConnectionType.QueuedConnection)

    @pyqtSlot(str)
    def _dispatch(self, message: str) -> None:
        if self._closed:
            return
        # PyQt6 槽内未捕获异常会直接 abort 整个进程：一条异常命令不能带崩悬浮窗
        try:
            body, click = self._handle(message)
        except Exception:
            logging.getLogger("codex_quota").exception("手机命令处理失败: %r", message)
            return
        if body:
            self._sender.submit(self._publish, "codex-quota", body, tags="link", click=click)

    def close(self) -> None:
        """丢弃退出期间的排队命令/回执；在途发送由 notifier 超时限制。"""
        self._closed = True
        self._sender.shutdown(wait=False, cancel_futures=True)
