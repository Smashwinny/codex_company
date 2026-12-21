"""显示语言变化不得改变窗口开关、命令或回满检测。"""
from __future__ import annotations

import pytest

from codex_quota.app_server import QuotaWindow
from codex_quota.i18n import set_language
from codex_quota.notify import ResetWatcher
from codex_quota.remote_cmd import handle_command
from codex_quota.settings import Settings
from codex_quota.state import key_excluded, toggle_window, window_keys
from tests.test_antigravity import view
from tests.test_remote_cmd import _zai_views


@pytest.mark.parametrize("original,alias", [
    ("本周", "Weekly"), ("本周", "今週"), ("本月", "Monthly"), ("本月", "今月"),
    ("余额", "Balance"), ("余额", "残高"), ("5小时", "5-hour"), ("5小时", "5時間"),
    ("24小时", "24-hour"), ("24小时", "24時間"), ("窗口", "?"), ("窗口", "期間"),
])
def test_legacy_window_aliases(original, alias):
    key = "service:bucket:sub:" + original
    old = "service:bucket:sub:" + alias
    assert key_excluded(key, [old])
    assert key_excluded(old, [key])
    assert not key_excluded("service:other:" + original, [old])
    assert toggle_window({old, key}, key, [key]) == set()
    assert toggle_window(set(), old, [key]) == {key}


def test_keys_and_resets_follow_same_window_across_language_switch():
    v = view()
    snap = v.state.snapshot
    watcher = ResetWatcher()
    set_language("zh")
    keys = window_keys([v])
    watcher.check(v, snap)
    set_language("en")
    assert [k for k, _ in window_keys([v])] == [k for k, _ in keys]
    assert "Weekly" in window_keys([v])[0][1]
    for limit in snap.limits:
        limit.primary.used_percent = 0
    events = watcher.check(v, snap, frozenset({"antigravity:Claude / GPT:今週"}))
    assert events == ["Gemini · Weekly"]
    set_language("ja")
    assert window_keys([v])[0] == ("antigravity:Gemini:本周", "Antigravity · Gemini · 今週")
    assert not watcher.check(v, snap)
    set_language("zh")
    assert not watcher.check(v, snap)


def test_legacy_bucket_split_retains_other_periods():
    keys = ["source:Weekly:5-hour", "source:Weekly:Weekly"]
    assert toggle_window({"source:Weekly"}, "source:Weekly:5時間", keys) == {"source:Weekly:本周"}


def test_remote_period_language_is_independent_of_desktop():
    settings = Settings()
    views = [view(), *_zai_views()]
    set_language("en")
    for command in ("gemini今週 off", "gemini本周 off", "geminiWeekly off"):
        handle_command(command, views, settings)
        assert settings.get("notify_excludes") == ["antigravity:Gemini:本周"]
    for command in ("zai今月 off", "zai本月 off", "zaiMonthly off"):
        handle_command(command, views, settings)
        assert settings.get("notify_excludes") == ["antigravity:Gemini:本周", "zai:MCP:本月"]
    set_language("zh")
    handle_command("zaiMonthly on", views, settings)
    handle_command("geminiWeekly on", views, settings)
    assert settings.get("notify_excludes") == []
    for command in ("gemini5時間 off", "gemini5-hour off"):
        handle_command(command, views, settings)
        assert settings.get("notify_excludes") == ["antigravity:Gemini:5小时"]


def test_english_balance_and_generic_hour_use_stable_keys():
    v = view()
    limit = v.state.snapshot.primary_limit
    limit.primary = QuotaWindow(abs_remaining=12, abs_unit="CNY")
    limit.secondary = QuotaWindow(window_minutes=1440, used_percent=10)
    set_language("en")
    assert window_keys([v])[:2] == [
        ("antigravity:Gemini:余额", "Antigravity · Gemini · Balance"),
        ("antigravity:Gemini:24小时", "Antigravity · Gemini · 24-hour"),
    ]
