"""取数线程与刷新调度。

- QuotaFetcher：把阻塞的 app-server 查询放到 QThread，结果经 signal 回主线程。
  每次刷新新建一个线程实例（QThread 不可重启），由 HUD 持有引用防止被 GC。
  单个 provider 失败隔 3s 同周期重试一次——上游（chatgpt.com）瞬时抖动很常见，
  不立即重试的话要等下个 60s 周期，连续几次失败就是几分钟数据陈旧。
- RefreshScheduler：决定下一次自动刷新的间隔——
  可见 60s / 隐藏 180s；检测到 codex 会话活跃（~/.codex/sessions 有新写入）30s；
  连续失败指数退避 30s×2^n，封顶 5min；成功后重置。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
import os
import time
from typing import Optional

from PyQt6.QtCore import QObject, QThread, QTimer, pyqtSignal

from .app_server import codex_home

logger = logging.getLogger("codex_quota.fetcher")

RETRY_DELAY_S = 3.0  # 同周期重试间隔
MAX_FETCH_WORKERS = 8


class QuotaFetcher(QThread):
    succeeded = pyqtSignal(str, object)  # provider name, QuotaSnapshot
    failed = pyqtSignal(str, str)        # provider name, error message

    def __init__(self, providers, timeout: float = 8.0, parent=None):
        super().__init__(parent)
        self._providers = providers
        self._timeout = timeout

    def _fetch_one(self, provider) -> tuple[str, object | None, Optional[str]]:
        t0 = time.monotonic()
        err: Optional[Exception] = None
        snap = None
        for attempt in (1, 2):
            try:
                snap = provider.fetch()
                err = None
                break
            except Exception as exc:  # 兜底：任何意外都不能让线程裸崩
                err = exc
                if getattr(provider, "waiting_for_login", False):
                    return provider.name, None, str(exc)  # 等待登录时不重复刷警告日志
                if attempt == 1:
                    logger.info("provider %s 首次失败（%.1fs），同周期重试: %s",
                                provider.name, time.monotonic() - t0, exc)
                    time.sleep(RETRY_DELAY_S)
        if err is not None:
            logger.warning("provider %s 查询失败（%.1fs）: %s",
                           provider.name, time.monotonic() - t0, err)
            return provider.name, None, str(err)
        elapsed = time.monotonic() - t0
        if elapsed > 5:
            logger.info("provider %s 查询缓慢: %.1fs", provider.name, elapsed)
        return provider.name, snap, None

    def run(self) -> None:
        if not self._providers:
            return
        # 并发查询各 provider，先完成先 emit；单个慢 provider 不再阻塞其余来源
        workers = min(len(self._providers), MAX_FETCH_WORKERS)
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="quota-fetch") as pool:
            futures = [pool.submit(self._fetch_one, p) for p in self._providers]
            for fut in as_completed(futures):
                name, snap, err = fut.result()
                if err is not None:
                    self.failed.emit(name, err)
                else:
                    self.succeeded.emit(name, snap)


ACTIVE_MS = 60_000        # 窗口可见
HIDDEN_MS = 180_000       # 窗口隐藏/最小化
BUSY_MS = 30_000          # codex 会话活跃（正在写 session 日志）
BACKOFF_BASE_MS = 30_000  # 失败退避起点
BACKOFF_MAX_MS = 300_000  # 退避封顶
SESSION_ACTIVE_WINDOW_S = 300  # sessions 目录 5 分钟内有写入视为活跃


class ProviderPoller(QObject):
    """独立周期查询：完成后计时、不重叠，失败退避，结果回到 Qt 主线程。"""

    succeeded = pyqtSignal(str, object)
    failed = pyqtSignal(str, str)
    retired = pyqtSignal(object)

    def __init__(self, provider, interval_ms: int, parent=None):
        super().__init__(parent)
        self._provider = provider
        self._interval_ms = interval_ms
        self._failures = 0
        self._stopped = False
        self._fetcher = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.refresh)

    def refresh(self) -> None:
        if self._stopped or self._fetcher is not None:
            return
        self._timer.stop()
        worker = QuotaFetcher([self._provider], parent=self)
        self._fetcher = worker
        worker.succeeded.connect(self._success)
        worker.failed.connect(self._failure)
        worker.finished.connect(self._finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _success(self, name: str, snapshot: object) -> None:
        if not self._stopped:
            self._failures = 0
            self.succeeded.emit(name, snapshot)

    def _failure(self, name: str, error: str) -> None:
        if not self._stopped:
            if getattr(self._provider, "waiting_for_login", False):
                self._failures = 0
            else:
                self._failures += 1
            self.failed.emit(name, error)

    def _finished(self) -> None:
        self._fetcher = None
        if self._stopped:
            self.retired.emit(self)
        else:
            interval = self._interval_ms if not self._failures else min(
                BACKOFF_BASE_MS * 2 ** min(self._failures - 1, 4), BACKOFF_MAX_MS)
            self._timer.start(interval)

    def retire(self) -> None:
        """热重载时立即停止投递，等在途任务自然结束再通知界面释放来源。"""
        self._stopped = True
        self._timer.stop()
        if self._fetcher is None:
            self.retired.emit(self)

    def stop(self) -> None:
        """先停轮询并等待有超时约束的查询退出，再允许调用方释放 provider。"""
        self._stopped = True
        self._timer.stop()
        if self._fetcher is not None:
            self._fetcher.wait()


_SESSION_SCAN_RECENT_DIRS = 2  # 每层最多下钻最新 2 个子目录（覆盖跨日/月/年边界）


def _dir_has_recent_file(path: str, cutoff: float, depth: int = 0) -> bool:
    """只检查当前目录文件与最新若干子目录，避免对只增不减的历史 sessions 做全量 os.walk。"""
    if depth > 4:
        return False
    try:
        entries = list(os.scandir(path))
    except OSError:
        return False
    subdirs: list[os.DirEntry] = []
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=False):
                subdirs.append(entry)
            elif entry.is_file(follow_symlinks=False):
                if entry.stat(follow_symlinks=False).st_mtime > cutoff:
                    return True
        except OSError:
            continue
    # sessions 目录按 YYYY/MM/DD 组织：按名称倒序取最新 2 个即可覆盖 5 分钟跨边界场景
    subdirs.sort(key=lambda e: e.name, reverse=True)
    for sub in subdirs[:_SESSION_SCAN_RECENT_DIRS]:
        if _dir_has_recent_file(sub.path, cutoff, depth + 1):
            return True
    return False


def codex_session_active(now: Optional[float] = None) -> bool:
    """~/.codex/sessions 最近 5 分钟内是否有文件被写入（说明正在跑任务）。"""
    sessions = os.path.join(codex_home(), "sessions")
    ts = now if now is not None else time.time()
    return _dir_has_recent_file(sessions, ts - SESSION_ACTIVE_WINDOW_S)


class RefreshScheduler:
    """无状态 UI 依赖的纯逻辑类，便于单测。"""

    def __init__(self) -> None:
        self.visible = True
        self._failures = 0

    def set_visible(self, visible: bool) -> None:
        self.visible = visible

    def on_success(self) -> None:
        self._failures = 0

    def on_failure(self) -> None:
        self._failures += 1

    def next_interval_ms(self, session_active: Optional[bool] = None) -> int:
        if self._failures > 0:
            return min(BACKOFF_BASE_MS * (2 ** (self._failures - 1)), BACKOFF_MAX_MS)
        if not self.visible:
            return HIDDEN_MS
        if session_active is None:
            session_active = codex_session_active()
        return BUSY_MS if session_active else ACTIVE_MS
