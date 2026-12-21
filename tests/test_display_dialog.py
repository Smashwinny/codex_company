"""覆盖用户实际的跨刷新连续选择，而非单次调用设置函数。"""
from __future__ import annotations

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest

from codex_quota.i18n import language, set_language
from codex_quota.settings import Settings
from codex_quota.ui.hud import FloatingHud
from codex_quota.ui.tray import QuotaTray
from tests.conftest import FakeProvider, codex_snapshot


@pytest.fixture
def desktop(qapp, monkeypatch):
    previous = language()
    monkeypatch.setattr(FloatingHud, "refresh", lambda self: None)
    monkeypatch.setattr(FloatingHud, "_refresh_regular", lambda self: None)
    hud = FloatingHud([FakeProvider()])
    tray = QuotaTray(hud, qapp)
    hud._on_success("codex", codex_snapshot())
    hud.show()
    qapp.processEvents()
    yield hud, tray
    if hud._display_dialog:
        hud._display_dialog.close()
    hud.close()
    hud.deleteLater()
    tray.deleteLater()
    set_language(previous)


def click(button):
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)


def test_multiple_clicks_across_refresh_and_tabs(desktop, qapp):
    hud, tray = desktop
    click(hud._display_btn)
    panel = hud._display_dialog
    qapp.processEvents()
    one, two = panel.boxes.values()
    click(one)
    assert len(hud._rows) == 1
    hud._on_success("codex", codex_snapshot())
    qapp.processEvents()
    assert panel.isVisible() and not one.isChecked()
    click(two)
    assert panel.isVisible() and len(hud._rows) == 0
    assert len(Settings().get("hud_hidden")) == 2
    assert not hud._section_headers
    assert "已隐藏" in hud._content.itemAt(0).widget().text()
    click(panel.all_btn)
    assert len(hud._rows) == 2
    for index, field in enumerate(("tray_color_excludes", "notify_excludes")):
        tray._choices[index].trigger()
        assert hud._display_dialog is panel and panel.isVisible()
        click(panel.none_btn)
        assert len(Settings().get(field)) == 2
        click(one)
        assert len(Settings().get(field)) == 1
        assert len(hud._rows) == 2
    click(panel.done_btn)
    assert not panel.isVisible()
    tray._choices[2].trigger()
    assert hud._display_dialog is panel and panel.tabs.currentIndex() == 0


def test_live_language_switch_preserves_selection(desktop, qapp):
    hud, tray = desktop
    hud.open_display()
    panel = hud._display_dialog
    first = next(iter(panel.boxes.values()))
    click(first)
    initial = Settings().get("hud_hidden")
    panel.lang.setFocus()
    QTest.keyClick(panel.lang, Qt.Key.Key_End)
    qapp.processEvents()
    assert language() == "ja" and Settings().get("language") == "ja"
    assert "今週" in first.text()
    assert panel.isVisible() and not first.isChecked() and len(hud._rows) == 1
    assert tray._languages["ja"].isChecked()
    tray._languages["en"].trigger()
    assert "Weekly" in first.text()
    assert tray.action_quit.text() == "Quit"
    assert Settings().get("hud_hidden") == initial
    assert len(hud._rows) == 1
    click(first)
    assert len(hud._rows) == 2
    set_language("zh")
    new = FloatingHud([])
    assert language() == "en"
    new.deleteLater()


def test_theme_preview_switches_in_place_and_survives_restart(desktop, qapp):
    hud, _ = desktop
    click(hud._display_btn)
    panel = hud._display_dialog
    click(next(iter(panel.boxes.values())))
    hidden = Settings().get("hud_hidden")
    snapshot = hud._stores["codex"].state.snapshot
    colors = set()
    for key, button in panel.theme_buttons.items():
        click(button)
        qapp.processEvents()
        assert panel.isVisible() and button.isChecked()
        assert Settings().get("hud_theme") == key
        assert Settings().get("hud_hidden") == hidden
        assert hud._stores["codex"].state.snapshot is snapshot
        assert len(hud._rows) == 1
        colors.add(hud.grab().toImage().pixelColor(6, 32).name())
    assert len(colors) == len(panel.theme_buttons) == 6
    click(panel.theme_buttons["classic"])
    hud.change_language("ja")
    assert panel.theme_buttons["classic"].isChecked()
    assert panel.theme_buttons["classic"].text() == "クラシック"
    restored = FloatingHud([])
    assert restored.theme_id == "classic"
    restored.deleteLater()


def test_invalid_theme_uses_default(desktop):
    Settings().set("hud_theme", ["invalid"])
    restored = FloatingHud([])
    assert restored.theme_id == "mint"
    restored.deleteLater()


def test_classic_restores_original_layout_and_paint(desktop, qapp):
    from codex_quota import __version__

    hud, _ = desktop
    hud.change_theme("classic")
    qapp.processEvents()
    assert hud._brand.isHidden()
    assert hud._title.text().endswith(f" v{__version__}")
    assert hud.layout().getContentsMargins() == (12, 8, 12, 8)
    assert hud._content.spacing() == 2
    assert hud._content.itemAt(0).widget() is hud._section_headers[0]
    assert hud._content.itemAt(hud._content.count() - 1).widget() is hud._fresh_labels[0][0]
    row = hud._rows[0][0]
    assert row.bar.height() == 10
    assert row.countdown.x() == row.label.x()
    assert hud.grab().toImage().pixelColor(5, 32).alpha() == 230
    hud._retick()
    click(hud._display_btn)
    click(hud._display_dialog.theme_buttons["mint"])
    qapp.processEvents()
    assert hud._brand.isVisible()
    assert hud._content.itemAt(0).widget().objectName() == "providerCard"
    assert hud._refresh_btn.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonIconOnly
