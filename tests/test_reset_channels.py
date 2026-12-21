"""多路推送只使用内存响应，不读取真实配置，不发送网络请求。"""
from __future__ import annotations

import io
import json
import threading
import time
from types import SimpleNamespace

import pytest

from codex_quota.notify import NtfyNotifier, ResetWatcher, notify_resets
from codex_quota.reset_channels import configure_channels, send_reset
from codex_quota.ui.notify_dialog import NotifyGuideDialog
from tests.test_notify import snap_with

HOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/fixture"
KEY = "SCTfixture"


def test_missed_full_sample_and_still_active_window():
    watcher = ResetWatcher()
    calls = []
    target = SimpleNamespace(publish=lambda title, body: calls.append(body))
    now = time.time()
    for offset, used, end in [(-30, 99, 0), (5, 5, 604800), (10, 6, 604800), (20, 0, 604800)]:
        snap = snap_with(used)
        snap.fetched_at = now + offset
        snap.primary_limit.primary.reset_at = now + end
        notify_resets(target, watcher, "codex", "Codex", snap)
    assert len(calls) == 1 and "95%" in calls[0] and "100%" not in calls[0]


@pytest.mark.parametrize("end", [None, 100, 604800])
def test_deadline_change_before_reset_is_not_recovery(end):
    watcher = ResetWatcher()
    old = snap_with(95)
    old.primary_limit.primary.reset_at = old.fetched_at + 80
    watcher.check("codex", old)
    new = snap_with(5)
    new.primary_limit.primary.reset_at = new.fetched_at + end if end else None
    assert not watcher.check("codex", new)


@pytest.mark.parametrize("name,value", [("serverchan", KEY), ("feishu", HOOK)])
def test_business_status_and_redaction(name, value, monkeypatch, caplog):
    requests = []

    def fake(req, **kwargs):
        requests.append(req)
        response = io.BytesIO(b'{"code":0}' if len(requests) == 1 else b'{"code":19021}')
        response.status = 200
        return response

    monkeypatch.setattr("urllib.request.urlopen", fake)
    assert send_reset(name, value, "title", "body")
    assert b"body" in requests[0].data
    assert not send_reset(name, value, "title", "body")
    assert not send_reset(name, value + "?invalid", "title", "body")
    assert len(requests) == 2
    assert value not in caplog.text


def test_blocked_ntfy_does_not_block_other_queues(monkeypatch):
    release = threading.Event()
    delivered = set()
    notifier = NtfyNotifier(topic="fixture")
    configure_channels(notifier, {"feishu": HOOK, "serverchan": KEY})
    monkeypatch.setattr(notifier, "publish", lambda *a, **kw: release.wait(3))
    monkeypatch.setattr("codex_quota.reset_channels.send_reset", lambda name, *a: delivered.add(name) or True)
    try:
        watcher = ResetWatcher()
        watcher.check("codex", snap_with(70))
        notify_resets(notifier, watcher, "codex", "Codex", snap_with(0))
        start = time.monotonic()
        while len(delivered) < 2 and time.monotonic() - start < 2:
            time.sleep(.01)
        assert delivered == {"serverchan", "feishu"}
        assert len(notifier._load_outbox()) == 1
        for channel in notifier.channels:
            assert KEY not in json.dumps(channel._load_outbox())
    finally:
        release.set()
        notifier.close()


def test_configuration_apply_and_disable(qapp):
    notifier = NtfyNotifier(topic="fixture")
    dialog = NotifyGuideDialog(notifier)
    dialog.fields["feishu"].setText("https://invalid.example/")
    dialog._save()
    assert not notifier.channels
    dialog.fields["feishu"].setText(HOOK)
    dialog._save()
    assert len(notifier.channels) == 1
    dialog.fields["feishu"].clear()
    dialog._save()
    assert not notifier.channels
    notifier.close()
    dialog.deleteLater()
