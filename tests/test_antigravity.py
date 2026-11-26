import pytest
from types import SimpleNamespace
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
    return ProviderView('antigravity','Antigravity',ViewState(snapshot=parse_status(payload())))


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
    watcher.check('antigravity',parse_status(payload(.5)))
    events = watcher.check('antigravity',parse_status(payload(1)))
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
                return io.BytesIO(json.dumps(payload()).encode())
        return Client()
    monkeypatch.setattr(module, 'discover', lambda: iter([(12345, 'local-token')]))
    monkeypatch.setattr(module.urllib.request, 'build_opener', opener)
    monkeypatch.setattr(ssl, '_create_unverified_context', lambda *a, **kw: pytest.fail('私有 SSL API'))
    assert len(module.AntigravityProvider().fetch().limits) == 2
    assert captured == ['https://127.0.0.1:12345/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary']
