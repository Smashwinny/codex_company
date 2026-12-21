"""配置热重载、普通查询与独立轮询之间的生命周期边界。"""
from __future__ import annotations

from PyQt6.QtCore import QObject, pyqtSignal

from codex_quota.ui.hud import FloatingHud
from tests.conftest import FakeProvider, codex_snapshot


class ControlledFetcher(QObject):
    succeeded = pyqtSignal(str, object)
    failed = pyqtSignal(str, str)
    finished = pyqtSignal()

    def __init__(self, providers, parent=None):
        super().__init__(parent)
        self.providers = providers

    def start(self):
        pass  # 由测试控制信号次序


def test_reload_while_busy_discards_old_results_and_refetches(qapp, monkeypatch):
    monkeypatch.setattr("codex_quota.ui.hud.QuotaFetcher", ControlledFetcher)
    old = FakeProvider("keyed")
    old._api_key = "first"
    removed = FakeProvider("removed")
    replacement = FakeProvider("keyed")
    replacement._api_key = "second"
    configs = []
    monkeypatch.setattr("codex_quota.providers.default_providers",
                        lambda: configs.append(True) or [replacement])
    hud = FloatingHud([old, removed])
    try:
        batch = hud._fetcher
        old_state = hud._stores[old.name]
        original = codex_snapshot()
        old_state.on_success(original)
        hud.reload_providers()
        hud.reload_providers()
        assert not old.closed and not removed.closed
        batch.succeeded.emit(removed.name, codex_snapshot())
        batch.failed.emit(old.name, "obsolete")
        assert hud._stores[removed.name].state.snapshot is None
        assert old_state.state.error is None
        batch.finished.emit()
        assert len(configs) == 1
        assert old.closed and removed.closed
        assert hud._stores[old.name].state.snapshot is None
        assert hud._fetcher.providers == [replacement]
        fresh = codex_snapshot()
        hud._fetcher.succeeded.emit(replacement.name, fresh)
        hud._fetcher.finished.emit()
        assert hud._stores[old.name].state.snapshot is fresh
    finally:
        hud.close()
        hud.deleteLater()


def test_regular_timer_respects_independent_backoff(qapp, monkeypatch):
    monkeypatch.setattr("codex_quota.ui.hud.QuotaFetcher", ControlledFetcher)
    calls = []
    monkeypatch.setattr("codex_quota.ui.hud.ProviderPoller.refresh", lambda self: calls.append(True))
    fast = FakeProvider("fast")
    fast.poll_interval_ms = 5000
    hud = FloatingHud([FakeProvider(), fast])
    try:
        assert len(calls) == 1
        hud._fetcher.finished.emit()
        poller = hud._pollers[fast.name]
        poller._failure(fast.name, "offline")
        poller._finished()
        assert poller._timer.interval() == 30_000
        hud._refresh_timer.timeout.emit()
        assert hud._fetcher is not None
        assert len(calls) == 1
        hud.refresh()
        assert len(calls) == 2
    finally:
        hud.stop_independent_pollers()
        hud.close()
        hud.deleteLater()


def test_reload_reuses_poller_without_interrupting_backoff(qapp, monkeypatch):
    provider = FakeProvider("fast", snapshot=codex_snapshot())
    provider.poll_interval_ms = 5000
    calls = []
    monkeypatch.setattr("codex_quota.ui.hud.ProviderPoller.refresh", lambda self: calls.append(self))
    monkeypatch.setattr("codex_quota.providers.default_providers", lambda: [FakeProvider("fast")])
    hud = FloatingHud([provider])
    try:
        poller = hud._pollers["fast"]
        hud.reload_providers()
        assert hud._pollers["fast"] is poller
        assert calls == [poller]
        assert not provider.closed
    finally:
        hud.shutdown_providers()
        hud.close()
        hud.deleteLater()


def test_retiring_poller_and_current_sources_close_once(qapp, monkeypatch):
    from threading import Event
    from tests.test_fetcher import _wait_qt

    entered, release = Event(), Event()
    closes = []

    class Source(FakeProvider):
        def fetch(self):
            if self.name == "old":
                entered.set()
                release.wait(3)
            return codex_snapshot()

        def close(self):
            closes.append(self.name)

    old = Source("old")
    old.poll_interval_ms = 5000
    current = Source("current")
    monkeypatch.setattr("codex_quota.providers.default_providers", lambda: [current])
    hud = FloatingHud([old])
    try:
        assert entered.wait(2)
        hud.reload_providers()
        assert not closes  # 旧任务仍在运行，不能抢先关闭来源
        assert "old" not in hud._pollers
        release.set()
        _wait_qt(lambda: closes == ["old"])
        assert hud._stores["old"].state.snapshot is None
        hud.shutdown_providers()
        hud.shutdown_providers()
        assert closes == ["old", "current"]
    finally:
        release.set()
        hud.shutdown_providers()
        hud.close()
        hud.deleteLater()


def test_shutdown_joins_retiring_and_regular_workers_without_event_loop(qapp, monkeypatch):
    from threading import Event
    ready = Event()
    release = Event()
    closed = []

    class Source(FakeProvider):
        def fetch(self):
            if self.name == "fast":
                ready.set()
            release.wait(3)
            self.done = True
            return codex_snapshot()

        def close(self):
            assert self.done
            closed.append(self.name)

    fast = Source("fast")
    fast.poll_interval_ms = 5000
    regular = Source("regular")
    monkeypatch.setattr("codex_quota.providers.default_providers", lambda: [regular])
    hud = FloatingHud([fast])
    try:
        assert ready.wait(2)
        hud.reload_providers()
        release.set()
        hud.shutdown_providers()
        assert sorted(closed) == ["fast", "regular"]
        qapp.processEvents()
        assert sorted(closed) == ["fast", "regular"]
    finally:
        release.set()
        hud.shutdown_providers()
        hud.close()
        hud.deleteLater()


def test_account_switch_clears_only_affected_history(qapp, monkeypatch):
    from pathlib import Path
    from time import time
    from codex_quota.state import StateStore, default_cache_path

    monkeypatch.setattr("codex_quota.ui.hud.QuotaFetcher", ControlledFetcher)
    old, replacement = FakeProvider("keyed"), FakeProvider("keyed")
    old._api_key, replacement._api_key = "first", "second"
    unchanged = FakeProvider("unchanged")
    removed = FakeProvider("removed")
    monkeypatch.setattr("codex_quota.providers.default_providers", lambda: [replacement, unchanged])
    hud = FloatingHud([old, unchanged, removed])
    try:
        for provider in (old, unchanged, removed):
            snapshot = codex_snapshot()
            snapshot.fetched_at = time()
            hud._fetcher.succeeded.emit(provider.name, snapshot)
            hud._watcher.check(provider.name, snapshot)
            assert Path(default_cache_path(provider.name)).exists()
        hud._fetcher.finished.emit()
        hud.reload_providers()
        hud._fetcher.failed.emit("keyed", "offline")
        for name in ("keyed", "removed"):
            assert hud._stores[name].state.snapshot is None
            assert not Path(default_cache_path(name)).exists()
            assert StateStore(default_cache_path(name)).load_cached().snapshot is None
        assert StateStore(default_cache_path("unchanged")).load_cached().snapshot
        full = codex_snapshot()
        full.primary_limit.primary.used_percent = 0
        assert not hud._watcher.check("keyed", full)
        assert not hud._watcher.check("removed", full)
        assert hud._watcher.check("unchanged", full)
    finally:
        hud.close()
        hud.deleteLater()


def test_manual_edits_apply_after_save(qapp, monkeypatch):
    from codex_quota.providers.manual import ManualProvider

    monkeypatch.setattr("codex_quota.ui.hud.QuotaFetcher", ControlledFetcher)
    updated = ManualProvider(display_name="新余额", balance=9.0, unit="USD", updated_at=200)
    monkeypatch.setattr("codex_quota.providers.default_providers", lambda: [updated])
    hud = FloatingHud([ManualProvider(display_name="旧余额", balance=10.0, unit="CNY", updated_at=100)])
    try:
        hud._fetcher.finished.emit()
        hud.reload_providers()
        provider, = hud._fetcher.providers
        hud._fetcher.succeeded.emit(provider.name, provider.fetch())
        view, = hud._current_views()
        assert view.display_name == "新余额"
        assert view.state.fetched_at == 200
        window = view.state.snapshot.primary_limit.primary
        assert (window.abs_remaining, window.abs_unit) == (9.0, "USD")
    finally:
        hud.close()
        hud.deleteLater()


def test_forget_never_unlinks_arbitrary_files(tmp_path):
    from codex_quota.state import StateStore

    unrelated = tmp_path / "last-good-keyed.json"
    unrelated.write_text("unrelated")
    StateStore(str(unrelated)).forget_provider("keyed")
    assert unrelated.read_text() == "unrelated"
