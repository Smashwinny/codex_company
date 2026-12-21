"""FloatingHud：无边框、置顶、半透明、可拖动的悬浮窗。

布局（对应 DESIGN.md §5 + M6 多 provider）：
    标题栏：⚡ 额度监控  [模型徽章]      ⟳(刷新) ×(关闭)
    每个 provider 一个分区：● Codex · prolite / ● Kimi · k3
      分区内每个限流窗口一行：标签 + 进度条+百分比 + 重置倒计时
      该 provider 查询失败时分区内联错误（不影响其他分区）
    分区标题右侧：该来源的新鲜度与陈旧标记

交互：左键拖动；滚轮调透明度（0.3–1.0，持久化）；双击切换紧凑模式
（每 provider 只留主限额行）；位置记忆。刷新：QTimer 按 RefreshScheduler
调度；倒计时每 30s 重排文本。
"""

from __future__ import annotations

import datetime as dt
import html
import logging
import os
import shutil
import subprocess
import sys
import time
from typing import Optional

from PyQt6.QtCore import QPoint, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QMouseEvent, QPainter, QPen, QWheelEvent
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .. import __version__
from ..app_server import QuotaSnapshot, QuotaWindow
from ..cli import error_hint
from ..fetcher import ProviderPoller, QuotaFetcher, RefreshScheduler
from ..i18n import set_language, tr
from ..model_info import ModelInfo, read_model_info
from ..notify import ResetWatcher, notify_resets
from ..providers.base import metadata_for
from ..state import bucket_label, window_key
from ..settings import Settings
from ..state import (
    ProviderView,
    StateStore,
    ViewState,
    default_cache_path,
    key_excluded,
)
from .appearance import Appearance, MINT, THEMES, resolve_theme
from .quota_image import quota_png
from .widgets import QuotaBar, abs_level_color, quota_ink, threshold_color, toolbar_icon

REFRESH_INTERVAL_MS = 60_000   # 活跃期自动刷新
TICK_INTERVAL_MS = 30_000      # 倒计时/新鲜度文本重排
OPACITY_STEP = 0.05
OPACITY_MIN = 0.3

FG_DIM = MINT.muted
CLASSIC_BG = QColor(13, 17, 23, 230)

HUD_WIDTH = 360        # 窗口固定宽度（原来 min 300/max 420 弹性，文本变化会抖动）
MAX_WIDTH = HUD_WIDTH  # 兼容原最大宽度约束；固定宽度同时也是严格上限
FOOTER_MAX_CHARS = 48  # 页脚单行最大字符数，超出截断
ERROR_MAX_CHARS = 120  # 分区内联错误最大字符数（完整内容放 tooltip）


def _short(text: object, limit: int) -> str:
    s = str(text)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _active_workspace(wmctrl_output: str) -> Optional[int]:
    """Parse the current EWMH desktop from ``wmctrl -d`` output."""
    for line in wmctrl_output.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1] == "*":
            try:
                return int(fields[0])
            except ValueError:
                return None
    return None

# provider 分区标识色


# 模型徽章：fast（Spark / fast tier）用实心橙 pill + ⚡；普通模型用灰描边 pill
BADGE_FAST_STYLE = (
    "background-color: #fff6dc; color: #764000; border: 1px solid #f2d38e;"
    "border-radius: 8px; padding: 0px 7px; font-weight: bold; font-size: 10px;"
)
BADGE_NORMAL_STYLE = (
    "background-color: #ecfffa; color: #226774; border: 1px solid #b1e1dc;"
    "border-radius: 8px; padding: 0px 7px; font-size: 10px;"
)
CLASSIC_BADGE_FAST_STYLE = (
    "background-color: #9e6a03; color: #ffe8b0; border: 1px solid #d29922;"
    "border-radius: 8px; padding: 0px 7px; font-weight: bold; font-size: 10px;"
)
CLASSIC_BADGE_NORMAL_STYLE = (
    "color: #8b949e; border: 1px solid #30363d;"
    "border-radius: 8px; padding: 0px 7px; font-size: 10px;"
)
EFFORT_COLORS = {"low": "#3fb950", "medium": "#d29922", "high": "#f85149", "xhigh": "#f85149"}

logger = logging.getLogger("codex_quota.hud")


def _badge_html(info: ModelInfo) -> str:
    """徽章富文本：effort 按等级着色，fast 前缀 ⚡。"""
    parts = [html.escape(info.model)]
    if info.effort:
        color = EFFORT_COLORS.get(info.effort.lower(), FG_DIM)
        parts.append(f"<span style='color:{color}'>{html.escape(info.effort)}</span>")
    if info.service_tier and info.service_tier.lower() not in ("default", ""):
        parts.append(html.escape(info.service_tier))
    text = " · ".join(parts)
    return ("⚡ " + text) if info.is_fast else text


def _countdown_text(w: QuotaWindow, now_ts: float, *, classic: bool = False) -> str:
    secs = w.reset_in_seconds(now_ts)
    if secs is None:
        return tr("重置时间未知")
    if secs <= 0:
        return tr("已到重置时间，等待确认")
    total = int(secs)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if secs < 60:
        text = tr("不到 1 分钟后重置")
    elif days:
        text = tr("{d} 天 {h} 小时后重置").format(d=days, h=hours)
    elif hours:
        text = tr("{h} 小时 {m} 分后重置").format(h=hours, m=mins)
    else:
        text = tr("{m} 分后重置").format(m=mins)
    if w.reset_at is not None:
        # fromtimestamp 已按本地时区转换；Windows 对纪元附近的时间再次
        # astimezone 会在内部尝试负时间戳，导致 EINVAL。
        t = dt.datetime.fromtimestamp(w.reset_at)
        if classic:
            return text + f"（{t:%m-%d %H:%M}）"
        today = dt.datetime.fromtimestamp(now_ts).date()
        text += " · " + t.strftime("%H:%M" if t.date() == today else "%m-%d %H:%M")
    return text


class _WindowRow(QFrame):
    """一行限流窗口：标签 / 进度条+百分比 / 倒计时。"""

    def __init__(self, parent: Optional[QWidget] = None, *, theme: Appearance = MINT):
        super().__init__(parent)
        self.theme = theme
        self.label = QLabel()
        self.label.setStyleSheet(f"color: {self.theme.text}; font-size: 12px; font-weight: bold;")
        if theme is not THEMES["classic"]:
            self.label.setFixedWidth(72)
        self.bar = QuotaBar(theme=theme)
        self.pct = QLabel()
        self.pct.setTextFormat(Qt.TextFormat.PlainText)
        self.pct.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.pct.setStyleSheet(f"color: {self.theme.text};")
        self.countdown = QLabel()
        self.countdown.setStyleSheet(f"color: {self.theme.muted}; font-size: 11px;")

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.addWidget(self.label)
        if theme is THEMES["classic"]:
            top.addStretch(1)
            top.addWidget(self.bar, stretch=3)
        else:
            top.setSpacing(8)
            top.addWidget(self.bar, stretch=1)
        top.addWidget(self.pct)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 2)
        lay.setSpacing(2)
        lay.addLayout(top)
        if theme is THEMES["classic"]:
            lay.addWidget(self.countdown)
            return
        self.status = QLabel()
        self.status.setFixedWidth(self.label.width())
        self.status.setStyleSheet(f"color: {self.theme.critical}; font-size: 11px; font-weight: bold;")
        detail = QHBoxLayout()
        detail.setSpacing(top.spacing())
        detail.addWidget(self.status)
        detail.addWidget(self.countdown, 1)
        lay.addLayout(detail)

    def bind(self, w: QuotaWindow, now_ts: float, show_countdown: bool = True, stale: bool = False) -> None:
        self.label.setText(w.label)
        classic = self.theme is THEMES["classic"]
        if not classic:
            self.status.setVisible(show_countdown and not w.is_balance)
        if w.is_balance:
            # 余额型：无进度条，显示绝对余额文本
            self.bar.hide()
            self.pct.setMinimumWidth(0)
            self.pct.setMaximumWidth(HUD_WIDTH)
            self.pct.setText(w.abs_text or "?")
            color = self.theme.muted if stale else quota_ink(abs_level_color(w.abs_level), self.theme)
            self.pct.setStyleSheet(f"color: {color}; font-size: 12px; font-weight: bold;")
            self.countdown.setVisible(False)
            return
        rem = w.remaining_percent
        self.bar.show()
        self.bar.set_remaining(rem, stale=stale)
        if rem is None:
            self.pct.setText("?")
            self.pct.setStyleSheet(f"color: {self.theme.muted};")
        else:
            self.pct.setText(w.remaining_text)
            color = self.theme.muted if stale else quota_ink(threshold_color(rem), self.theme)
            weight = "" if classic else "font-size: 12px; font-weight: bold;"
            self.pct.setStyleSheet(f"color: {color}; {weight}")
        if not classic:
            # 使用当地语言最宽的百分比预留整列，避免宽字体截断和数值变化时横跳。
            self.pct.ensurePolished()
            metrics = self.pct.fontMetrics()
            samples = [tr("剩 {p}%").format(p=v) for v in ("100", ">99", "<1")]
            width = max(metrics.horizontalAdvance(text) for text in samples + [self.pct.text()])
            self.pct.setFixedWidth(max(71, width + 2))
            self.bar.setMinimumWidth(60)
        self._stale = stale
        self.countdown.setVisible(show_countdown)
        if show_countdown:
            self.update_countdown(w, now_ts)
        self.countdown.setToolTip(dt.datetime.fromtimestamp(w.reset_at).strftime("%Y-%m-%d %H:%M:%S")
                                  if w.reset_at is not None else "")

    def update_countdown(self, w: QuotaWindow, now_ts: float) -> None:
        if self.countdown.isHidden():
            return
        if self.theme is THEMES["classic"]:
            self.countdown.setText(_countdown_text(w, now_ts, classic=True))
            return
        self.countdown.setText(_countdown_text(w, now_ts))
        exhausted = not self._stale and w.remaining_percent == 0 and (w.reset_at is None or now_ts < w.reset_at)
        self.status.setText(tr("已耗尽") if exhausted else "")
        self.countdown.setStyleSheet(f"color: {self.theme.critical if exhausted else self.theme.muted}; font-size: 11px;")


class FloatingHud(QWidget):
    language_changed = pyqtSignal()
    state_changed = pyqtSignal(object)  # list[ProviderView]；托盘等跟随更新

    def __init__(self, providers=None, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setWindowTitle("codex-quota")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool  # 不出现在任务栏
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        # 固定宽度：倒计时/百分比文本长度变化不再触发窗口宽度抖动，
        # 长文本（错误信息等）走 WordWrap 折行，只影响高度
        self.setFixedWidth(HUD_WIDTH)

        if providers is None:
            from ..providers import default_providers

            providers = default_providers()
        self._providers = list(providers)
        self._stores = {
            p.name: StateStore(cache_path=default_cache_path(p.name))
            for p in self._providers
        }
        self._scheduler = RefreshScheduler()
        self._settings = Settings()
        self.theme_id = resolve_theme(self._settings.get("hud_theme"))
        self.theme = THEMES[self.theme_id]
        self._display_dialog = None
        preferred = self._settings.get("language")
        if preferred in ("zh", "en", "ja"):
            set_language(preferred)
        self._watcher = ResetWatcher()
        self.notifier = None  # NtfyNotifier，由 __main__ 装配（None=不推送）
        self.web_url = None      # 局域网访问地址（web_enabled 时由 __main__ 装配）
        self.public_url = None   # 公网隧道地址（tunnel_enabled 且隧道可用时）
        self._fetcher: Optional[QuotaFetcher] = None
        self._reload_pending = False
        self._any_success = False
        self._pollers: dict[str, ProviderPoller] = {}
        self._retiring: dict[ProviderPoller, object] = {}
        self._shutting_down = False
        self._configure_pollers()
        self._drag_pos: Optional[QPoint] = None
        self._rows: list[tuple[_WindowRow, QuotaWindow]] = []  # 供 tick 重排
        self._fresh_labels: list[tuple[QLabel, ViewState]] = []  # 每分区新鲜度行
        self._section_headers: list[QLabel] = []
        self._compact: bool = bool(self._settings.get("compact"))

        self.setWindowOpacity(float(self._settings.get("opacity")))

        self._build_ui()

        # 启动即展示各 provider 24h 内的缓存（标陈旧），不阻塞等待首次查询；
        # 同时用缓存值播种重置检测器——重启间隙发生的额度重置也能检出
        for name, store in self._stores.items():
            store.load_cached()
            if store.state.snapshot is not None:
                self._watcher.check(next(v for v in self._current_views() if v.name == name), store.state.snapshot)
        self._apply()

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(self._scheduler.next_interval_ms())
        self._refresh_timer.timeout.connect(self._refresh_regular)
        self._refresh_timer.start()

        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(TICK_INTERVAL_MS)
        self._tick_timer.timeout.connect(self._retick)
        self._tick_timer.start()

        self.refresh()

    # ---------- UI 搭建 ----------

    def retranslate_toolbar(self) -> None:
        title = tr("⚡ 额度监控")
        versioned = f"{title} v{__version__}"
        self._title.setText(versioned if self.theme_id == "classic" else title.removeprefix("⚡ "))
        self._title.setToolTip(versioned)
        for button, label in (
            (self._display_btn, tr("显示内容")), (self._providers_btn, tr("添加额度来源")),
            (self._refresh_btn, tr("立即刷新")), (self._close_btn, tr("隐藏悬浮窗")),
        ):
            button.setToolTip(label)
            button.setAccessibleName(label)

    def _build_ui(self) -> None:
        self._brand = QLabel()
        self._title = QLabel()
        self._model_badge = QLabel()
        self._model_badge.setTextFormat(Qt.TextFormat.RichText)
        self._model_badge.hide()
        self._display_btn = QToolButton()
        self._display_btn.clicked.connect(lambda: self.open_display())
        self._providers_btn = QToolButton()
        self._providers_btn.clicked.connect(self.open_providers)
        self._refresh_btn = QToolButton()
        self._refresh_btn.clicked.connect(self.refresh)
        self._close_btn = QToolButton()
        self._close_btn.clicked.connect(self.close)

        title_bar = self._title_bar = QHBoxLayout()
        title_bar.addWidget(self._brand)
        title_bar.addWidget(self._title)
        title_bar.addWidget(self._model_badge)
        title_bar.addStretch(1)
        self._tools = ((self._display_btn, "display"), (self._providers_btn, "add"),
                             (self._refresh_btn, "refresh"), (self._close_btn, "hide"))
        for button, _ in self._tools:
            button.setIconSize(QSize(18, 18))
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            title_bar.addWidget(button)

        self._content = QVBoxLayout()
        self._content.setContentsMargins(0, 0, 0, 0)

        self._footer = QLabel(tr("加载中…"))

        root = QVBoxLayout(self)
        root.addLayout(title_bar)
        root.addLayout(self._content)
        root.addWidget(self._footer)
        self._style_toolbar()

    def _style_toolbar(self) -> None:
        t = self.theme
        self.retranslate_toolbar()
        classic = self.theme_id == "classic"
        self._brand.setVisible(not classic)
        self._footer.setStyleSheet(f"color:{t.muted}; font-size:11px;")
        side = 26 if classic else 27
        for button, icon in self._tools:
            button.setIcon(toolbar_icon(icon, t))
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
            button.setFixedSize(side, side)
        root = self.layout()
        if classic:
            root.setContentsMargins(12, 8, 12, 8)
            root.setSpacing(4)
            self._title_bar.setContentsMargins(0, 0, 0, 0)
            self._title_bar.setSpacing(3)
            self._content.setSpacing(2)
            self._title.setStyleSheet(f"color: {t.text}; font-weight: bold;")
            self._display_btn.setStyleSheet("border: none;")
            for button, glyph, size in ((self._providers_btn, "＋", 16), (self._refresh_btn, "⟳", 14),
                                        (self._close_btn, "×", 14)):
                button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
                button.setText(glyph)
                color = t.muted if button is self._close_btn else t.text
                button.setStyleSheet(f"color: {color}; border: none; font-size: {size}px;")
            return
        root.setContentsMargins(9, 10, 9, 9)
        root.setSpacing(9)
        self._title_bar.setContentsMargins(2, 0, 2, 0)
        self._title_bar.setSpacing(4)
        self._brand.setPixmap(toolbar_icon("brand", t).pixmap(24, 24))
        self._title.setStyleSheet(f"color:{t.text}; font-weight:bold; font-size:15px;")
        self._content.setSpacing(3 if t.bar == "blocks" else 7)
        for button, _ in self._tools:
            button.setStyleSheet(
                f"QToolButton {{ background:{t.card}; border:1px solid {t.border};"
                f"border-radius:{min(t.radius, 8)}px; }}"
                f"QToolButton:hover {{ background:{t.track}; }}"
                f"QToolButton:focus {{ border-color:{t.accent}; }}"
                f"QToolButton:pressed {{ border-color:{t.text}; }}")

    def change_theme(self, theme_id: str) -> None:
        if theme_id not in THEMES or theme_id == self.theme_id:
            return
        self.theme_id = theme_id
        self.theme = THEMES[theme_id]
        self._settings.set("hud_theme", theme_id)
        self._style_toolbar()
        self._apply()
        self.update()

    def _clear_content(self) -> None:
        self._rows.clear()
        self._fresh_labels.clear()
        self._section_headers.clear()
        while self._content.count():
            item = self._content.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()

    def change_language(self, code: str) -> None:
        if code not in ("zh", "en", "ja"):
            return
        self._settings.set("language", code)
        set_language(code)
        self.retranslate_toolbar()
        self.language_changed.emit()
        self._apply()

    def open_display(self, tab: int = 0) -> None:
        from .display_dialog import DisplayDialog

        if self._display_dialog is None:
            self._display_dialog = DisplayDialog(self)
        panel = self._display_dialog
        panel.tabs.setCurrentIndex(tab)
        panel.sync()
        panel.show()
        panel.raise_()
        panel.activateWindow()

    def open_providers(self) -> None:
        from .providers_dialog import ProvidersDialog
        ProvidersDialog(self, parent=self).exec()

    def reload_providers(self) -> None:
        """按最新 providers.toml 重建 provider 列表（管理对话框保存后调用）。

        同名同类的 provider 复用旧对象（保住 kimi web 保活进程）；
        被移除/换参（如改了 API key）的旧对象 close 释放资源。
        """
        from ..providers import default_providers

        if self._fetcher is not None:
            # 保存后旧批次仍可能发回信号。等它结束再关闭旧来源，连续保存只读取最后的配置。
            self._reload_pending = True
            return
        old = {p.name: p for p in self._providers}
        new_providers = default_providers()
        for index, p in enumerate(new_providers):
            old_p = old.get(p.name)
            if (old_p is not None and type(old_p) is type(p)
                    and getattr(old_p, "_api_key", None) == getattr(p, "_api_key", None)
                    and getattr(old_p, "reuse_key", None) == getattr(p, "reuse_key", None)):
                new_providers[index] = old.pop(p.name)  # 复用
        for p in old.values():
            # 保留清空后的 store，避免重加来源时读回删除失败的旧缓存。
            self._stores[p.name].forget_provider(p.name)
            self._watcher.forget_provider(p.name)
            poller = self._pollers.pop(p.name, None)
            if poller is None:
                p.close()
            else:
                self._retiring[poller] = p
                poller.retired.connect(self._release_retired)
                poller.retire()
        self._providers = new_providers
        reused = set(self._pollers)
        self._configure_pollers()
        for p in self._providers:
            if p.name not in self._stores:
                store = StateStore(cache_path=default_cache_path(p.name))
                store.load_cached()
                self._stores[p.name] = store
        self._apply()
        for name, poller in self._pollers.items():
            if name not in reused:
                poller.refresh()
        self._refresh_regular()

    # ---------- 数据流 ----------

    def _release_retired(self, poller: ProviderPoller) -> None:
        provider = self._retiring.pop(poller, None)
        if provider is not None:
            provider.close()
            poller.deleteLater()

    def shutdown_providers(self) -> None:
        """事件循环已结束，不能依赖 queued signal 完成清理。"""
        if self._shutting_down:
            return
        self._shutting_down = True
        self._refresh_timer.stop()
        self.stop_independent_pollers()
        for poller in list(self._retiring):
            poller.stop()
            self._release_retired(poller)
        if self._fetcher is not None:
            self._fetcher.wait()
        for provider in self._providers:
            provider.close()

    def stop_independent_pollers(self) -> None:
        for poller in self._pollers.values():
            poller.stop()
            poller.deleteLater()
        self._pollers.clear()

    def _configure_pollers(self) -> None:
        for provider in self._providers:
            interval = metadata_for(provider).poll_interval_ms
            if interval > 0 and provider.name not in self._pollers:
                poller = ProviderPoller(provider, interval, parent=self)
                poller.succeeded.connect(self._on_independent_success)
                poller.failed.connect(self._on_error)
                self._pollers[provider.name] = poller

    def _on_independent_success(self, provider: str, snap: QuotaSnapshot) -> None:
        self._on_success(provider, snap, regular=False)

    def refresh(self) -> None:
        for poller in self._pollers.values():
            poller.refresh()
        self._refresh_regular()

    def _refresh_regular(self) -> None:
        """自动批量刷新不干扰各独立来源的轮询和退避。"""
        if self._fetcher is not None:
            return  # 上一次查询还在进行，不叠加
        providers = [p for p in self._providers if p.name not in self._pollers]
        if not providers:
            return
        self._any_success = False
        self._refresh_btn.setEnabled(False)
        fetcher = QuotaFetcher(providers, parent=self)
        fetcher.succeeded.connect(self._on_success)
        fetcher.failed.connect(self._on_error)
        fetcher.finished.connect(self._on_fetch_done)
        fetcher.finished.connect(fetcher.deleteLater)  # 防线程对象累积
        self._fetcher = fetcher
        fetcher.start()

    def _on_fetch_done(self) -> None:
        if self._shutting_down:
            return
        self._refresh_btn.setEnabled(True)
        self._fetcher = None
        if self._reload_pending:
            self._reload_pending = False
            self.reload_providers()
            return
        if self._any_success:
            self._update_model_badge()
            self._scheduler.on_success()
        else:
            self._scheduler.on_failure()
        interval = self._scheduler.next_interval_ms()
        # 开启重置通知时，成功查询状态下即使 HUD 隐藏也最多 60s
        # 就再检查一次；全 provider 失败时仍保留原有退避。
        if self.notifier is not None and self._any_success:
            interval = self._notification_interval(interval)
        self._refresh_timer.setInterval(interval)

    def _notification_interval(self, interval: int) -> int:
        # 已知重置点后约一秒补查，平时不提高轮询频率。独立来源有自己的定时器。
        interval = min(interval, 60_000)
        now = time.time()
        excludes = frozenset(self._settings.get("notify_excludes") or [])
        for name, store in self._stores.items():
            snap = store.state.snapshot
            if name in self._pollers or snap is None or store.state.stale:
                continue
            for limit in snap.limits:
                for w in (limit.primary, limit.secondary):
                    if (w is None or w.reset_at is None or w.remaining_percent in (None, 100)
                            or key_excluded(window_key(name, limit, w), excludes)):
                        continue
                    if max(snap.fetched_at, now - 15) < w.reset_at < now + interval / 1000:
                        interval = min(interval, max(1000, int((w.reset_at - now + 1) * 1000)))
        return interval

    def _on_success(self, provider: str, snap: QuotaSnapshot, regular: bool = True) -> None:
        if self._reload_pending or self._shutting_down:
            return
        if regular:
            self._any_success = True
        previous = self._stores[provider].state
        self._stores[provider].on_success(snap)
        if previous.error is not None:
            logger.info("provider %s 已恢复", provider)
        display = next((p.display_name for p in self._providers if p.name == provider),
                       provider)
        notify_resets(self.notifier, self._watcher,
                      next(v for v in self._current_views() if v.name == provider), display, snap,
                      frozenset(self._settings.get("notify_excludes") or []),
                      render_image=lambda title: quota_png(self._current_views(), self._settings, title))
        if not self._update_rows(previous, self._stores[provider].state):
            self._apply()

    def _update_rows(self, previous: ViewState, current: ViewState) -> bool:
        """普通刷新只更新已有控件，避免每个来源返回时整窗消失再重建。"""
        old, new = previous.snapshot, current.snapshot
        if (previous.stale or old is None or new is None or old.plan_type != new.plan_type
                or len(old.limits) != len(new.limits)):
            return False
        replacements = {}
        for a, b in zip(old.limits, new.limits):
            if (a.limit_id, a.limit_name, a.credits) != (b.limit_id, b.limit_name, b.credits):
                return False
            if self._compact and a.secondary != b.secondary:
                return False  # 紧凑模式下分组标题可能新增耗尽提示
            for before, after in ((a.primary, b.primary), (a.secondary, b.secondary)):
                if before is None and after is None:
                    continue
                if before is None or after is None or before.label != after.label:
                    return False
                replacements[id(before)] = after
        now = time.time()
        for i, (row, window) in enumerate(self._rows):
            updated = replacements.get(id(window))
            if updated is not None:
                if updated != window:
                    row.bind(updated, now, show_countdown=not self._compact)
                self._rows[i] = (row, updated)
        for i, (label, state) in enumerate(self._fresh_labels):
            if state is previous:
                self._fresh_labels[i] = (label, current)
        self._retick()
        self.state_changed.emit(self._current_views())
        return True

    def _on_error(self, provider: str, message: str) -> None:
        if self._reload_pending or self._shutting_down:
            return
        store = self._stores[provider]
        if store.state.error != message:
            store.on_error(message)
            self._apply()

    def _current_views(self) -> list[ProviderView]:
        return [
            ProviderView.from_provider(p, self._stores[p.name].state)
            for p in self._providers
        ]

    def _apply(self) -> None:
        # 防抖动：重建期间禁止重绘——清空→逐行重建→adjustSize 的中间状态
        # （窗口塌缩成空壳再长回来）不会被画出来，用户只看到最终结果
        self.setUpdatesEnabled(False)
        try:
            self._apply_rebuild()
        finally:
            self.setUpdatesEnabled(True)
        self.state_changed.emit(self._current_views())

    def _apply_rebuild(self) -> None:
        self._clear_content()
        self._update_model_badge()  # 每次刷新重读 config.toml，改模型即时生效
        # 显示内容开关（托盘菜单勾选）：隐藏的额度项不渲染
        hidden = frozenset(self._settings.get("hud_hidden") or [])

        def _hidden(limit, w) -> bool:
            return key_excluded(window_key(p.name, limit, w), hidden)

        for p in self._providers:
            st = self._stores[p.name].state
            if st.snapshot and not any(
                w is not None and not _hidden(limit, w)
                for limit in st.snapshot.limits for w in (limit.primary, limit.secondary)
            ):
                continue
            if self.theme_id == "classic":
                section = self._content
            else:
                card = QFrame()
                card.setObjectName("providerCard")
                t = self.theme
                card.setStyleSheet(f"QFrame#providerCard {{ background:{t.card};"
                                   f"border:1px solid {t.border}; border-radius:{t.radius}px; }}")
                self._content.addWidget(card)
                section = QVBoxLayout(card)
                x, y = {"blocks": (9, 4), "rule": (12, 6)}.get(t.bar, (12, 8))
                section.setContentsMargins(x, y, x, y)
                section.setSpacing(2)
            self._add_provider_header(section, p, st)
            snap = st.snapshot
            if snap is None:
                hint = error_hint(st.error or "")
                text = f"  ⚠ {_short(st.error or tr('无数据'), ERROR_MAX_CHARS)}"
                if hint:
                    text += f"\n  💡 {hint}"
                body = QLabel(text)
                body.setWordWrap(True)
                body.setToolTip(str(st.error or ""))  # 完整错误放 tooltip
                body.setStyleSheet(f"color: {self.theme.muted};")
                section.addWidget(body)
                continue
            view = ProviderView.from_provider(p, st)
            now_ts = time.time()
            for index, limit in enumerate(snap.limits):
                if self._compact and index > 0 and not view.metadata.compact_all_buckets:
                    continue
                wins = [w for w in (limit.primary, None if self._compact else limit.secondary)
                        if w is not None and not _hidden(limit, w)]
                title = bucket_label(view, limit)
                secondary = limit.secondary
                alert = ""
                if (self._compact and not st.stale and secondary is not None
                        and not secondary.is_balance and secondary.remaining_percent == 0
                        and (secondary.reset_at is None or now_ts < secondary.reset_at)
                        and not _hidden(limit, secondary)):
                    alert = tr("{label}已耗尽").format(label=secondary.label)
                if (wins and title) or alert:
                    sep = QLabel()
                    sep.setTextFormat(Qt.TextFormat.RichText)
                    text = html.escape(title or "")
                    if alert:
                        text += (" · " if text else "") + f"<span style='color:{self.theme.critical}'>{html.escape(alert)}</span>"
                    if self.theme_id == "classic":
                        sep.setText(f"  ── {text} ──")
                        sep.setStyleSheet(f"color: {self.theme.muted}; font-size: 11px;")
                    else:
                        sep.setText(text)
                        sep.setStyleSheet(f"color: {self.theme.accent}; font-size: 11px; font-weight: bold; padding-top: 3px;")
                    section.addWidget(sep)
                for w in wins:
                    self._add_window_row(section, w, now_ts, st.stale)
                if (index == 0 and limit.credits is not None
                        and limit.credits.has_credits and not self._compact):
                    c = limit.credits
                    balance = tr("无限") if c.unlimited else (c.balance or "?")
                    lbl = QLabel("  " + tr("信用额度余额: {b}").format(b=balance))
                    lbl.setStyleSheet(f"color: {self.theme.muted};")
                    section.addWidget(lbl)
            if self.theme_id == "classic":
                self._add_fresh_line(st)

        if self._providers and self._content.count() == 0:
            empty = QLabel(tr("所有额度均已隐藏，点滑杆按钮重新选择"))
            empty.setStyleSheet(f"color: {self.theme.text}; font-size: 12px; padding: 8px;")
            empty.setWordWrap(True)
            self._content.addWidget(empty)
        self._update_footer()
        self.adjustSize()

    def _add_provider_header(self, section: QVBoxLayout, provider, st: ViewState) -> None:
        color = metadata_for(provider).color
        plan = ""
        if st.snapshot is not None and st.snapshot.plan_type:
            plan = f" · {st.snapshot.plan_type}"
        if self.theme_id == "classic":
            header = QLabel(f"<span style='color:{color}'>●</span> "
                            f"{html.escape(provider.display_name)}{html.escape(plan)}")
            header.setTextFormat(Qt.TextFormat.RichText)
            header.setStyleSheet(f"color: {self.theme.text}; font-weight: bold; font-size: 12px;")
            self._section_headers.append(header)
            self._content.addWidget(header)
            return
        line = QWidget()
        layout = QHBoxLayout(line)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)
        header = QLabel()
        header.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        header.setTextFormat(Qt.TextFormat.RichText)
        header.setStyleSheet(f"color: {self.theme.text}; font-size: 14px;")
        layout.addWidget(header, 1)
        available = HUD_WIDTH - 44
        if st.snapshot is not None:
            lbl = QLabel()
            self._set_fresh_text(lbl, st)
            self._fresh_labels.append((lbl, st))
            layout.addWidget(lbl)
            available -= lbl.sizeHint().width() + layout.spacing()
        # 陈旧时保留来源名称，使长套餐名优先让位给警示和更新时间。
        status = html.escape(tr("⚠ 数据陈旧")) if st.stale else ""
        dot = "#d29922" if st.stale else color
        full = provider.display_name + plan
        header.setText(f"<span title='{status}' style='color:{dot}'>●</span> "
                       f"<b>{html.escape(provider.display_name)}</b>"
                       f"<span style='color:{self.theme.muted};font-size:11px'>{html.escape(plan)}</span>")
        if st.snapshot is not None and not st.stale and header.sizeHint().width() > available:
            # 时间标签可在空格处折行，优先保证来源和套餐名可读。
            label_width = max(68, HUD_WIDTH - 44 - layout.spacing() - header.sizeHint().width())
            lbl.setWordWrap(True)
            lbl.setMaximumWidth(label_width)
            available = HUD_WIDTH - 44 - layout.spacing() - label_width
        if st.error or header.sizeHint().width() > available:
            header.setToolTip(st.error or html.escape(full))
        self._section_headers.append(header)
        section.addWidget(line)

    def _add_window_row(self, section: QVBoxLayout, w: QuotaWindow, now_ts: float, stale: bool = False) -> None:
        row = _WindowRow(theme=self.theme)
        row.bind(w, now_ts, show_countdown=not self._compact, stale=stale)
        self._rows.append((row, w))
        section.addWidget(row)

    def _add_fresh_line(self, st: ViewState) -> None:
        """分区末尾的新鲜度行：各自显示该 provider 的更新时间/陈旧标记。"""
        lbl = QLabel()
        self._set_fresh_text(lbl, st)
        self._fresh_labels.append((lbl, st))
        self._content.addWidget(lbl)

    def _set_fresh_text(self, lbl: QLabel, st: ViewState) -> None:
        fresh = StateStore.freshness_text(st.fetched_at)
        lbl.setToolTip(st.error or "")
        if st.stale:
            lbl.setText(tr("⚠ 数据陈旧 · 更新于 {f}").format(f=fresh))
            lbl.setStyleSheet(f"color: {self.theme.warning}; font-size: 11px;")
        else:
            lbl.setText(tr("更新于 {f}").format(f=fresh))
            lbl.setStyleSheet(f"color: {self.theme.muted}; font-size: 11px;")

    def _update_model_badge(self) -> None:
        info = read_model_info()
        if info is None:
            self._model_badge.hide()
            return
        style = BADGE_FAST_STYLE if info.is_fast else BADGE_NORMAL_STYLE
        if self.theme_id == "classic":
            style = CLASSIC_BADGE_FAST_STYLE if info.is_fast else CLASSIC_BADGE_NORMAL_STYLE
        elif self.theme != MINT:
            ink = self.theme.warning if info.is_fast else self.theme.text
            style = (f"background-color:{self.theme.track}; color:{ink}; border:1px solid {self.theme.border};"
                     f"border-radius:{min(8, self.theme.radius)}px; padding:0px 7px; font-size:10px;")
        self._model_badge.setStyleSheet(style)
        self._model_badge.ensurePolished()
        self._title.ensurePolished()
        overhead = 24 + 4 * 26 + 6 * 3 if self.theme_id == "classic" else 22 + 24 + 4 * 27 + 7 * 4
        available = max(0, HUD_WIDTH - overhead - self._title.sizeHint().width())
        self._model_badge.setText(_badge_html(info))
        self._model_badge.setToolTip(html.escape(info.display))
        natural = self._model_badge.sizeHint().width()
        # 一行排不下的普通型号可移至标题下方，超长自定义名称仍省略。
        below = available < natural <= HUD_WIDTH - 24
        if below and self._title_bar.indexOf(self._model_badge) != -1:
            self._title_bar.removeWidget(self._model_badge)
            self.layout().insertWidget(1, self._model_badge, 0, Qt.AlignmentFlag.AlignLeft)
        elif not below and self._title_bar.indexOf(self._model_badge) == -1:
            self.layout().removeWidget(self._model_badge)
            self._title_bar.insertWidget(2, self._model_badge)
        self._model_badge.setMaximumWidth(natural if below else available)
        if not below and natural > available:
            text = ("⚡ " if info.is_fast else "") + info.display
            short = self._model_badge.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, max(0, available - 18))
            self._model_badge.setText(html.escape(short))
        self._model_badge.show()

    def _update_footer(self) -> None:
        """页脚只在"所有 provider 都没数据"时显示错误；有数据时隐藏
        （各分区有自己的新鲜度行）。"""
        views = self._current_views()
        has_data = any(v.state.snapshot is not None for v in views)
        if has_data:
            self._footer.hide()
            return
        self._footer.show()
        first_err = next((v.state.error for v in views if v.state.error), None)
        self._footer.setText(
            f"⚠ {_short(first_err, FOOTER_MAX_CHARS)}" if first_err else tr("无数据"))

    def _retick(self) -> None:
        """30s tick：重排倒计时与各分区新鲜度，不触发网络查询。"""
        now_ts = dt.datetime.now().timestamp()
        for row, w in self._rows:
            row.update_countdown(w, now_ts)
        for lbl, st in self._fresh_labels:
            self._set_fresh_text(lbl, st)

    # ---------- 外观与交互 ----------

    def showEvent(self, event) -> None:  # noqa: N802
        self._scheduler.set_visible(True)
        self._refresh_timer.setInterval(self._scheduler.next_interval_ms())
        # 重新显示时若数据已过期，立即补一次刷新
        fetched = [s.state.fetched_at for s in self._stores.values()]
        oldest = min((f for f in fetched if f is not None), default=None)
        if oldest is None or time.time() - oldest > REFRESH_INTERVAL_MS / 1000:
            if self._pollers:
                self._refresh_regular()
            else:
                self.refresh()
        super().showEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._scheduler.set_visible(False)
        interval = self._scheduler.next_interval_ms()
        if self.notifier is not None and self._any_success:
            interval = self._notification_interval(interval)
        self._refresh_timer.setInterval(interval)
        self._settings.set("pos", [self.x(), self.y()])
        super().hideEvent(event)

    def restore_position(self) -> None:
        """启动时恢复上次位置（show 之前调用）。"""
        pos = self._settings.get("pos")
        if (isinstance(pos, list) and len(pos) == 2
                and all(isinstance(v, int) for v in pos)):
            self.move(pos[0], pos[1])

    def show_and_activate(self) -> None:
        """Restore a hidden HUD and make it reachable on the current desktop.

        ``show()/raise_()`` alone does not move a Qt.Tool window from another
        GNOME workspace.  That leaves a live process and a viewable X11 window
        that the user cannot reach from the taskbar.  On Linux/X11, use the
        optional wmctrl utility to move it to the active workspace; other
        platforms retain the normal Qt behavior.
        """
        self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()
        QTimer.singleShot(0, self._move_to_active_workspace)

    def _move_to_active_workspace(self) -> None:
        if (not self.isVisible()
                or not sys.platform.startswith("linux")
                or not os.environ.get("DISPLAY")):
            return
        wmctrl = shutil.which("wmctrl")
        if wmctrl is None:
            return
        try:
            if self._settings.get("all_workspaces"):
                active = -1  # EWMH: visible on every workspace.
            else:
                desktops = subprocess.run(
                    [wmctrl, "-d"], check=False, capture_output=True,
                    text=True, timeout=2)
                active = _active_workspace(desktops.stdout)
            if active is None:
                return
            window_id = hex(int(self.winId()))
            if active != -1:
                subprocess.run(
                    [wmctrl, "-ir", window_id, "-b", "remove,sticky"],
                    check=False, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=2)
            subprocess.run(
                [wmctrl, "-ir", window_id, "-t", str(active)],
                check=False, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=2)
            subprocess.run(
                [wmctrl, "-ia", window_id], check=False,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=2)
            if active == -1:
                subprocess.run(
                    [wmctrl, "-ir", window_id, "-b", "add,sticky"],
                    check=False, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=2)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("恢复悬浮窗到当前工作区失败: %s", exc)

    def set_all_workspaces(self, enabled: bool) -> None:
        self._settings.set("all_workspaces", enabled)
        if enabled:
            self.show_and_activate()
        elif self.isVisible():
            self._move_to_active_workspace()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = self.theme
        if self.theme_id == "classic":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(CLASSIC_BG)
            p.drawRoundedRect(self.rect(), 10, 10)
        else:
            p.setPen(QPen(QColor(t.border), 1))
            p.setBrush(t.gradient(self.width(), self.height()))
            radius = max(5, t.radius + 6)
            p.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), radius, radius)
        p.end()
        super().paintEvent(event)

    def mousePressEvent(self, e: QMouseEvent) -> None:  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = e.globalPosition().toPoint() - self.frameGeometry().topLeft()
            e.accept()

    def mouseMoveEvent(self, e: QMouseEvent) -> None:  # noqa: N802
        if self._drag_pos is not None and e.buttons() & Qt.MouseButton.LeftButton:
            self.move(e.globalPosition().toPoint() - self._drag_pos)
            e.accept()

    def mouseReleaseEvent(self, e: QMouseEvent) -> None:  # noqa: N802
        if self._drag_pos is not None:
            self._settings.set("pos", [self.x(), self.y()])  # 拖动结束即记忆位置
        self._drag_pos = None

    def mouseDoubleClickEvent(self, e: QMouseEvent) -> None:  # noqa: N802
        self.set_compact(not self._compact)

    def wheelEvent(self, e: QWheelEvent) -> None:  # noqa: N802
        steps = e.angleDelta().y() / 120
        self.set_opacity(self.windowOpacity() + steps * OPACITY_STEP)

    # ---------- 透明度 / 紧凑模式 ----------

    def set_opacity(self, value: float) -> None:
        value = max(OPACITY_MIN, min(1.0, value))
        self.setWindowOpacity(value)
        self._settings.set("opacity", value)

    def set_compact(self, compact: bool) -> None:
        if compact == self._compact:
            return
        self._compact = compact
        self._settings.set("compact", compact)
        self._apply()  # 用当前状态重建内容区
