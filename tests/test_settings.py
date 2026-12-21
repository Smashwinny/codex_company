"""Settings 与 autostart 测试。"""

from __future__ import annotations

import sys

import pytest

from codex_quota import autostart
from codex_quota.settings import Settings


class TestSettings:
    def make(self, tmp_path):
        return Settings(path=str(tmp_path / "cfg" / "settings.json"))

    def test_defaults(self, tmp_path):
        s = self.make(tmp_path)
        assert s.get("opacity") == 1.0
        assert s.get("compact") is False
        assert s.get("pos") is None
        assert s.get("codex_setup_snoozed") is False

    def test_round_trip(self, tmp_path):
        s = self.make(tmp_path)
        s.set("opacity", 0.65)
        s.set("compact", True)
        s.set("pos", [100, 200])
        fresh = self.make(tmp_path)
        assert fresh.get("opacity") == 0.65
        assert fresh.get("compact") is True
        assert fresh.get("pos") == [100, 200]

    def test_corrupt_file_falls_back(self, tmp_path):
        p = tmp_path / "cfg" / "settings.json"
        p.parent.mkdir(parents=True)
        p.write_text("{oops")
        s = self.make(tmp_path)
        assert s.get("opacity") == 1.0

    def test_unknown_keys_ignored(self, tmp_path):
        p = tmp_path / "cfg" / "settings.json"
        p.parent.mkdir(parents=True)
        p.write_text('{"opacity": 0.5, "evil": true}')
        s = self.make(tmp_path)
        assert s.get("opacity") == 0.5
        assert s.get("evil") is None


class TestAutostart:
    @pytest.fixture(autouse=True)
    def _linux_branch(self, monkeypatch):
        """这些用例验证 freedesktop 文件分支，不应随宿主平台改走注册表。"""
        monkeypatch.setattr(autostart.sys, "platform", "linux")

    def test_enable_disable_cycle(self, tmp_path):
        cfg = str(tmp_path)
        assert autostart.is_enabled(cfg) is False
        path = autostart.enable(cfg)
        assert autostart.is_enabled(cfg) is True
        content = open(path).read()
        assert "codex-quota" in content
        assert f"{sys.executable} -m codex_quota" in content
        assert "X-GNOME-Autostart-enabled=true" in content
        autostart.disable(cfg)
        assert autostart.is_enabled(cfg) is False

    def test_enable_idempotent(self, tmp_path):
        cfg = str(tmp_path)
        autostart.enable(cfg)
        autostart.enable(cfg)
        assert autostart.is_enabled(cfg) is True

    def test_disable_missing_ok(self, tmp_path):
        autostart.disable(str(tmp_path))  # 不抛异常


@pytest.mark.parametrize('raw,expected', [
    ({}, [False, False, False]),
    ({'wizard_done': False}, [False, False, False]),
    ({'wizard_done': True}, [True, True, True]),
    ({'wizard_done': True, 'web_enabled': False}, [False, True, True]),
    ({'web_enabled': True, 'tunnel_enabled': True, 'notify_enabled': True}, [True]*3),
])
def test_remote_defaults_and_legacy_migration(tmp_path, raw, expected):
    import json
    path = tmp_path / 'settings.json'
    path.write_text(json.dumps(raw))
    settings = Settings(str(path))
    keys = ('web_enabled', 'tunnel_enabled', 'notify_enabled')
    assert [settings.get(k) for k in keys] == expected
    settings.set('opacity', .8)
    assert [Settings(str(path)).get(k) for k in keys] == expected


def test_concurrent_settings_are_serialized_and_values_detached(tmp_path, monkeypatch):
    import json
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    path = tmp_path / 'settings.json'
    settings = Settings(str(path))
    real_dump = json.dump
    active = 0
    guard = threading.Lock()
    def dump(*args, **kwargs):
        nonlocal active
        with guard:
            active += 1
            assert active == 1
        try:
            time.sleep(.001)
            return real_dump(*args, **kwargs)
        finally:
            with guard:
                active -= 1
    monkeypatch.setattr(json, 'dump', dump)
    def worker(i):
        settings.set(f'worker_{i}', i)
        settings._save()  # 直接调用也受保护；set 内重入不会死锁
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(24)))
    raw = json.loads(path.read_text())
    assert all(raw[f'worker_{i}'] == i for i in range(24))
    values = ['one']
    settings.set('notify_excludes', values)
    values.append('two')
    settings.get('notify_excludes').append('three')
    assert settings.get('notify_excludes') == ['one']
    assert Settings(str(tmp_path/'new.json')).get('notify_excludes') == []
