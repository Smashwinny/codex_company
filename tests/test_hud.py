"""HUD 冒烟测试：offscreen 平台下实例化、应用快照、错误降级、多 provider 分区。

运行方式：QT_QPA_PLATFORM=offscreen pytest tests/test_hud.py
（conftest.py 中已设置该环境变量）
"""

from __future__ import annotations

import time

import pytest

pytest.importorskip("PyQt6")

from PyQt6.QtCore import QCoreApplication, QEvent, QObject, Qt, pyqtSignal
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from codex_quota.state import StateStore
from codex_quota.ui.hud import FloatingHud, _active_workspace, _countdown_text
from codex_quota.ui.widgets import QuotaBar, threshold_color
from tests.conftest import FakeProvider, codex_snapshot
from tests.test_parse import NOW


def snap():
    return codex_snapshot()


@pytest.fixture
def hud(qapp, monkeypatch):
    # 冒烟测试不触发真实取数：把 refresh 替换为 no-op
    monkeypatch.setattr(FloatingHud, "refresh", lambda self: None)
    w = FloatingHud(providers=[FakeProvider("codex", "Codex")])
    yield w
    w.close()
    w.deleteLater()


class TestHudSmoke:
    def test_initial_state(self, hud):
        assert "额度监控" in hud._title.text()

    def test_add_provider_button_opens_dialog(self, hud, monkeypatch):
        from codex_quota.ui import providers_dialog
        opened = []
        class Dialog:
            def __init__(self, owner, parent):
                assert owner is hud and parent is hud
            def exec(self):
                opened.append(True)
        monkeypatch.setattr(providers_dialog, "ProvidersDialog", Dialog)
        hud._providers_btn.click()
        assert opened == [True]

    def test_apply_snapshot(self, hud):
        hud._stores["codex"].on_success(snap())
        hud._apply()
        header_texts = [h.text() for h in hud._section_headers]
        assert any("Codex" in t and "prolite" in t for t in header_texts)
        # 主窗口一行 + Spark 一行
        assert len(hud._rows) == 2
        assert "剩 9%" in hud._rows[0][0].pct.text()
        # 分区自己的新鲜度行
        assert len(hud._fresh_labels) == 1
        assert "更新于" in hud._fresh_labels[0][0].text()
        assert hud._footer.isHidden()  # 有数据时全局页脚隐藏

    def test_antigravity_compact_keeps_both_shared_weekly_pools(self, hud):
        from tests.test_antigravity import view
        v = view()
        from codex_quota.providers.antigravity import AntigravityProvider
        hud._providers = [AntigravityProvider()]
        hud._stores = {"antigravity": StateStore()}
        hud._stores["antigravity"].state = v.state
        hud._compact = False
        hud._apply()
        assert len(hud._rows) == 4
        assert all(row.pct.text() != "?" for row, _ in hud._rows)
        hud._compact = True
        hud._apply()
        assert len(hud._rows) == 2
        assert all(w.window_minutes == 10080 for _, w in hud._rows)
        keys = __import__('codex_quota.state', fromlist=['window_keys']).window_keys([v])
        hud._settings.set("hud_hidden", [keys[0][0]])
        hud._apply()
        assert len(hud._rows) == 1

    def test_hidden_windows_not_rendered(self, hud):
        """显示内容开关：hud_hidden 里的窗口不渲染，整桶隐藏连分隔线都没有。"""
        hud._stores["codex"].on_success(snap())
        hud._apply()
        assert len(hud._rows) == 2  # 主限额 + Spark

        # 隐藏 Spark 桶（桶级前缀）：只剩主限额一行
        hud._settings.set("hud_hidden", ["codex:GPT-5.3-Codex-Spark"])
        hud._apply()
        assert len(hud._rows) == 1
        assert "Spark" not in "".join(
            h.text() for h in hud._section_headers)  # 桶分隔线也没了

        # 恢复
        hud._settings.set("hud_hidden", [])
        hud._apply()
        assert len(hud._rows) == 2

    def test_error_without_history(self, hud):
        hud._stores["codex"].on_error("app-server 响应超时（8 秒）")
        hud._apply()
        assert "超时" in hud._footer.text()
        assert not hud._footer.isHidden()  # 全无数据时页脚显示错误

    def test_error_with_history_marks_stale(self, hud):
        hud._stores["codex"].on_success(snap())
        hud._stores["codex"].on_error("no-response")
        hud._apply()
        # 陈旧标记在该分区自己的新鲜度行上
        assert "数据陈旧" in hud._fresh_labels[0][0].text()
        assert "数据陈旧" in hud._section_headers[0].text()
        assert hud._section_headers[0].toolTip() == "no-response"
        assert hud._fresh_labels[0][0].toolTip() == "no-response"
        assert len(hud._rows) == 2  # 旧数据仍在
        hud._stores["codex"].on_success(snap())
        hud._apply()
        assert "数据陈旧" not in hud._section_headers[0].text()
        assert hud._section_headers[0].toolTip() == ""

    def test_retick_updates_countdown(self, hud):
        hud._stores["codex"].on_success(snap())
        hud._apply()
        before = hud._rows[0][0].countdown.text()
        hud._retick()
        # 文本结构不变（同一时刻），至少不崩且仍是倒计时格式
        assert "重置" in before
        assert "重置" in hud._rows[0][0].countdown.text()

    def test_multi_provider_sections(self, hud, tmp_path):
        kimi_snap = snap()
        kimi_snap.provider = "kimi"
        kimi_snap.plan_type = "kimi-code/k3"
        hud._providers.append(FakeProvider("kimi", "Kimi"))
        hud._stores["kimi"] = StateStore(cache_path=str(tmp_path / "kimi.json"))
        hud._stores["codex"].on_success(snap())
        hud._stores["kimi"].on_success(kimi_snap)
        hud._apply()
        header_texts = [h.text() for h in hud._section_headers]
        assert any("Codex" in t for t in header_texts)
        assert any("Kimi" in t and "k3" in t for t in header_texts)
        assert len(hud._rows) == 4  # 每个 provider 两行

    def test_one_provider_failure_isolated(self, hud, tmp_path):
        hud._providers.append(FakeProvider("kimi", "Kimi"))
        hud._stores["kimi"] = StateStore(cache_path=str(tmp_path / "kimi.json"))
        hud._stores["codex"].on_success(snap())
        hud._stores["kimi"].on_error("kimi web 启动超时")
        hud._apply()
        assert len(hud._rows) == 2  # codex 分区正常
        header_texts = [h.text() for h in hud._section_headers]
        assert any("Kimi" in t for t in header_texts)  # kimi 分区仍在（显示错误）

    def test_long_error_does_not_stretch_window(self, hud):
        """长错误文本不得把窗口撑宽（页脚/内联错误都截断）。"""
        from codex_quota.ui.hud import FOOTER_MAX_CHARS, MAX_WIDTH

        hud._stores["codex"].on_error("x" * 500)
        hud._apply()
        assert hud.maximumWidth() == MAX_WIDTH
        assert len(hud._footer.text()) <= FOOTER_MAX_CHARS + 3  # ⚠ + …
        hud.show()
        assert hud.width() <= MAX_WIDTH
        hud.hide()

    def test_short_helper(self):
        from codex_quota.ui.hud import _short

        assert _short("abc", 10) == "abc"
        assert _short("x" * 200, 120) == "x" * 119 + "…"

    def test_active_workspace_parser(self):
        output = "0  - DG: 4480x1440\n1  * DG: 4480x1440\n"
        assert _active_workspace(output) == 1
        assert _active_workspace("0  - DG: 1x1\n") is None

    def test_show_and_activate_restores_hidden_window(self, hud, monkeypatch):
        moved = []
        monkeypatch.setattr(hud, "_move_to_active_workspace",
                            lambda: moved.append(True))
        hud.hide()
        hud.show_and_activate()
        QApplication.processEvents()
        assert hud.isVisible()
        assert not hud.isMinimized()
        assert moved == [True]

    def test_workspace_setting_selects_all_or_current(self, hud, monkeypatch):
        from types import SimpleNamespace
        from codex_quota.ui import hud as module
        monkeypatch.setattr(module.sys, "platform", "linux")
        monkeypatch.setenv("DISPLAY", ":1")
        monkeypatch.setattr(module.shutil, "which", lambda _: "/usr/bin/wmctrl")
        calls = []
        def run(args, **kwargs):
            calls.append(args)
            return SimpleNamespace(stdout="0 - DG: 4480x1440\n1 * DG: 4480x1440\n")
        monkeypatch.setattr(module.subprocess, "run", run)
        hud.set_all_workspaces(True)
        QApplication.processEvents()
        assert any(args[-2:] == ["-t", "-1"] for args in calls)
        calls.clear()
        hud.set_all_workspaces(False)
        QApplication.processEvents()
        assert any(args[-2:] == ["-t", "1"] for args in calls)
        calls.clear()
        hud.show_and_activate()
        hud.hide()
        QApplication.processEvents()
        assert calls == []  # queued activation must not undo a user's Hide


class TestWidgets:
    def test_threshold_colors(self):
        # 按剩余量：绿 >30 / 黄 ≤30 / 红 ≤10
        assert threshold_color(None) != threshold_color(50)
        assert threshold_color(50).name() == "#3fb950"
        assert threshold_color(20).name() == "#d29922"
        assert threshold_color(5).name() == "#f85149"

    def test_quota_bar_paint_offscreen(self, qapp):
        bar = QuotaBar()
        bar.set_remaining(9)
        bar.resize(200, 10)
        pix = bar.grab()  # 触发 paintEvent，不崩即通过
        assert not pix.isNull()

    def test_quota_bar_none_and_over(self, qapp):
        bar = QuotaBar()
        bar.set_remaining(None)
        bar.resize(200, 10)
        assert not bar.grab().isNull()
        bar.set_remaining(150)
        assert not bar.grab().isNull()


class _FakeFetcher(QObject):
    """同步发信号的假取数线程：start() 立即对每个 provider emit 成功。"""

    succeeded = pyqtSignal(str, object)
    failed = pyqtSignal(str, str)
    finished = pyqtSignal()

    def __init__(self, providers, timeout=8.0, parent=None):
        super().__init__(parent)
        self._providers = providers

    def start(self):
        for p in self._providers:
            s = p.fetch()
            self.succeeded.emit(p.name, s)
        self.finished.emit()


class TestInteractions:
    """真实 refresh 路径（不 mock refresh 本身），仅替换取数线程。"""

    @pytest.fixture
    def live_hud(self, qapp, monkeypatch):
        monkeypatch.setattr("codex_quota.ui.hud.QuotaFetcher", _FakeFetcher)
        w = FloatingHud(providers=[FakeProvider("codex", "Codex", snapshot=snap())])
        yield w
        w.close()
        w.deleteLater()

    def test_constructor_applies_snapshot(self, live_hud):
        assert len(live_hud._rows) == 2
        assert "剩 9%" in live_hud._rows[0][0].pct.text()

    def test_independent_provider_updates_while_normal_fetch_is_blocked(self, qapp, monkeypatch):
        from tests.test_fetcher import _wait_qt

        class BlockedFetcher(_FakeFetcher):
            def start(self):
                pass

        monkeypatch.setattr("codex_quota.ui.hud.QuotaFetcher", BlockedFetcher)
        fast = FakeProvider("example", snapshot=snap())
        fast.poll_interval_ms = 5_000
        w = FloatingHud(providers=[FakeProvider(snapshot=snap()), fast])
        try:
            w.hide()
            _wait_qt(lambda: w._pollers["example"]._timer.isActive())
            assert w._stores["example"].state.snapshot is not None
            assert w._stores["codex"].state.snapshot is None
            assert w._fetcher is not None
            assert [p.name for p in w._fetcher._providers] == ["codex"]
            assert w._pollers["example"]._timer.interval() == 5_000
            old = w._stores["example"].state.snapshot
            fast._snapshot = snap()
            w.refresh()
            _wait_qt(lambda: w._stores["example"].state.snapshot is not old)
            assert not w._any_success  # 独立查询不篡改普通轮询的退避状态
            w.stop_independent_pollers()
            monkeypatch.setattr("codex_quota.providers.default_providers", lambda: [])
            w.reload_providers()
            assert w._pollers == {}
        finally:
            w.stop_independent_pollers()
            w.close()
            w.deleteLater()

    def test_refresh_button_refetches(self, live_hud):
        assert live_hud._refresh_btn.isEnabled()
        QTest.mouseClick(live_hud._refresh_btn, Qt.MouseButton.LeftButton)
        assert len(live_hud._rows) == 2  # 重新构建
        assert live_hud._refresh_btn.isEnabled()  # finished 后恢复可用
        assert "更新于" in live_hud._fresh_labels[0][0].text()

    def test_reset_detection_seeded_from_cache(self, qapp, monkeypatch):
        """重启间隙发生的重置也要检出：启动时用磁盘缓存播种检测器。"""
        # 预置一份"已用 91%"的缓存，模拟上次运行时的状态
        from codex_quota.state import StateStore, default_cache_path

        store = StateStore(cache_path=default_cache_path("codex"))
        used_snap = snap()
        used_snap.fetched_at = time.time()  # 保持在产品允许加载的 24h 缓存窗口内
        used_snap.primary_limit.primary.used_percent = 91
        store.on_success(used_snap)

        monkeypatch.setattr(FloatingHud, "refresh", lambda self: None)
        w = FloatingHud(providers=[FakeProvider("codex", "Codex")])
        sent = []

        class FakeNotifier:
            def publish(self, title, body, **kw):
                sent.append(body)
                return True

        w.notifier = FakeNotifier()
        # 重置后的新快照（剩 100%）到达 → 应触发推送
        reset_snap = snap()
        reset_snap.primary_limit.primary.used_percent = 0
        w._on_success("codex", reset_snap)
        assert len(sent) == 1
        assert "Codex" in sent[0]
        w.close()
        w.deleteLater()

    def test_refresh_after_delete_later_no_crash(self, live_hud):
        """回归：fetcher deleteLater 后再次刷新不得访问悬垂引用（曾致崩溃）。"""
        # 构造函数已 refresh 一次；处理延迟删除事件，模拟事件循环真正删掉 fetcher
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        live_hud.refresh()  # 旧代码：isRunning() 访问已删除 C++ 对象 → RuntimeError
        assert len(live_hud._rows) == 2
        # 再来一轮，确保状态机稳定
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        live_hud.refresh()
        assert len(live_hud._rows) == 2

    def test_notifications_cap_hidden_success_poll_at_60s(self, live_hud):
        live_hud.notifier = object()
        live_hud._scheduler.set_visible(False)
        live_hud._any_success = True
        live_hud._on_fetch_done()
        assert live_hud._refresh_timer.interval() == 60_000

    def test_close_button_hides(self, live_hud):
        live_hud.show()
        QTest.mouseClick(live_hud._close_btn, Qt.MouseButton.LeftButton)
        assert not live_hud.isVisible()

    def test_compact_toggle(self, live_hud):
        assert len(live_hud._rows) == 2  # 主行 + Spark
        live_hud.set_compact(True)
        assert len(live_hud._rows) == 1          # 附加桶隐藏
        assert live_hud._rows[0][0].countdown.isHidden()  # 倒计时也收起
        live_hud.set_compact(False)
        assert len(live_hud._rows) == 2
        assert not live_hud._rows[0][0].countdown.isHidden()

    def test_compact_persists(self, live_hud):
        live_hud.set_compact(True)
        assert live_hud._settings.get("compact") is True

    def test_double_click_toggles_compact(self, live_hud):
        live_hud.mouseDoubleClickEvent(None)
        assert live_hud._compact is True
        live_hud.mouseDoubleClickEvent(None)
        assert live_hud._compact is False

    def test_opacity_clamps_and_persists(self, live_hud):
        # Qt 内部按 8bit 存储透明度，断言用 abs=0.01 容差
        live_hud.set_opacity(0.1)
        assert live_hud.windowOpacity() == pytest.approx(0.3, abs=0.01)   # 下限
        live_hud.set_opacity(1.5)
        assert live_hud.windowOpacity() == pytest.approx(1.0, abs=0.01)   # 上限
        live_hud.set_opacity(0.75)
        assert live_hud._settings.get("opacity") == pytest.approx(0.75)

    def test_restore_position(self, live_hud):
        live_hud._settings.set("pos", [123, 456])
        live_hud.restore_position()
        assert (live_hud.x(), live_hud.y()) == (123, 456)

    def test_restore_position_ignores_junk(self, live_hud):
        live_hud.move(50, 60)
        live_hud._settings.set("pos", "not-a-pos")
        live_hud.restore_position()
        assert (live_hud.x(), live_hud.y()) == (50, 60)


class TestCountdownText:
    def test_formats(self, snap=None):
        from codex_quota.app_server import QuotaWindow

        assert _countdown_text(QuotaWindow(), NOW) == "重置时间未知"
        assert _countdown_text(QuotaWindow(reset_at=NOW - 5), NOW) == "已到重置时间，等待确认"
        assert "分后重置" in _countdown_text(QuotaWindow(reset_at=NOW + 600), NOW)
        assert "小时" in _countdown_text(QuotaWindow(reset_at=NOW + 7200), NOW)
        assert "天" in _countdown_text(QuotaWindow(reset_at=NOW + 90000), NOW)


class TestStateStore:
    def test_freshness(self):
        assert StateStore.freshness_text(None) == "无数据"
        assert StateStore.freshness_text(NOW, now=NOW + 30) == "30 秒前"
        assert StateStore.freshness_text(NOW, now=NOW + 300) == "5 分钟前"
        assert StateStore.freshness_text(NOW, now=NOW + 7200) == "2 小时前"


@pytest.mark.parametrize("theme", ["classic", "iris", "mint"])
def test_refresh_keeps_existing_rows(hud, theme):
    hud.change_theme(theme)
    hud._on_success("codex", snap())
    row, _ = hud._rows[0]
    updated = snap()
    updated.fetched_at = time.time()
    updated.primary_limit.primary.used_percent = 60
    hud._on_success("codex", updated)
    assert hud._rows[0][0] is row
    assert "40%" in row.pct.text()
    assert hud._fresh_labels[0][1].snapshot is updated
    hud._on_error("codex", "offline")
    assert hud._rows[0][0] is not row
    hud._on_success("codex", updated)
    assert not hud._fresh_labels[0][1].stale


def test_recheck_near_reset_excludes_disabled_windows(hud, monkeypatch):
    monkeypatch.setattr("codex_quota.ui.hud.time.time", lambda: NOW)
    snapshot = snap()
    snapshot.primary_limit.primary.reset_at = NOW + 9
    hud._on_success("codex", snapshot)
    assert hud._notification_interval(60000) == 10000
    hud._settings.set("notify_excludes", ["codex"])
    assert hud._notification_interval(60000) == 60000
