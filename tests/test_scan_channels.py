"""扫码、私聊、取消与通道选择。所有网络请求均使用模拟响应。"""
from __future__ import annotations

import threading

import pytest

from codex_quota import scan_channels as sc
from codex_quota.notify import NtfyNotifier, ResetWatcher, notify_resets
from codex_quota.reset_channels import configure_channels, send_reset
from codex_quota.ui.notify_dialog import NotifyGuideDialog
from codex_quota.ui.scan_dialog import ScanDialog, qr_pixmap
from tests.test_notify import snap_with

FS = {"client_id": "cli_example", "client_secret": "fixture", "open_id": "ou_fixture"}
WX = {"bot_token": "fixture", "baseurl": sc.WEIXIN, "ilink_user_id": "recipient"}
BEGIN = {"verification_uri_complete": "https://accounts.feishu.cn/example?id=x", "device_code": "fake"}


class NoWait(threading.Event):
    def wait(self, timeout=None):
        return self.is_set()


def fake_network(monkeypatch, *responses):
    calls = []
    stream = iter(responses)

    def request(url, payload=None, **kw):
        calls.append((url, payload, kw))
        return next(stream)

    monkeypatch.setattr(sc, "_request", request)
    return calls


def test_feishu_pair_and_send(monkeypatch):
    calls = fake_network(monkeypatch, {"supported_auth_methods": ["client_secret"]}, BEGIN,
                         {"error": "authorization_pending"}, {"error": "slow_down"},
                         {"client_id": FS["client_id"], "client_secret": "fixture",
                          "user_info": {"open_id": FS["open_id"]}},
                         {"code": 0, "tenant_access_token": "temporary"}, {"code": 0})
    shown = []
    data = sc.pair("feishu_dm", NoWait(), shown.append, lambda: "")
    assert data == FS and len(shown) == 1
    assert send_reset("feishu_dm", data, "title", "测试")
    assert calls[-1][1]["receive_id"] == FS["open_id"]
    assert calls[-1][2]["headers"]["Authorization"] == "Bearer temporary"


@pytest.mark.parametrize("final", [{"error": "access_denied"}, {"error": "expired_token"},
                                   {"client_id": "app", "client_secret": "secret"}])
def test_feishu_never_guesses_recipient(monkeypatch, final):
    fake_network(monkeypatch, {"supported_auth_methods": ["client_secret"]}, BEGIN, final)
    with pytest.raises(sc.PairError):
        sc.pair("feishu_dm", NoWait(), lambda url: None, lambda: "")


def test_weixin_verify_code_and_send(monkeypatch):
    calls = fake_network(monkeypatch, {"qrcode": "device", "qrcode_img_content": "https://example.org"},
                         {"status": "scaned"}, {"status": "need_verifycode"},
                         {"status": "confirmed", **WX},
                         {"msgs": [{"from_user_id": "recipient", "context_token": "active"}]},
                         {"message_id": "ok"}, {}, {"ret": -14})
    data = sc.pair("weixin", NoWait(), lambda url: None, lambda: "123456")
    assert data == WX and "verify_code=123456" in calls[3][0]
    assert send_reset("weixin", data, "title", "test")
    assert calls[-1][1]["msg"]["to_user_id"] == WX["ilink_user_id"]
    assert not send_reset("weixin", data, "title", "test")
    assert not send_reset("weixin", dict(data, baseurl="https://weixin.qq.com.example.org"), "title", "test")
    assert len(calls) == 8


def test_cancel_qr_ignores_late_success(qapp, monkeypatch):
    stop_seen = threading.Event()

    def delayed(channel, stop, show, verify):
        show("test")
        if stop.wait(2):
            stop_seen.set()
        return WX

    monkeypatch.setattr("codex_quota.ui.scan_dialog.pair", delayed)
    dialog = ScanDialog("weixin", None)
    dialog.show()
    dialog.reject()
    assert stop_seen.wait(1)
    qapp.processEvents()
    assert dialog.binding is None and dialog.image.pixmap().isNull()
    assert not qr_pixmap("https://example.org").isNull()
    dialog.deleteLater()


def test_disable_keep_binding_reenable_and_remove(qapp):
    notifier = NtfyNotifier(topic="fixture")
    dialog = NotifyGuideDialog(notifier)
    assert dialog.checks["ntfy"].isChecked()
    dialog._update_binding("weixin", WX)
    dialog._update_binding("feishu_dm", FS)
    dialog.checks["weixin"].setChecked(False)
    dialog._save()
    assert notifier.reset_enabled and [c.channel for c in notifier.channels] == ["feishu_dm"]
    reopened = NotifyGuideDialog(notifier)
    assert reopened.bindings["weixin"] == WX and not reopened.checks["weixin"].isChecked()
    reopened.checks["weixin"].setChecked(True)
    reopened._update_binding("feishu_dm", None)
    reopened._save()
    assert [c.channel for c in notifier.channels] == ["weixin"]
    assert "feishu_dm" not in reopened._settings.get("reset_channels")
    notifier.close()


def test_ntfy_reset_switch_does_not_disable_other_channels(monkeypatch):
    notifier = NtfyNotifier(topic="fixture")
    configure_channels(notifier, {"disabled": ["ntfy"], "weixin": WX})
    sent = []
    monkeypatch.setattr(NtfyNotifier, "enqueue", lambda self, *a, **kw: sent.append(self.channel) or True)
    watcher = ResetWatcher()
    watcher.check("codex", snap_with(80))
    notify_resets(notifier, watcher, "codex", "Codex", snap_with(0))
    assert sent == ["weixin"]
    assert notifier.topic == "fixture"
    notifier.close()


def test_weixin_session_isolation_and_receipt(monkeypatch):
    calls = fake_network(monkeypatch, {"msgs": [
        {"from_user_id": "recipient", "context_token": "active", "item_list": ["private"]},
        {"from_user_id": "other", "context_token": "unrelated"}], "get_updates_buf": "cursor"},
        {"message_id": "ok"}, {}, {"ret": 0})
    assert sc.send_weixin(WX, "first")
    assert calls[1][1]["msg"]["context_token"] == "active"
    assert "private" not in sc._session_path(WX).read_text()
    with pytest.raises(sc.WeixinError, match="消息编号"):
        sc.send_weixin(WX, "next")
    assert calls[2][1]["get_updates_buf"] == "cursor"
    assert calls[3][1]["msg"]["context_token"] == "active"
    sc.forget_session(WX)
    assert not sc._session_path(WX).exists()


def test_weixin_requires_matching_session(monkeypatch):
    calls = fake_network(monkeypatch, {"msgs": [{"from_user_id": "other", "context_token": "wrong"}]})
    with pytest.raises(sc.WeixinError, match="ClawBot"):
        sc.send_weixin(WX, "test")
    assert len(calls) == 1


def test_feishu_image_and_upload_fallback(monkeypatch):
    auth = {"code": 0, "tenant_access_token": "temporary"}
    calls = fake_network(monkeypatch, auth, {"code": 0, "data": {"image_key": "img_ok"}}, {"code": 0},
                         auth, {"code": 123}, {"code": 0})
    assert sc.send_direct("feishu_dm", FS, "test", 8, png=b"PNG")
    assert b'filename="quota.png"' in calls[1][1]
    assert calls[2][1]["msg_type"] == "image" and "img_ok" in calls[2][1]["content"]
    assert sc.send_direct("feishu_dm", FS, "test", 8, png=b"PNG", fallback=True)
    assert calls[-1][1]["msg_type"] == "text"


def test_weixin_image(monkeypatch):
    import io
    from types import SimpleNamespace

    def upload(req, timeout):
        assert req.full_url.startswith("https://novac2c.cdn.weixin.qq.com/")
        assert len(req.data) == 16 and req.data != b"PNG"
        assert not req.has_header("Authorization")
        response = io.BytesIO()
        response.status = 200
        response.headers = {"x-encrypted-param": "download"}
        return response

    monkeypatch.setattr(sc.urllib.request, "build_opener", lambda *args: SimpleNamespace(open=upload))
    calls = fake_network(monkeypatch, {"msgs": [{"from_user_id": "recipient", "context_token": "active"}]},
                         {"upload_param": "upload"}, {"message_id": "received"})
    assert sc.send_weixin(WX, "test", png=b"PNG")
    msg = calls[-1][1]["msg"]
    assert msg["context_token"] == "active"
    assert msg["item_list"][0]["image_item"]["media"]["encrypt_query_param"] == "download"


def test_image_only_for_selected_private_channel(monkeypatch):
    sent = {}
    notifier = NtfyNotifier(topic="fixture")
    configure_channels(notifier, {"weixin": WX, "feishu_dm": FS, "images": ["weixin"]})
    monkeypatch.setattr(NtfyNotifier, "enqueue", lambda self, *a, **kw: sent.update({self.channel: kw.get("png")}) or True)
    watcher = ResetWatcher()
    watcher.check("codex", snap_with(90))
    notify_resets(notifier, watcher, "codex", "Codex", snap_with(0), render_image=lambda title: b"png")
    assert sent == {"weixin": b"png", "feishu_dm": None, "ntfy": None}
    notifier.close()


def test_png_ignores_compact_and_respects_hidden(qapp):
    from PyQt6.QtGui import QImage
    from codex_quota.settings import Settings
    from codex_quota.state import ProviderView, ViewState
    from codex_quota.ui.quota_image import quota_png

    settings = Settings()
    settings.set("compact", True)
    views = [ProviderView("codex", "Codex", ViewState(snapshot=snap_with(10, 25)))]
    full = QImage.fromData(quota_png(views, settings))
    settings.set("hud_hidden", ["codex:codex:5小时"])
    partial = QImage.fromData(quota_png(views, settings))
    assert full.width() == 920 and full.height() > partial.height() > 0
