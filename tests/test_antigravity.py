import pytest
from codex_quota.providers.antigravity import parse_status, AntigravityError
from codex_quota.state import ViewState, ProviderView, window_keys
from codex_quota.remote_cmd import handle_command
from codex_quota.settings import Settings
from codex_quota.web import views_to_payload


def payload(fraction=.27):
    return {'response': {'groups': [
        {'displayName': name, 'buckets': [
            {'bucketId': key+'-weekly', 'window': 'weekly', 'remainingFraction': fraction,
             'resetTime': '2026-12-03T10:00:00Z'},
            {'bucketId': key+'-5h', 'window': '5h', 'remainingFraction': 1} ]}
        for key,name in [('gemini','Gemini Models'),('3p','Claude and GPT models')]]}}


def view():
    from codex_quota.providers.antigravity import AntigravityProvider
    return ProviderView.from_provider(AntigravityProvider(), ViewState(snapshot=parse_status(payload())))


def test_shared_windows_and_reset():
    s = parse_status(payload())
    assert len(s.limits) == 2
    assert [x.limit_id for x in s.limits] == ['gemini','3p']
    for limit in s.limits:
        assert limit.primary.remaining_percent == pytest.approx(27)
        assert limit.primary.window_minutes == 10080
        assert limit.secondary.window_minutes == 300
        assert limit.primary.reset_at is not None
        assert limit.secondary.reset_at is None


@pytest.mark.parametrize('fraction', [None, float('nan'), -1, 1.1, True])
def test_unknown_not_reported_as_full(fraction):
    with pytest.raises(AntigravityError):
        parse_status(payload(fraction))


def test_zero_is_exhausted():
    assert parse_status(payload(0)).primary_limit.primary.remaining_percent == 0


def test_shared_groups_in_web_and_menu():
    views = [view()]
    keys = window_keys(views)
    assert len(keys) == 4
    assert all('Gemini' in label or 'Claude / GPT' in label for _,label in keys)
    windows = views_to_payload(views)['providers'][0]['windows']
    assert [w['bucket'] for w in windows] == ['Gemini','Gemini','Claude / GPT','Claude / GPT']
    assert all(w['remaining'] is not None for w in windows)


def test_remote_groups_are_scoped_and_idempotent():
    views = [view()]
    settings = Settings()
    for _ in range(2):
        body,_ = handle_command('gemini本周 off',views,settings)
    excludes = settings.get('notify_excludes')
    assert len(excludes) == 1 and 'Gemini' in excludes[0]
    body,_ = handle_command('agclaude5 off',views,settings)
    assert 'Claude / GPT' in body
    assert len(settings.get('notify_excludes')) == 2
    handle_command('ag on',views,settings)
    assert settings.get('notify_excludes') == []
    handle_command('agtypo off',views,settings)
    assert settings.get('notify_excludes') == []
    body,_ = handle_command('列表',views,settings)
    assert 'gemini本周' in body and 'agclaude5' in body


def test_reset_events_name_each_shared_pool():
    from codex_quota.notify import ResetWatcher
    watcher = ResetWatcher()
    watcher.check(view(),parse_status(payload(.5)))
    events = watcher.check(view(),parse_status(payload(1)))
    assert len(events) == 2
    assert any(e.startswith('Gemini ·') for e in events)
    assert any(e.startswith('Claude / GPT ·') for e in events)


def test_fetch_uses_public_ssl_context_only_for_loopback(monkeypatch):
    import io
    import json
    import ssl
    from codex_quota.providers import antigravity as module
    captured = []
    def opener(*handlers):
        https = next(h for h in handlers if isinstance(h, module.urllib.request.HTTPSHandler))
        assert https._context.check_hostname is False
        assert https._context.verify_mode == ssl.CERT_NONE
        class Client:
            def open(self, request, timeout):
                captured.append(request.full_url)
                assert json.loads(request.data) == {"request": {}, "forceRefresh": True}
                return io.BytesIO(json.dumps(payload()).encode())
        return Client()
    monkeypatch.setattr(module, 'discover', lambda: iter([(12345, 'local-token')]))
    monkeypatch.setattr(module.urllib.request, 'build_opener', opener)
    monkeypatch.setattr(ssl, '_create_unverified_context', lambda *a, **kw: pytest.fail('私有 SSL API'))
    assert len(module.AntigravityProvider().fetch().limits) == 2
    assert captured == ['https://127.0.0.1:12345/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary']


def test_endpoint_cached_and_rediscovered_after_failure(monkeypatch):
    from codex_quota.providers import antigravity as module
    discoveries = []
    endpoints = [(1234, "first")]
    def discover():
        discoveries.append(True)
        return iter(endpoints)
    monkeypatch.setattr(module, "discover", discover)
    provider = module.AntigravityProvider()
    calls = []
    def fetch(endpoint):
        calls.append(endpoint)
        if endpoint not in endpoints:
            raise OSError("service restarted")
        return parse_status(payload())
    monkeypatch.setattr(provider, "_fetch_endpoint", fetch)
    provider.fetch()
    provider.fetch()
    assert len(discoveries) == 1
    endpoints[:] = [(5678, "second")]
    provider.fetch()
    provider.fetch()
    assert len(discoveries) == 2
    assert calls[-1] == (5678, "second")
    assert provider._endpoint == (5678, "second")
    endpoints.clear()
    with pytest.raises(AntigravityError):
        provider.fetch()
    assert provider._endpoint is None


@pytest.mark.parametrize("platform,expected", [("linux", True), ("win32", False), ("darwin", False)])
def test_assembly_platform_gate(tmp_path, monkeypatch, platform, expected):
    from codex_quota.providers import base
    cfg = tmp_path / "providers.toml"
    cfg.write_text('[providers.antigravity]\nenabled = true\n')
    monkeypatch.setattr("shutil.which", lambda _: None)
    monkeypatch.setattr(base.sys, "platform", platform)
    monkeypatch.setenv("CODEX_QUOTA_PROVIDERS", "antigravity")
    assert bool(base.default_providers(str(cfg))) is expected


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_discovery_rejects_unsupported_platform_before_posix_calls(monkeypatch, platform):
    from codex_quota.providers import antigravity
    monkeypatch.setattr(antigravity.sys, "platform", platform)
    monkeypatch.setattr(antigravity.subprocess, "run", lambda *a, **k: pytest.fail("不可运行 ss"))
    with pytest.raises(AntigravityError, match="仅支持 Linux"):
        list(antigravity.discover())


@pytest.mark.parametrize("args,environ,expected", [
    (["--csrf_token", "old-test-token"], b"", "old-test-token"),
    (["--csrf_token=old-test-token"], b"", "old-test-token"),
    (["--standalone"], b"OTHER=x\0ANTIGRAVITY_SERVER_CSRF_TOKEN=new-test-token\0", "new-test-token"),
    (["--csrf_token"], b"ANTIGRAVITY_SERVER_CSRF_TOKEN=new-test-token\0", "new-test-token"),
    ([], b"ANTIGRAVITY_SERVER_CSRF_TOKEN=\0", None),
    ([], b"OTHER_TOKEN=unrelated\0", None),
    ([], b"ANTIGRAVITY_SERVER_CSRF_TOKEN=\xff\0", None),
])
def test_csrf_token_sources(tmp_path, args, environ, expected):
    from codex_quota.providers.antigravity import _csrf_token
    (tmp_path / "environ").write_bytes(environ)
    assert _csrf_token(tmp_path, args) == expected


def test_csrf_token_missing_environment(tmp_path):
    from codex_quota.providers.antigravity import _csrf_token
    assert _csrf_token(tmp_path, []) is None


def test_discover_new_process_environment(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    from codex_quota.providers import antigravity as module
    # 用普通目录模拟 /proc，不依赖 Windows 上的符号链接或 POSIX 文件权限。
    proc = tmp_path / "123"
    proc.mkdir()
    (proc / "cmdline").write_bytes(b"language_server\0--standalone\0")
    (proc / "environ").write_bytes(b"ANTIGRAVITY_SERVER_CSRF_TOKEN=test-only\0")
    original_resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda p, *a, **kw:
                        tmp_path / "antigravity" / "language_server" if p.name == "exe"
                        else original_resolve(p, *a, **kw))
    monkeypatch.setattr(module, "Path", lambda _: tmp_path)
    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setattr(module.os, "getuid", lambda: proc.stat().st_uid, raising=False)
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=
                        'LISTEN 0 4096 127.0.0.1:12345 0.0.0.0:* users:(("language_server",pid=123,fd=18))'))
    assert list(module.discover()) == [(12345, "test-only")]


def test_installed_before_first_login(tmp_path, monkeypatch):
    from codex_quota.providers import base
    monkeypatch.setenv("CODEX_QUOTA_PROVIDERS", "antigravity")
    monkeypatch.setattr(base.sys, "platform", "linux")
    monkeypatch.setattr("shutil.which", lambda name: "/bin/antigravity" if name == "antigravity" else None)
    monkeypatch.setattr("pathlib.Path.is_dir", lambda _: False)
    cfg = tmp_path / "providers.toml"
    cfg.write_text("")
    assert [p.name for p in base.default_providers(str(cfg))] == ["antigravity"]
    cfg.write_text("[providers.antigravity]\nenabled = false\n")
    assert not base.default_providers(str(cfg))


def test_auto_discovery_after_start_and_login(qapp, monkeypatch):
    from urllib.error import HTTPError
    from codex_quota.providers import antigravity as module
    from codex_quota.fetcher import ProviderPoller
    from tests.test_fetcher import _wait_qt

    endpoints = []
    logged_in = False
    provider = module.AntigravityProvider()
    monkeypatch.setattr(module, "discover", lambda: iter(endpoints))

    def query(endpoint):
        if not logged_in:
            raise HTTPError("local", 401, "login required", {}, None)
        return parse_status(payload())

    monkeypatch.setattr(provider, "_fetch_endpoint", query)
    poller = ProviderPoller(provider, provider.poll_interval_ms)
    snapshots = []
    poller.succeeded.connect(lambda _, snap: snapshots.append(snap))
    try:
        poller.refresh()
        _wait_qt(lambda: poller._timer.isActive())
        assert poller._timer.interval() == 5000
        endpoints.append((1234, "test-only"))
        poller._timer.start(1)
        _wait_qt(lambda: poller._timer.isActive() and poller._timer.interval() == 5000)
        assert not snapshots
        logged_in = True
        poller._timer.start(1)
        _wait_qt(lambda: bool(snapshots))
        assert len(snapshots[0].limits) == 2
        assert not provider.waiting_for_login
    finally:
        poller.stop()
        poller.deleteLater()
