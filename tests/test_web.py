"""Web 服务测试：鉴权、页面、JSON API、payload 映射、端口管理。"""

from __future__ import annotations

import json
import urllib.request

import pytest

from codex_quota import web
from codex_quota.state import ProviderView, ViewState
from codex_quota.web import (
    WebServer,
    _parse_windows_default_routes,
    generate_token,
    lan_ip,
    views_to_payload,
)
from tests.conftest import codex_snapshot


def make_views():
    views = [ProviderView("codex", "Codex", ViewState(snapshot=codex_snapshot())),
             ProviderView("kimi", "Kimi", ViewState(error="kimi web 无响应"))]
    return views


@pytest.fixture
def server():
    srv = WebServer(make_views, port=0, token="test-token")  # port=0 → OS 分配
    srv.start()
    yield srv
    srv.stop()


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


class TestAuth:
    def test_root_does_not_reveal_token(self, server):
        base = server.url.replace(f"/t/{server.token}/", "")
        for path in ("/", "/t"):
            code, body = get(base + path)
            assert code == 404
            assert server.token not in body

    def test_no_token_404(self, server):
        code, _ = get(f"http://127.0.0.1:{server.port}/api/quotas")
        assert code == 404

    def test_wrong_token_404(self, server):
        code, _ = get(f"http://127.0.0.1:{server.port}/t/wrong-token/api/quotas")
        assert code == 404
        code, _ = get(f"http://127.0.0.1:{server.port}/t/wrong-token/")
        assert code == 404


class TestPage:
    def test_html_shell(self, server):
        code, body = get(server.url)
        assert code == 200
        assert "viewport" in body           # 移动端适配
        assert "额度监控" in body
        assert "api/quotas" in body         # 页面会轮询 JSON
        assert "setInterval(load, 30000)" in body  # 30s 自动刷新


class TestApi:
    def test_json_shape(self, server):
        code, body = get(server.url + "api/quotas")
        assert code == 200
        data = json.loads(body)
        assert "server_time" in data
        codex = data["providers"][0]
        assert codex["name"] == "codex"
        assert codex["plan"] == "prolite"
        assert codex["stale"] is False
        # 主桶 + Spark 桶
        assert len(codex["windows"]) == 2
        main, spark = codex["windows"]
        assert main["remaining"] == pytest.approx(9.0)
        assert main["label"] == "本周"
        assert main["bucket"] is None
        assert spark["bucket"] == "GPT-5.3-Codex-Spark"
        kimi = data["providers"][1]
        assert kimi["windows"] == []
        assert kimi["error"] == "kimi web 无响应"


class TestPayload:
    def test_empty_snapshot_fields(self):
        views = [ProviderView("codex", "Codex", ViewState())]
        payload = views_to_payload(views)
        p = payload["providers"][0]
        assert p["windows"] == []
        assert p["fetched_at"] is None
        assert p["stale"] is False


class TestHelpers:
    def test_generate_token_unique(self):
        assert generate_token() != generate_token()
        assert len(generate_token()) >= 16

    def test_lan_ip_returns_ip(self):
        ip = lan_ip()
        parts = ip.split(".")
        assert len(parts) == 4

    def test_windows_routes_skip_benchmark_adapter(self):
        routes = """
Network Destination        Netmask          Gateway       Interface  Metric
          0.0.0.0          0.0.0.0       198.18.0.2       198.18.0.1      0
          0.0.0.0          0.0.0.0     198.19.255.1     198.19.255.2      1
          0.0.0.0          0.0.0.0      192.168.1.1      192.168.1.9     25
      172.22.96.0    255.255.240.0         On-link       172.22.96.1   5256
"""
        assert _parse_windows_default_routes(routes) == ["192.168.1.9"]

    def test_lan_ip_prefers_filtered_windows_route(self, monkeypatch):
        monkeypatch.setattr(web, "_windows_default_route_ips",
                            lambda: ["192.168.1.9"])

        class BenchmarkSocket:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def connect(self, _target):
                pass

            def getsockname(self):
                return ("198.18.0.1", 12345)

        monkeypatch.setattr(web.socket, "socket", lambda *_args: BenchmarkSocket())
        monkeypatch.setattr(web.socket, "getaddrinfo", lambda *_args: [
            (web.socket.AF_INET, web.socket.SOCK_DGRAM, 0, "", ("172.22.96.1", 0)),
        ])
        assert lan_ip() == "192.168.1.9"

    def test_url_format(self, server):
        assert server.url.startswith("http://")
        assert f"/t/{server.token}/" in server.url

    def test_port_zero_auto_assign(self, server):
        assert server.port is not None and server.port > 0


@pytest.mark.parametrize('path', ['/t/test-token', '/t/test-token/api/quotas', '/t/wrong'])
def test_security_headers(server, path):
    try:
        response = urllib.request.urlopen(f'http://127.0.0.1:{server.port}'+path)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        assert response.headers['Referrer-Policy'] == 'no-referrer'
        assert response.headers['X-Content-Type-Options'] == 'nosniff'
        csp = response.headers['Content-Security-Policy']
        assert "connect-src 'self'" in csp and "script-src 'unsafe-inline' 'self'" in csp


@pytest.mark.parametrize('path', [
    '/t/test-token-extra', '/t/test-token%2Fapi/quotas',
    '/t/test-token/extra/api/quotas', '/t/test-token//api/quotas',
    '/t/%FF/api/quotas', '/t/test-token/api/quotas/extra',
])
def test_token_path_bypasses_rejected(server, path):
    assert get(f'http://127.0.0.1:{server.port}'+path)[0] == 404


def test_token_comparison_uses_digest(server, monkeypatch):
    calls = []
    original = web.secrets.compare_digest
    def compare(a, b):
        calls.append((a, b))
        return original(a, b)
    monkeypatch.setattr(web.secrets, 'compare_digest', compare)
    assert get(f'http://127.0.0.1:{server.port}/t/test-token')[0] == 200
    assert calls == [(b'test-token', b'test-token')]


def test_render_escapes_untrusted_data():
    import re
    import shutil
    import subprocess
    if not shutil.which('node'):
        pytest.skip('需要 Node 执行页面渲染回归')
    script = re.search(r'<script>(.*?)</script>', web.render_page('unused'), re.S).group(1)
    attack = '<img src=x onerror="alert(1)">&\' '
    data = {'providers': [
        {'name':'__proto__','display_name':attack,'plan':attack,'error':attack,'windows':[]},
        {'name':'codex','display_name':attack,'windows':[
            {'bucket':attack,'label':attack,'abs_text':attack,'abs_level':'__proto__'},
            {'label':attack,'remaining':30,'reset_at':attack}]}]}
    harness = '''
const cards=[];
const app={innerHTML:'',appendChild:c=>cards.push(c)};
global.document={getElementById:id=>id==='app'?app:{},createElement:()=>({}),querySelectorAll:()=>[]};
global.setInterval=()=>{};global.fetch=async()=>({ok:false});
'''
    result = subprocess.run(['node', '-e', harness+script+'\nrender('+json.dumps(data)+');console.log(JSON.stringify(cards));'],
                            capture_output=True, text=True, encoding="utf-8", check=True)
    html = ''.join(c['innerHTML'] for c in json.loads(result.stdout))
    assert '<img' not in html
    assert '&lt;img' in html and '&quot;' in html and '&#39;' in html
    assert 'color:[object' not in html


def test_thresholds_follow_settings_on_page_refresh(tmp_path):
    from codex_quota.settings import Settings
    settings = Settings(str(tmp_path / "settings.json"))
    srv = WebServer(make_views, port=0, token="threshold-test", host="127.0.0.1",
                    get_thresholds=lambda: {
                        "warn": settings.get("color_warn_threshold"),
                        "crit": settings.get("color_crit_threshold")})
    srv.start()
    try:
        url = f"http://127.0.0.1:{srv.port}/t/threshold-test/"
        assert "rem <= 10.0" in get(url)[1]
        settings.set("color_warn_threshold", 50)
        settings.set("color_crit_threshold", 20)
        body = get(url)[1]
        assert "rem <= 20.0" in body and "rem <= 50.0" in body
    finally:
        srv.stop()
