"""Codex app-server JSON-RPC 客户端。

数据源：启动 `codex app-server` 子进程，经 stdin/stdout 走 JSON-RPC，
调用只读方法 account/rateLimits/read。不读 auth.json、不碰凭证，
认证由 codex CLI 自身完成。该协议为 experimental，解析层全字段容错。

参考实现：ai-fuelgauge（协议交互）、codex-usage-monitor（查完即释放进程）。
"""

from __future__ import annotations

import dataclasses
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from .bootstrap import managed_codex_path

DEFAULT_TIMEOUT = 15.0  # 秒；超时即 kill 子进程（云端查询实测 2-8s，8s 太紧）
from . import __version__


CLIENT_INFO = {"name": "codex-quota", "version": __version__}


class AppServerError(Exception):
    """查询失败的统一错误类型，message 面向用户可读。"""


class CodexNotFoundError(AppServerError):
    pass


# 货币符号（余额型 provider 用）
CURRENCY_SYMBOLS = {"CNY": "¥", "USD": "$", "EUR": "€"}


@dataclass
class QuotaWindow:
    """单个限流窗口。字段缺失时全部为 None（未知），与 0（已用 0%）严格区分。

    两种形态：
    - 窗口型（codex/kimi）：used_percent + window_minutes + reset_at
    - 余额型（deepseek 等）：abs_remaining + abs_unit（无窗口、无重置时间）
    """

    used_percent: Optional[float] = None
    window_minutes: Optional[int] = None
    reset_at: Optional[float] = None  # Unix 秒
    abs_remaining: Optional[float] = None  # 余额型：绝对剩余量（如 12.34 元）
    abs_unit: Optional[str] = None         # 余额型单位：CNY / USD / credits …

    @property
    def is_balance(self) -> bool:
        """余额型：无百分比但有绝对余额。"""
        return self.used_percent is None and self.abs_remaining is not None

    @property
    def remaining_percent(self) -> Optional[float]:
        """剩余额度百分比（展示层统一用这个）。"""
        if self.used_percent is None:
            return None
        return max(0.0, 100.0 - self.used_percent)

    @property
    def remaining_text(self) -> str:
        """只在真正用尽或满额时显示 0% 或 100%。"""
        from .i18n import tr

        rem = self.remaining_percent
        if rem is None:
            return "?"
        value = "<1" if 0 < rem < 1 else ">99" if 99 < rem < 100 else str(int(rem + 0.5))
        return tr("剩 {p}%").format(p=value)

    @property
    def abs_text(self) -> Optional[str]:
        """余额型展示文本：¥12.34 / $5.00 / 100 credits。"""
        if self.abs_remaining is None:
            return None
        unit = self.abs_unit or ""
        symbol = CURRENCY_SYMBOLS.get(unit)
        if symbol:
            return f"{symbol}{self.abs_remaining:.2f}"
        return f"{self.abs_remaining:.2f} {unit}".rstrip()

    @property
    def abs_level(self) -> Optional[str]:
        """余额告警等级：crit（红）/ warn（黄）/ ok（绿）。阈值按币种经验值。"""
        if self.abs_remaining is None:
            return None
        warn_at, crit_at = {"USD": (5.0, 1.0), "EUR": (5.0, 1.0)}.get(
            self.abs_unit or "", (20.0, 5.0))
        if self.abs_remaining <= crit_at:
            return "crit"
        if self.abs_remaining <= warn_at:
            return "warn"
        return "ok"

    @property
    def label(self) -> str:
        """窗口名称（随 i18n 语言输出）；余额型固定为"余额"。"""
        from .i18n import tr

        if self.is_balance:
            return tr("余额")
        m = self.window_minutes
        if m is None:
            return tr("窗口")
        if m <= 360:
            return tr("5小时")
        if m >= 40000:
            return tr("本月")
        if m >= 5000:
            return tr("本周")
        return tr("{h}小时").format(h=f"{m / 60:.0f}")

    def reset_in_seconds(self, now: Optional[float] = None) -> Optional[float]:
        if self.reset_at is None:
            return None
        return self.reset_at - (now if now is not None else time.time())


@dataclass
class Credits:
    has_credits: bool = False
    unlimited: bool = False
    balance: Optional[str] = None


@dataclass
class RateLimit:
    limit_id: str
    limit_name: Optional[str] = None
    plan_type: Optional[str] = None
    primary: QuotaWindow = field(default_factory=QuotaWindow)
    secondary: Optional[QuotaWindow] = None
    credits: Optional[Credits] = None


@dataclass
class QuotaSnapshot:
    """一次查询的完整结果。fetched_at 为本地 Unix 秒。provider 标识数据源。"""

    fetched_at: float
    plan_type: Optional[str]
    limits: list[RateLimit]  # 主限额在前，附加限额桶（如 Spark）在后
    provider: str = "codex"

    @property
    def primary_limit(self) -> Optional[RateLimit]:
        return self.limits[0] if self.limits else None


_resolved_bin: Optional[str] = None
_blacklisted_bins: set[str] = set()


def find_codex_bin() -> str:
    """定位 codex 可执行文件（结果缓存；spawn 失败的路径拉黑后自动换候选）。

    CODEX_BIN 环境变量可覆盖（容忍指向目录）。

    PATH 找不到时回退搜索：
    - Linux/mac: nvm 版本目录——nvm 切换默认 Node 版本后，装在旧版本
      全局下的 codex 会从 PATH 消失（实测踩坑：v20 装 codex，nvm 切到
      v24 后"未找到 codex"）
    - Windows: 手动扫 PATH + npm prefix + 常见安装位置。注意 MSIX/商店版
      codex 的 codex.exe 是指向 WindowsApps 的重解析 shim——isfile/exists/
      shutil.which 的 stat 跟随链接时会被 WindowsApps 的 ACL 拒绝
      （内测实测：文件明明在、where 能找到，exists 也返回 False），
      所以 Windows 上用 lexists（只查链接节点本身，不跟随）。
      "能不能跑"由 spawn 兜底：spawn 失败的路径进黑名单，下次自动换候选。
    """
    global _resolved_bin
    if _resolved_bin is not None:
        return _resolved_bin
    _resolved_bin = _discover_codex_bin()
    return _resolved_bin


def invalidate_codex_bin(path: str) -> None:
    """spawn 失败（如 MSIX 包内 exe 被 WinError 5 拒绝）时拉黑并清缓存，
    下次查询自动发现顺位切换到下一个候选——无需用户手动改环境变量。"""
    global _resolved_bin
    if _resolved_bin == path:
        _resolved_bin = None
    _blacklisted_bins.add(path)


def reset_codex_bin_cache() -> None:
    """刚装好/卸载 codex 时调用：清缓存触发重新发现（黑名单保留）。"""
    global _resolved_bin
    _resolved_bin = None


def _discover_codex_bin() -> str:
    is_win = sys.platform == "win32"

    def _usable(path: str) -> bool:
        if is_win:
            # 强制可执行后缀：防止把目录（如 CODEX_BIN 指向 ...\bin 且 isdir
            # 因 junction ACL 返回 False）当可执行文件返回
            if not path.lower().endswith((".exe", ".cmd", ".bat")):
                return False
            return os.path.lexists(path)
        return os.path.isfile(path) and os.access(path, os.X_OK)

    def _ok(path: str) -> bool:
        """存在 且 不在 spawn 失败黑名单里。"""
        return path not in _blacklisted_bins and _usable(path)

    override = os.environ.get("CODEX_BIN")
    if override:
        candidates = [override]
        if os.path.isdir(override):
            # 容忍指向目录（内测实测有人设成 ...\bin 目录）：补可执行名
            candidates = [os.path.join(override, n)
                          for n in ("codex.exe", "codex.cmd", "codex.bat",
                                    "codex")]
        for cand in candidates:
            if _ok(cand):
                return cand
        # 指向无效路径（填错/已卸载残留）不应硬失败——警告后继续正常发现流程，
        # 否则一个过期的环境变量会把整个定位链路锁死（内测实测踩到）
        import logging

        logging.getLogger("codex_quota.app_server").warning(
            "CODEX_BIN 指向的文件不可执行，忽略并继续自动发现: %s", override)
    tried = []
    if is_win:
        # shutil.which 的 isfile 过滤会误杀 MSIX shim——手动扫 PATH，只认存在。
        # 进程环境可能是登录时的旧快照（工具装好后没注销重登就扫不到），
        # 注册表里的用户/系统 PATH 才是最新的——合并去重
        path_entries = os.environ.get("PATH", "").split(os.pathsep)
        try:
            for entry in _windows_registry_path_entries():
                if entry not in path_entries:
                    path_entries.append(entry)
        except Exception:
            pass
        for d in path_entries:
            if not d:
                continue
            for name in ("codex.exe", "codex.cmd", "codex.bat"):
                cand = os.path.join(d, name)
                if _ok(cand):
                    return cand
        tried.append("PATH")
    else:
        path = shutil.which("codex")
        if path is not None and _ok(path):
            return path
        tried.append("PATH")
    import glob

    if is_win:
        prefix = _npm_prefix()
        if prefix:
            tried.append(f"npm prefix: {prefix}")
        candidates = _windows_codex_candidates()
    else:
        candidates = [managed_codex_path()]  # 我们托管安装的（免 Node）
        candidates += sorted(
            glob.glob(os.path.join(os.path.expanduser("~"), ".nvm", "versions",
                                   "node", "*", "bin", "codex")),
            reverse=True,  # 版本号大的优先
        )
    for candidate in candidates:
        if _ok(candidate):
            return candidate
    tried.extend(candidates)
    # 报错信息直接带上所有找过的位置——远程排障不用来回要日志
    raise CodexNotFoundError(
        "未找到 codex 可执行文件。请先安装 Codex CLI 并登录（codex login），"
        "或设置 CODEX_BIN 环境变量。\n已查找: " + "；".join(tried)
    )


_NPM_PREFIX_UNSET = object()
_npm_prefix_cache: object = _NPM_PREFIX_UNSET


def _npm_prefix() -> Optional[str]:
    """npm 全局 prefix（可被 npm config 自定义，默认 %APPDATA%\\npm）。

    只在 PATH 找不到 codex 的兜底路径上调用一次并缓存；查询失败返回 None。
    """
    global _npm_prefix_cache
    if _npm_prefix_cache is not _NPM_PREFIX_UNSET:
        return _npm_prefix_cache or None  # type: ignore[return-value]
    prefix = ""
    npm = shutil.which("npm")
    if npm:
        try:
            from .proc import hidden_console_kwargs, run_external, wrap_cmd_shim

            out = run_external(wrap_cmd_shim([npm, "config", "get", "prefix"]),
                               capture_output=True, text=True, timeout=10,
                               **hidden_console_kwargs())
            if out.returncode == 0:
                prefix = (out.stdout or "").strip()
        except Exception:
            prefix = ""
    _npm_prefix_cache = prefix
    return prefix or None


def _windows_registry_path_entries() -> list[str]:
    """从注册表读最新的用户/系统 PATH。

    进程环境是启动时刻（可能开机自启）的快照——工具装好后没注销重登，
    进程 PATH 里就没有新条目（内测实测：终端 where 能找到，应用找不到）。
    注册表里的才是最新的。
    """
    import winreg

    entries: list[str] = []
    for root, sub in (
        (winreg.HKEY_CURRENT_USER, "Environment"),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
    ):
        try:
            with winreg.OpenKey(root, sub) as k:
                raw, _ = winreg.QueryValueEx(k, "Path")
            entries.extend(e for e in os.path.expandvars(str(raw)).split(";") if e)
        except (FileNotFoundError, OSError):
            continue
    return entries


def _windows_codex_candidates() -> list[str]:
    """Windows 下 codex 的常见安装位置（PATH 之外的兜底，按可能性排序）。"""
    appdata = os.environ.get("APPDATA") or ""
    local = os.environ.get("LOCALAPPDATA") or ""
    candidates = []
    prefix = _npm_prefix()  # npm 自定义 prefix（与默认不同才值得查）
    if prefix:
        candidates.append(os.path.join(prefix, "codex.cmd"))
    candidates += [
        # MSIX/商店版的应用执行别名——商店包目录里的 exe 直接 CreateProcess
        # 会被拒（WinError 5），必须从别名启动（内测实测）
        os.path.join(local, "Microsoft", "WindowsApps", "codex.exe"),
        os.path.join(appdata, "npm", "codex.cmd"),              # npm 全局默认
        # Codex 官方独立安装包（OpenAI\Codex 目录，bin 有无子级两种布局都试）
        os.path.join(local, "Programs", "OpenAI", "Codex", "bin", "codex.exe"),
        os.path.join(local, "Programs", "OpenAI", "Codex", "codex.exe"),
        os.path.join(local, "Programs", "codex", "codex.exe"),
        os.path.join(os.path.expanduser("~"), ".codex", "bin", "codex.exe"),
        managed_codex_path(),  # 我们托管安装的（免 Node，向导自动装）
    ]
    return candidates


def codex_home() -> str:
    """Codex CLI 的数据目录（CODEX_HOME 可覆盖，默认 ~/.codex）。"""
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")


def is_logged_in() -> bool:
    """是否存在本地登录凭证（auth.json）。用于错误引导，绝不读取其内容。"""
    return os.path.isfile(os.path.join(codex_home(), "auth.json"))


def _parse_window(raw: Any) -> Optional[QuotaWindow]:
    if not isinstance(raw, dict):
        return None
    used = raw.get("usedPercent")
    mins = raw.get("windowDurationMins")
    resets = raw.get("resetsAt")
    return QuotaWindow(
        # 用 is-not-None 判断，保留合法的 0 值
        used_percent=float(used) if used is not None else None,
        window_minutes=int(mins) if mins is not None else None,
        reset_at=float(resets) if isinstance(resets, (int, float)) else None,
    )


def _parse_credits(raw: Any) -> Optional[Credits]:
    if not isinstance(raw, dict):
        return None
    return Credits(
        has_credits=bool(raw.get("hasCredits")),
        unlimited=bool(raw.get("unlimited")),
        balance=raw.get("balance") if raw.get("balance") is not None else None,
    )


def _parse_limit(raw: dict[str, Any]) -> RateLimit:
    return RateLimit(
        limit_id=raw.get("limitId") or "?",
        limit_name=raw.get("limitName"),
        plan_type=raw.get("planType"),
        primary=_parse_window(raw.get("primary")) or QuotaWindow(),
        secondary=_parse_window(raw.get("secondary")),
        credits=_parse_credits(raw.get("credits")),
    )


def snapshot_to_dict(snap: QuotaSnapshot) -> dict[str, Any]:
    """序列化为可 JSON 化的 dict（dataclasses.asdict 的别名，集中在一处便于演进）。"""
    return dataclasses.asdict(snap)


def snapshot_from_dict(d: dict[str, Any]) -> QuotaSnapshot:
    """从 dict 还原快照。字段缺失/多余均容错（缓存跨版本兼容）。"""

    def _window(raw: Any) -> Optional[QuotaWindow]:
        if not isinstance(raw, dict):
            return None
        return QuotaWindow(
            used_percent=raw.get("used_percent"),
            window_minutes=raw.get("window_minutes"),
            reset_at=raw.get("reset_at"),
            abs_remaining=raw.get("abs_remaining"),
            abs_unit=raw.get("abs_unit"),
        )

    def _credits(raw: Any) -> Optional[Credits]:
        if not isinstance(raw, dict):
            return None
        return Credits(
            has_credits=bool(raw.get("has_credits")),
            unlimited=bool(raw.get("unlimited")),
            balance=raw.get("balance"),
        )

    limits: list[RateLimit] = []
    for raw in d.get("limits") or []:
        if not isinstance(raw, dict):
            continue
        limits.append(RateLimit(
            limit_id=raw.get("limit_id") or "?",
            limit_name=raw.get("limit_name"),
            plan_type=raw.get("plan_type"),
            primary=_window(raw.get("primary")) or QuotaWindow(),
            secondary=_window(raw.get("secondary")),
            credits=_credits(raw.get("credits")),
        ))
    return QuotaSnapshot(
        fetched_at=float(d.get("fetched_at") or 0),
        plan_type=d.get("plan_type"),
        limits=limits,
        provider=d.get("provider") or "codex",  # 旧缓存无此字段 → codex
    )


def parse_rate_limits_response(result: dict[str, Any], now: Optional[float] = None) -> QuotaSnapshot:
    """把 account/rateLimits/read 的 result 块归一化为 QuotaSnapshot。

    主限额来自顶层 rateLimits；rateLimitsByLimitId 中与主 limitId 不同的条目
    作为附加限额桶追加（如 GPT-5.3-Codex-Spark）。
    """
    fetched_at = now if now is not None else time.time()
    rl = result.get("rateLimits")
    if not isinstance(rl, dict):
        raise AppServerError("app-server 返回中缺少 rateLimits 数据")

    limits: list[RateLimit] = []
    main = _parse_limit(rl)
    limits.append(main)

    by_id = result.get("rateLimitsByLimitId")
    if isinstance(by_id, dict):
        for limit_id, entry in by_id.items():
            if limit_id == main.limit_id or not isinstance(entry, dict):
                continue
            limits.append(_parse_limit(entry))

    return QuotaSnapshot(fetched_at=fetched_at, plan_type=main.plan_type, limits=limits)


class AppServerClient:
    """每次查询独立 spawn 一个 app-server，查完即 terminate，避免进程泄漏。"""

    def __init__(self, codex_bin: Optional[str] = None, timeout: float = DEFAULT_TIMEOUT):
        self.codex_bin = codex_bin or find_codex_bin()
        self.timeout = timeout

    def read_rate_limits(self) -> QuotaSnapshot:
        from .proc import hidden_console_kwargs, popen_external, wrap_cmd_shim

        # pythonw 启动的 GUI 没有可继承控制台；codex.cmd 会经 cmd.exe /c，
        # 不显式禁止窗口就可能在每次额度刷新时闪出黑框
        last_exc = None
        proc = None
        attempted: list[str] = []
        while True:
            attempted.append(self.codex_bin)
            try:
                proc = popen_external(
                    wrap_cmd_shim([self.codex_bin, "app-server"]),  # Windows npm 是 codex.cmd
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    bufsize=1,
                    **hidden_console_kwargs(),
                )
                break
            except OSError as exc:
                last_exc = exc
                if sys.platform != "win32":
                    break
                invalidate_codex_bin(self.codex_bin)
                try:
                    next_bin = find_codex_bin()
                except CodexNotFoundError:
                    break
                if next_bin in attempted:
                    break
                self.codex_bin = next_bin

        if proc is None:
            # WinError 5（拒绝访问）常见于商店/MSIX 版 Codex 桌面应用的包内
            # exe——它不是 CLI，被容器锁住无法由外部进程启动（内测实测）。
            # 黑名单只在 Windows 生效：POSIX 的 spawn 失败多是瞬时性的
            # （资源压力等），拉黑唯一正确的 codex 路径反而是回退
            raise AppServerError(
                f"无法启动 codex（已尝试: {'；'.join(attempted)}）: {last_exc}\n"
                f"提示：如果装的是微软商店的 Codex 桌面应用，它和 Codex CLI "
                f"不是一回事——请在初始设置中选择‘自动安装’，"
                f"或设置 CODEX_BIN 指向真实的 codex.exe/codex.cmd"
            ) from last_exc
        lines: queue.Queue[str] = queue.Queue()

        def _pump() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                lines.put(line)

        reader = threading.Thread(target=_pump, daemon=True)
        reader.start()
        try:
            self._send(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                              "params": {"clientInfo": CLIENT_INFO}})
            self._send(proc, {"jsonrpc": "2.0", "id": 2,
                              "method": "account/rateLimits/read", "params": {}})
            result = self._await_response(lines, want_id=2)
        finally:
            self._reap(proc)

        if "error" in result:
            raise AppServerError(f"app-server 返回错误: {result['error']}")
        payload = result.get("result")
        if not isinstance(payload, dict):
            raise AppServerError("app-server 响应格式异常（缺少 result）")
        return parse_rate_limits_response(payload)

    @staticmethod
    def _send(proc: subprocess.Popen, msg: dict[str, Any]) -> None:
        assert proc.stdin is not None
        try:
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise AppServerError(f"无法向 app-server 写入请求: {exc}") from exc

    def _await_response(self, lines: queue.Queue[str], want_id: int) -> dict[str, Any]:
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AppServerError(f"app-server 响应超时（{self.timeout:.0f} 秒）")
            try:
                line = lines.get(timeout=remaining)
            except queue.Empty:
                raise AppServerError(f"app-server 响应超时（{self.timeout:.0f} 秒）")
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue  # 跳过非 JSON 的日志行
            if msg.get("id") == want_id:
                return msg

    @staticmethod
    def _reap(proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return
        if sys.platform == "win32":
            # npm 的 codex.cmd 会形成 cmd.exe -> node/codex 进程树；只 terminate
            # 根 cmd 会留下 app-server。复用统一的 Windows taskkill /T 回收。
            from .proc import kill_tree

            kill_tree(proc, timeout=1)
            return
        proc.terminate()
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1)
