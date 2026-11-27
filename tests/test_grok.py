"""Grok 实测 billing 协议、进程生命周期与通用展示集成。"""

from __future__ import annotations

import copy
import io
import json
import os
import subprocess
import sys
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from codex_quota.providers import grok
from codex_quota.providers.grok import GrokError, GrokProvider, parse_grok_billing
from codex_quota.state import ProviderView, ViewState, window_keys


# 用户在宿主环境实测并脱敏的响应；保留字段和数值，不含账户身份或凭据。
REAL_RESPONSE = {
    "jsonrpc": "2.0", "id": 2,
    "result": {
        "config": {
            "creditUsagePercent": 1.0,
            "currentPeriod": {
                "type": "USAGE_PERIOD_TYPE_WEEKLY",
                "start": "2026-11-24T17:18:24.858+00:00",
                "end": "2026-12-01T17:18:24.858+00:00",
            },
            "prepaidBalance": {"val": 0},
            "isUnifiedBillingUser": True,
            "billingPeriodStart": "2026-11-24T17:18:24.858+00:00",
            "billingPeriodEnd": "2026-12-01T17:18:24.858+00:00",
        },
        "subscription_tier": "SuperGrok",
    },
}
RESET_AT = datetime.fromisoformat("2026-12-01T17:18:24.858+00:00").timestamp()


@pytest.fixture
def payload():
    return copy.deepcopy(REAL_RESPONSE)


@pytest.mark.parametrize("wrapped", [True, False])
def test_real_response(payload, wrapped):
    snap = parse_grok_billing(payload if wrapped else payload["result"], now=123.0)
    assert snap.provider == "grok"
    assert snap.plan_type == "SuperGrok"
    assert snap.fetched_at == 123.0
    assert len(snap.limits) == 1
    limit = snap.primary_limit
    assert limit.limit_id == "grok" and limit.plan_type == "SuperGrok"
    assert limit.secondary is None
    assert limit.primary.used_percent == 1.0
    assert limit.primary.remaining_percent == 99.0
    assert limit.primary.window_minutes == 10080
    assert limit.primary.reset_at == RESET_AT
    assert limit.primary.abs_remaining is None  # 不从未经确认的货币单位推算余额。


@pytest.mark.parametrize("used,remaining", [(100, 0), (0, 100)])
def test_exhausted_and_full(payload, used, remaining):
    payload["result"]["config"]["creditUsagePercent"] = used
    assert parse_grok_billing(payload).primary_limit.primary.remaining_percent == remaining


@pytest.mark.parametrize("used", [None, float("nan"), float("inf"), -1, 101, True, "1.0", {}])
def test_invalid_percent(payload, used):
    payload["result"]["config"]["creditUsagePercent"] = used
    with pytest.raises(GrokError, match="百分比"):
        parse_grok_billing(payload)


def test_missing_percent(payload):
    del payload["result"]["config"]["creditUsagePercent"]
    with pytest.raises(GrokError, match="百分比"):
        parse_grok_billing(payload)


@pytest.mark.parametrize("bad", [None, [], {"result": None}, {}, {"config": []}])
def test_invalid_structure(bad):
    with pytest.raises(GrokError):
        parse_grok_billing(bad)


@pytest.mark.parametrize("period,minutes", [
    ({"type": "USAGE_PERIOD_TYPE_WEEKLY"}, 10080),
    ({"type": "UNKNOWN"}, None), ({}, None), (None, None),
])
def test_period_without_dates(period, minutes):
    data = {"config": {"creditUsagePercent": 1, "currentPeriod": period}}
    window = parse_grok_billing(data).primary_limit.primary
    assert window.window_minutes == minutes
    assert window.reset_at is None


def test_dates_take_priority_and_billing_fallback(payload):
    config = payload["result"]["config"]
    config["currentPeriod"]["start"] = "2026-12-01T16:18:24.858+00:00"
    assert parse_grok_billing(payload).primary_limit.primary.window_minutes == 60
    config["currentPeriod"] = {"start": "bad", "end": "bad"}
    window = parse_grok_billing(payload).primary_limit.primary
    assert window.window_minutes == 10080
    assert window.reset_at == RESET_AT


@pytest.mark.parametrize("end", [None, "invalid", "2026-12-01T17:18:24", True])
def test_invalid_reset_is_unknown(end):
    data = {"config": {"creditUsagePercent": 1, "currentPeriod": {"end": end}}}
    window = parse_grok_billing(data).primary_limit.primary
    assert window.reset_at is None and window.window_minutes is None


@pytest.mark.parametrize("start", ["2026-12-01T17:18:24.858Z", "2026-12-02T17:18:24.858Z"])
def test_nonpositive_duration_not_invented(start):
    data = {"config": {"creditUsagePercent": 1, "currentPeriod": {
        "type": "USAGE_PERIOD_TYPE_WEEKLY", "start": start,
        "end": "2026-12-01T17:18:24.858Z",
    }}}
    window = parse_grok_billing(data).primary_limit.primary
    assert window.window_minutes is None
    assert window.reset_at == RESET_AT


@pytest.mark.parametrize("plan", [None, "", "   ", 123])
def test_missing_plan_not_invented(payload, plan):
    payload["result"]["subscription_tier"] = plan
    assert parse_grok_billing(payload).plan_type is None


@pytest.mark.parametrize("code,match", [
    (-32000, "grok login"), (-32601, "不支持"), (-32603, "上游"), (999, "异常响应"),
])
def test_rpc_errors_are_safe(code, match):
    with pytest.raises(GrokError, match=match) as caught:
        parse_grok_billing({"error": {"code": code, "message": "PRIVATE", "data": "PRIVATE"}})
    assert "PRIVATE" not in str(caught.value)


def test_find_override_path_and_common_location(monkeypatch, tmp_path):
    monkeypatch.setattr(grok.shutil, "which", lambda _: "/path/grok")
    override = tmp_path / "custom-grok"
    override.write_text("placeholder")
    override.chmod(0o700)
    monkeypatch.setenv("GROK_BIN", str(override))
    assert grok.find_grok_bin() == str(override)
    monkeypatch.delenv("GROK_BIN")
    assert grok.find_grok_bin() == "/path/grok"
    monkeypatch.setattr(grok.shutil, "which", lambda _: None)
    monkeypatch.setattr(grok.os.path, "expanduser", lambda path: str(tmp_path / path.removeprefix("~/")))
    common = tmp_path / ".local/bin" / ("grok.exe" if sys.platform == "win32" else "grok")
    common.parent.mkdir(parents=True)
    common.write_text("placeholder")
    common.chmod(0o600)
    if sys.platform != "win32":
        assert grok.find_grok_bin() is None
    common.chmod(0o700)
    assert grok.find_grok_bin() == str(common)


def test_find_windows_npm(monkeypatch, tmp_path):
    monkeypatch.delenv("GROK_BIN", raising=False)
    monkeypatch.setattr(grok.sys, "platform", "win32")
    monkeypatch.setattr(grok.shutil, "which", lambda _: None)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(grok.os.path, "expanduser", lambda p: str(tmp_path / p.removeprefix("~/")))
    command = tmp_path / "npm/grok.cmd"
    command.parent.mkdir()
    command.write_text("placeholder")
    assert grok.find_grok_bin() == str(command)


class RecordingInput(io.BytesIO):
    sent = b""

    def close(self):
        self.sent = self.getvalue()
        super().close()


@pytest.fixture
def fake_cli(monkeypatch):
    children = []
    monkeypatch.setattr(grok, "find_grok_bin", lambda: "/fake/grok")
    kill = Mock()
    monkeypatch.setattr(grok.proc, "kill_tree", kill)

    def setup(responses):
        child = SimpleNamespace(
            stdin=RecordingInput(),
            stdout=io.BytesIO(b"".join(json.dumps(r).encode() + b"\n" for r in responses)),
            stderr=None, wait=Mock(return_value=0),
        )
        spawn = Mock(return_value=child)
        monkeypatch.setattr(grok.proc, "popen_external", spawn)
        children.append(child)
        return child, spawn, kill
    return setup


def test_fetch_protocol_and_cleanup(fake_cli):
    child, spawn, kill = fake_cli([
        {"jsonrpc": "2.0", "method": "notification"},
        {"id": 1, "result": {}}, REAL_RESPONSE,
    ])
    assert GrokProvider().fetch().primary_limit.primary.remaining_percent == 99
    requests = [json.loads(line) for line in child.stdin.sent.splitlines()]
    assert [r["method"] for r in requests] == ["initialize", "_x.ai/billing"]
    assert requests[0]["params"] == {"protocolVersion": "1", "clientCapabilities": {
        "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False,
    }}
    assert requests[1]["params"] == {}
    assert spawn.call_args.args == (["/fake/grok", "agent", "stdio"],)
    assert spawn.call_args.kwargs["stderr"] == subprocess.DEVNULL
    if not grok.proc.IS_WINDOWS:
        assert spawn.call_args.kwargs["start_new_session"] is True
    kill.assert_called_once_with(child, timeout=2.0)
    child.wait.assert_called_once_with(timeout=3.0)
    assert child.stdin.closed and child.stdout.closed


@pytest.mark.parametrize("code", [-32000, -32601, -32603])
def test_fetch_error_also_cleans_up(fake_cli, code):
    child, _, kill = fake_cli([
        {"id": 1, "result": {}}, {"id": 2, "error": {"code": code, "message": "PRIVATE"}},
    ])
    with pytest.raises(GrokError) as caught:
        GrokProvider().fetch()
    assert "PRIVATE" not in str(caught.value)
    kill.assert_called_once()
    child.wait.assert_called_once()
    assert child.stdin.closed and child.stdout.closed


def test_missing_cli_and_spawn_error(monkeypatch):
    monkeypatch.setattr(grok, "find_grok_bin", lambda: None)
    with pytest.raises(GrokError, match="未找到"):
        GrokProvider().fetch()
    monkeypatch.setattr(grok, "find_grok_bin", lambda: "/bad/grok")
    monkeypatch.setattr(grok.proc, "popen_external", Mock(side_effect=PermissionError("PRIVATE")))
    with pytest.raises(GrokError, match="无法启动") as caught:
        GrokProvider().fetch()
    assert "PRIVATE" not in str(caught.value)


def test_eof_cleans_up(fake_cli):
    child, _, kill = fake_cli([])
    with pytest.raises(GrokError, match="提前退出"):
        GrokProvider().fetch()
    kill.assert_called_once()
    assert child.stdin.closed and child.stdout.closed


def test_broken_pipe_does_not_mask_safe_error(fake_cli):
    child, _, kill = fake_cli([])

    class BrokenInput(io.BytesIO):
        def flush(self):
            raise BrokenPipeError("PRIVATE")

        def close(self):
            super().close()
            raise BrokenPipeError("PRIVATE")

    child.stdin = BrokenInput()
    with pytest.raises(GrokError, match="通信失败") as caught:
        GrokProvider().fetch()
    assert "PRIVATE" not in str(caught.value)
    kill.assert_called_once()
    assert child.stdin.closed and child.stdout.closed


def test_invalid_billing_cleans_up(fake_cli):
    child, _, kill = fake_cli([{"id": 1, "result": {}}, {"id": 2, "result": {"config": {}}}])
    with pytest.raises(GrokError, match="百分比"):
        GrokProvider().fetch()
    kill.assert_called_once()
    assert child.stdin.closed and child.stdout.closed


def test_windows_spawn_flags(fake_cli, monkeypatch):
    _, spawn, _ = fake_cli([{"id": 1, "result": {}}, REAL_RESPONSE])
    monkeypatch.setattr(grok.proc, "IS_WINDOWS", True)
    monkeypatch.setattr(grok, "find_grok_bin", lambda: "grok.cmd")
    GrokProvider().fetch()
    assert spawn.call_args.args[0] == ["cmd.exe", "/c", "grok.cmd", "agent", "stdio"]
    options = spawn.call_args.kwargs
    assert "start_new_session" not in options
    assert options["creationflags"] & grok.proc._CREATE_NO_WINDOW
    assert options["creationflags"] & grok.proc._CREATE_NEW_PROCESS_GROUP


def test_timeout_reaps_only_owned_child(monkeypatch):
    original_spawn = grok.proc.popen_external
    children = []

    def spawn(_argv, **kwargs):
        child = original_spawn([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
        children.append(child)
        return child

    options = ({"creationflags": grok.proc._CREATE_NO_WINDOW}
               if sys.platform == "win32" else {"start_new_session": True})
    unrelated = original_spawn([sys.executable, "-c", "import time; time.sleep(60)"], **options)
    monkeypatch.setattr(grok, "find_grok_bin", lambda: "/fake/grok")
    monkeypatch.setattr(grok.proc, "popen_external", spawn)
    try:
        with pytest.raises(GrokError, match="超时"):
            GrokProvider(timeout=0.15).fetch()
        child = children[0]
        assert child.poll() is not None
        assert child.stdin.closed and child.stdout.closed
        assert unrelated.poll() is None
        if sys.platform != "win32":
            with pytest.raises(ProcessLookupError):
                os.killpg(child.pid, 0)
    finally:
        grok.proc.kill_tree(unrelated)
        unrelated.wait(timeout=3)


@pytest.mark.parametrize("detected,section,expected", [
    (True, None, True), (False, None, False), (False, {"enabled": True}, True),
    (True, {"enabled": False}, False), (False, {"enabled": False}, False),
])
def test_registration(monkeypatch, detected, section, expected):
    from codex_quota.providers import base
    cfg = {} if section is None else {"grok": section}
    monkeypatch.setattr(base, "load_providers_config", lambda _: cfg)
    monkeypatch.setattr(grok, "find_grok_bin", lambda: "/fake/grok" if detected else None)
    monkeypatch.setattr("codex_quota.providers.deepseek.read_dsh_api_key", lambda: None)
    monkeypatch.setattr("codex_quota.providers.claude_code.credentials_path", lambda: None)
    monkeypatch.setenv("CODEX_QUOTA_PROVIDERS", "grok")
    providers = base.default_providers()
    assert [p.name for p in providers] == (["grok"] if expected else [])


@pytest.mark.parametrize("initial", [True, False])
def test_dialog_toggle(qapp, monkeypatch, initial):
    from codex_quota.providers.config import load_providers_config, save_providers_config
    from codex_quota.ui.providers_dialog import ProvidersDialog
    monkeypatch.setattr("codex_quota.ui.providers_dialog.read_dsh_api_key", lambda: None)
    save_providers_config({"grok": {"enabled": initial}})
    hud = SimpleNamespace(reload_providers=Mock())
    dialog = ProvidersDialog(hud)
    try:
        assert dialog._grok_cb.isChecked() is initial
        dialog._grok_cb.setChecked(not initial)
        dialog._save()
        assert load_providers_config()["grok"] == {"enabled": not initial}
        hud.reload_providers.assert_called_once()
    finally:
        dialog.close()
        dialog.deleteLater()


def test_shared_views_and_commands():
    from codex_quota.remote_cmd import handle_command
    from codex_quota.settings import Settings
    from codex_quota.web import views_to_payload
    view = ProviderView.from_provider(GrokProvider(), ViewState(snapshot=parse_grok_billing(REAL_RESPONSE)))
    assert view.metadata.color == "#94a3b8"
    assert view.metadata.aliases == ("grokbot",)
    assert window_keys([view]) == [("grok:grok:本周", "Grok · 本周")]
    item = views_to_payload([view])["providers"][0]
    assert item["plan"] == "SuperGrok"
    assert item["color"] == "#94a3b8"
    assert len(item["windows"]) == 1
    assert item["windows"][0]["remaining"] == 99
    assert item["windows"][0]["reset_at"] == RESET_AT
    settings = Settings()
    for command in ("grok本周 off", "grokbot off"):
        body, _ = handle_command(command, [view], settings)
        assert "Grok" in body
        assert settings.get("notify_excludes") == ["grok:grok:本周"]
    handle_command("grokbot on", [view], settings)
    assert settings.get("notify_excludes") == []
    body, _ = handle_command("列表", [view], settings)
    assert "grokbot on/off" in body
