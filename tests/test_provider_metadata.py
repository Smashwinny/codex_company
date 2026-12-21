"""匿名 provider 验证通用层无需增加来源名称判断。"""
from __future__ import annotations

from codex_quota.providers.base import metadata_for
from codex_quota.state import ProviderView, ViewState, bucket_label, limit_prefix, window_keys
from codex_quota.web import views_to_payload
from codex_quota.remote_cmd import handle_command
from codex_quota.settings import Settings
from codex_quota.notify import ResetWatcher
from tests.conftest import codex_snapshot, FakeProvider


class ExampleProvider:
    name = "example"
    display_name = "Example"
    color = "#123456"
    aliases = ("ex",)
    show_primary_bucket = True
    compact_all_buckets = True
    command_groups = (("pool", "codex"),)
    bare_command_groups = ("pool",)


def test_metadata_defaults_and_helpers():
    default = metadata_for(FakeProvider())
    assert default.color == "#8b949e" and default.aliases == ()
    assert not default.show_primary_bucket
    assert default.poll_interval_ms == 0
    snap = codex_snapshot()
    view = ProviderView.from_provider(ExampleProvider(), ViewState(snapshot=snap))
    limit = snap.primary_limit
    assert bucket_label(view, limit) == (limit.limit_name or limit.limit_id)
    assert limit_prefix(view, limit).startswith("Example · ")
    assert views_to_payload([view])["providers"][0]["color"] == "#123456"
    assert all(label.startswith("Example · ") for _, label in window_keys([view]))


def test_generic_alias_and_group_commands():
    snap = codex_snapshot()
    ExampleProvider.command_groups = (("pool", snap.primary_limit.limit_id),)
    view = ProviderView.from_provider(ExampleProvider(), ViewState(snapshot=snap))
    settings = Settings()
    handle_command("expool本周 off", [view], settings)
    assert len(settings.get("notify_excludes")) == 1
    handle_command("pool本周 on", [view], settings)
    assert settings.get("notify_excludes") == []
    watcher = ResetWatcher()
    watcher.check(view, snap)
    snap.primary_limit.primary.used_percent = 0
    assert watcher.check(view, snap)[0].startswith(bucket_label(view, snap.primary_limit))


def test_plain_provider_alias_and_color(qapp, monkeypatch):
    from codex_quota.ui.hud import FloatingHud
    provider = FakeProvider("newtool", "New tool")
    provider.aliases = ("nt",)
    provider.color = "#abcdef"
    view = ProviderView.from_provider(provider, ViewState(snapshot=codex_snapshot()))
    settings = Settings()
    handle_command("nt本周 off", [view], settings)
    assert len(settings.get("notify_excludes")) == 2
    monkeypatch.setattr(FloatingHud, "refresh", lambda self: None)
    hud = FloatingHud(providers=[provider])
    try:
        hud._stores[provider.name].state = view.state
        hud._apply()
        assert "#abcdef" in hud._section_headers[0].text()
        assert views_to_payload(hud._current_views())["providers"][0]["color"] == "#abcdef"
    finally:
        hud.close()
        hud.deleteLater()


def test_nonlinux_dialog_disables_antigravity(qapp, monkeypatch):
    import sys
    from types import SimpleNamespace
    from codex_quota.ui.providers_dialog import ProvidersDialog
    monkeypatch.setattr(sys, "platform", "win32")
    dialog = ProvidersDialog(SimpleNamespace())
    try:
        assert not dialog._antigravity_cb.isEnabled()
    finally:
        dialog.close()
        dialog.deleteLater()
