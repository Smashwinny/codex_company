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

from PyQt6.QtCore import QThread, pyqtSignal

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
