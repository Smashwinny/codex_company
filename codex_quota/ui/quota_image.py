"""微信长图：从额度快照在内存中排版，不捕获屏幕、错误详情或访问链接。"""
from __future__ import annotations

import datetime as dt
import time

from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QRect, Qt
from PyQt6.QtGui import QColor, QFont, QImage, QPainter

from ..i18n import tr
from ..state import ProviderView, StateStore, bucket_label, key_excluded, window_key
from .appearance import THEMES, resolve_theme
from .widgets import abs_level_color, quota_ink, threshold_color


def quota_png(views: list[ProviderView], settings, headline: str = "") -> bytes:
    from .hud import _countdown_text

    theme = THEMES[resolve_theme(settings.get("hud_theme"))]
    hidden = settings.get("hud_hidden") or []
    now = time.time()
    sections = []
    for view in views:
        snap = view.state.snapshot
        rows = []
        for limit in snap.limits if snap else ():
            for w in (limit.primary, limit.secondary):
                if w is not None and not key_excluded(window_key(view.name, limit, w), hidden):
                    rows.append((" · ".join(filter(None, (bucket_label(view, limit), w.label))), w))
        if rows or not snap:
            height = 51 + sum(34 if w.is_balance else 58 for _, w in rows)
            sections.append((view, rows, height))
    if not sections:
        raise ValueError("no visible quotas")
    width = 460
    top = 85 if headline else 57
    height = top + sum(h + 10 for _, _, h in sections) + 6
    if height > 8000:
        raise ValueError("quota image too tall")
    image = QImage(width * 2, height * 2, QImage.Format.Format_RGB32)
    if image.isNull():
        raise MemoryError
    p = QPainter(image)
    p.scale(2, 2)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.fillRect(0, 0, width, height, theme.gradient(width, height))

    def text(x, y, space, value, size, color, bold=False, right=False):
        font = QFont()
        font.setPixelSize(size)
        font.setBold(bold)
        p.setFont(font)
        p.setPen(QColor(color))
        align = Qt.AlignmentFlag.AlignRight if right else Qt.AlignmentFlag.AlignLeft
        line = p.fontMetrics().elidedText(value, Qt.TextElideMode.ElideRight, space)
        p.drawText(QRect(x, y, space, 27), align | Qt.AlignmentFlag.AlignVCenter, line)
        p.setPen(Qt.PenStyle.NoPen)

    try:
        text(23, 16, 228, tr("⚡ 额度监控").removeprefix("⚡ "), 21, theme.text, True)
        text(245, 17, 191, dt.datetime.fromtimestamp(now).strftime("%Y-%m-%d  %H:%M"), 15, theme.muted, right=True)
        if headline:
            text(23, 45, 414, headline.removeprefix("✅ "), 14, theme.accent, True)
        for view, rows, height in sections:
            p.setBrush(QColor(theme.card if theme.card != "transparent" else "#161b22"))
            p.drawRoundedRect(13, top, width - 26, height, theme.radius, theme.radius)
            p.setBrush(QColor(view.metadata.color))
            p.drawEllipse(28, top + 19, 10, 10)
            state = view.state
            plan = state.snapshot.plan_type if state.snapshot else None
            text(46, top + 10, 243, " · ".join(filter(None, (view.display_name, plan))), 16, theme.text, True)
            fresh = tr("⚠ 数据陈旧") if state.stale else StateStore.freshness_text(state.fetched_at, now)
            text(291, top + 10, 140, fresh, 13, theme.warning if state.stale else theme.muted, right=True)
            y = top + 39
            for label, w in rows:
                rem = w.remaining_percent
                color = abs_level_color(w.abs_level) if w.is_balance else threshold_color(rem)
                ink = theme.muted if state.stale else quota_ink(color, theme)
                text(28, y, 285, label, 15, theme.text, True)
                value = w.abs_text if w.is_balance else w.remaining_text
                text(314, y, 117, value or "?", 16, ink, True, True)
                if w.is_balance:
                    y += 34
                    continue
                p.setBrush(QColor(theme.track))
                p.drawRoundedRect(28, y + 33, 155, 8, 4, 4)
                if rem is not None and rem > 0:
                    p.setBrush(QColor(ink))
                    p.drawRoundedRect(28, y + 33, max(2, round(155 * min(1, rem / 100))), 8, 4, 4)
                text(192, y + 23, 239, _countdown_text(w, now), 13, theme.muted, right=True)
                y += 58
            top += height + 10
    finally:
        p.end()
    data = QByteArray()
    buf = QBuffer(data)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buf, "PNG"):
        raise ValueError("PNG encoding failed")
    return bytes(data)
