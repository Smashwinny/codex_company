"""监听线程只投递消息，Qt 主线程执行状态操作，后台发送回执。"""
from __future__ import annotations

import threading
import time

from codex_quota.ui.phone_commands import PhoneCommandBridge


def test_phone_command_thread_boundary_and_close(qapp):
    ui_id = threading.get_ident()
    handled = []
    sent = threading.Event()
    release = threading.Event()
    def handle(msg):
        handled.append((msg, threading.get_ident()))
        return 'reply', ''
    def publish(*args, **kwargs):
        assert threading.get_ident() != ui_id
        sent.set()
        release.wait(2)
    bridge = PhoneCommandBridge(handle, publish)
    try:
        listener = threading.Thread(target=lambda: bridge.received.emit('list'))
        listener.start()
        listener.join(1)
        assert not handled  # 主线程尚未处理事件
        qapp.processEvents()
        assert handled == [('list', ui_id)]
        assert sent.wait(1)
        # publish 仍在阻塞，主线程依然能处理下条指令。
        bridge.received.emit('help')
        qapp.processEvents()
        assert handled[-1] == ('help', ui_id)
        bridge.received.emit('must-not-run')
        bridge.close()
        qapp.processEvents()
        assert len(handled) == 2
    finally:
        release.set()
        bridge.close()
        bridge.deleteLater()
