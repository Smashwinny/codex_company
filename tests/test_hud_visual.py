"""在离屏布局中验证长文本与真实控件的位置。"""
from __future__ import annotations

import pytest

from codex_quota.app_server import QuotaWindow
from codex_quota.model_info import ModelInfo
from codex_quota.ui import hud
from tests.conftest import FakeProvider, codex_snapshot


@pytest.fixture
def panel(qapp, monkeypatch):
    monkeypatch.setattr(hud.FloatingHud, "refresh", lambda self: None)
    monkeypatch.setattr(hud.FloatingHud, "_refresh_regular", lambda self: None)
    monkeypatch.setattr(hud, "read_model_info", lambda: ModelInfo("long-model-" * 20, "high"))
    w = hud.FloatingHud([FakeProvider()])
    snapshot = codex_snapshot()
    snapshot.primary_limit.primary = QuotaWindow(0, 300)
    snapshot.primary_limit.secondary = QuotaWindow(99, 10080)
    w._stores["codex"].on_success(snapshot)
    w._apply()
    w.show()
    qapp.processEvents()
    yield w
    w.close()
    w.deleteLater()


def test_header_buttons_survive_long_model_names(panel):
    assert "…" in panel._model_badge.text()
    assert "long-model-" * 20 in panel._model_badge.toolTip()
    previous = panel._model_badge.geometry()
    for button in (panel._display_btn, panel._providers_btn, panel._refresh_btn, panel._close_btn):
        assert button.accessibleName()
        assert not button.icon().isNull()
        assert previous.right() < button.x()
        assert panel.rect().contains(button.geometry())
        previous = button.geometry()


def test_quota_rows_align_and_update_time_shares_header(panel):
    first, second = (row for row, _ in panel._rows[:2])
    assert first.bar.geometry() == second.bar.geometry()
    assert first.pct.x() == second.pct.x()
    fresh = panel._fresh_labels[0][0]
    header = panel._section_headers[0]
    assert header.parentWidget() is fresh.parentWidget()
    assert header.geometry().right() < fresh.x()


def test_reset_time_and_exhaustion_are_distinct(panel, qapp):
    import datetime as dt

    now = dt.datetime(2026, 11, 12, 10, 0).timestamp()
    window = QuotaWindow(100, 300, now + 3600)
    row = panel._rows[0][0]
    row.bind(window, now)
    qapp.processEvents()
    assert row.countdown.x() == row.bar.x()
    assert row.countdown.text().endswith(" · 11:00")
    assert "2026-11-12 11:00" in row.countdown.toolTip()
    assert row.status.text() == "已耗尽"
    row.bind(window, now, stale=True)
    assert not row.status.text()
    assert "11-13 11:00" in hud._countdown_text(QuotaWindow(reset_at=now + 90000), now)


@pytest.mark.parametrize("used,stale,hidden,expected", [
    (100, False, False, True), (99.9, False, False, False),
    (100, True, False, False), (100, False, True, False),
])
def test_compact_secondary_alert(panel, used, stale, hidden, expected):
    state = panel._stores["codex"].state
    primary = state.snapshot.primary_limit
    primary.secondary = QuotaWindow(used, 300)
    primary.primary = QuotaWindow(45, 10080)
    state.stale = stale
    if hidden:
        panel._settings.set("hud_hidden", [f"codex:{primary.limit_name or primary.limit_id}:5小时"])
    panel.set_compact(True)
    card = panel._content.itemAt(0).widget()
    assert any("5小时已耗尽" in w.text() for w in card.findChildren(hud.QLabel)) is expected


def test_stale_values_keep_amount_and_mute_fill(panel):
    from codex_quota.ui.widgets import COLOR_UNKNOWN

    row, w = panel._rows[0]
    row.bind(w, 0, stale=True)
    assert hud.FG_DIM in row.pct.styleSheet()
    assert row.bar.grab().toImage().pixelColor(8, 5) == COLOR_UNKNOWN
    row.bind(w, 0)
    bar = row.bar.grab().toImage()
    start = bar.pixelColor(8, 5)
    end = bar.pixelColor(bar.width() - 9, 5)
    assert start.green() > start.blue() and end.blue() > end.green()
    row.bind(QuotaWindow(abs_remaining=42.8, abs_unit="USD"), 0, stale=True)
    assert row.pct.text() == "$42.80"
    assert hud.FG_DIM in row.pct.styleSheet()


@pytest.mark.parametrize("lang,before,after", [
    ("zh", "不到 1 分钟", "等待确认"), ("en", "under a minute", "awaiting confirmation"),
])
def test_reset_boundary_clears_exhaustion(panel, monkeypatch, lang, before, after):
    monkeypatch.setattr("codex_quota.i18n._lang_cache", lang)
    row = panel._rows[0][0]
    window = QuotaWindow(100, 300, 100)
    row.bind(window, 40.5)
    assert before in row.countdown.text()
    assert row.status.text()
    row.update_countdown(window, 100)
    assert after in row.countdown.text()
    assert not row.status.text()


def test_large_font_preserves_controls_and_english_numbers(panel, qapp, monkeypatch):
    monkeypatch.setattr("codex_quota.i18n._lang_cache", "en")
    font = panel.font()
    font.setPointSize(22)
    panel.setFont(font)
    panel._apply()
    qapp.processEvents()
    for button in (panel._close_btn, panel._refresh_btn, panel._providers_btn):
        assert panel.rect().contains(button.geometry())
    for row, _ in panel._rows:
        assert row.pct.fontMetrics().horizontalAdvance(row.pct.text()) <= row.pct.width()
        assert row.rect().contains(row.pct.geometry())
