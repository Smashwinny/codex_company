"""Grok CLI 只读 billing 扩展；认证由 CLI 管理，本项目不读取登录凭据。"""

from __future__ import annotations

import json
import math
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from typing import Any, Optional

from .. import proc
from ..app_server import QuotaSnapshot, QuotaWindow, RateLimit


class GrokError(Exception):
    pass


def find_grok_bin() -> Optional[str]:
    """优先 GROK_BIN、PATH，再检查常见安装目录；不访问凭据文件。"""
    is_win = sys.platform == "win32"

    def usable(path: str) -> bool:
        return os.path.isfile(path) and (is_win or os.access(path, os.X_OK))

    override = os.environ.get("GROK_BIN")
    if override:
        override = os.path.expanduser(override)
        if usable(override):
            return override
    found = shutil.which("grok")
    if found:
        return found
    directories = [os.path.expanduser(p) for p in (
        "~/.local/bin", "~/.grok/bin", "~/.npm-global/bin",
    )]
    if is_win:
        if os.environ.get("APPDATA"):
            directories.append(os.path.join(os.environ["APPDATA"], "npm"))
        if os.environ.get("LOCALAPPDATA"):
            directories.append(os.path.join(os.environ["LOCALAPPDATA"], "Programs", "Grok", "bin"))
    names = ("grok.exe", "grok.cmd", "grok.bat") if is_win else ("grok",)
    for directory in directories:
        for name in names:
            candidate = os.path.join(directory, name)
            if usable(candidate):
                return candidate
    return None


def _check_rpc_error(payload: dict[str, Any]) -> None:
    if "error" not in payload:
        return
    error = payload["error"]
    code = error.get("code") if isinstance(error, dict) else None
    if code == -32000:
        raise GrokError("Grok CLI 尚未登录或登录已失效，请执行 grok login 后重试")
    if code == -32601:
        raise GrokError("当前 Grok CLI 不支持用量查询，请检查 CLI 版本")
    # 不透传服务端 message/data 或 stderr，避免认证信息进入日志、Web 和通知。
    if code == -32603:
        raise GrokError("Grok 用量查询内部或上游请求失败，请检查网络后重试（-32603）")
    raise GrokError("Grok 用量查询失败，CLI 返回异常响应")


def _timestamp(value: Any) -> Optional[float]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        # 没有时区时不按当前机器时区猜测服务端时间。
        if parsed.tzinfo is None:
            return None
        result = parsed.timestamp()
        return result if math.isfinite(result) else None
    except (ValueError, OverflowError, OSError):
        return None


def parse_grok_billing(payload: dict[str, Any], *,
                       now: Optional[float] = None) -> QuotaSnapshot:
    """解析用户实测的 result.config 结构，也接受直接传入 result。"""
    if not isinstance(payload, dict):
        raise GrokError("Grok 用量响应格式异常")
    _check_rpc_error(payload)
    data = payload.get("result", payload)
    if not isinstance(data, dict):
        raise GrokError("Grok 用量响应缺少 result 对象")
    _check_rpc_error(data)
    config = data.get("config")
    if not isinstance(config, dict):
        raise GrokError("Grok 用量响应缺少 config 对象")
    used = config.get("creditUsagePercent")
    if (isinstance(used, bool) or not isinstance(used, (int, float))
            or not 0 <= used <= 100 or not math.isfinite(used)):
        raise GrokError("Grok 用量百分比缺失或无效，暂时无法读取额度")

    period = config.get("currentPeriod")
    period = period if isinstance(period, dict) else {}
    start, end = _timestamp(period.get("start")), _timestamp(period.get("end"))
    billing_start = _timestamp(config.get("billingPeriodStart"))
    billing_end = _timestamp(config.get("billingPeriodEnd"))
    minutes = None
    pairs = ((start, end), (billing_start, billing_end))
    for left, right in pairs:
        if left is not None and right is not None and right > left:
            duration = round((right - left) / 60)
            if duration > 0:
                minutes = duration
                break
    if (minutes is None and not any(a is not None and b is not None for a, b in pairs)
            and period.get("type") == "USAGE_PERIOD_TYPE_WEEKLY"):
        minutes = 10080
    plan = data.get("subscription_tier")
    plan = plan.strip() if isinstance(plan, str) and plan.strip() else None
    window = QuotaWindow(
        used_percent=float(used), window_minutes=minutes,
        reset_at=end if end is not None else billing_end,
    )
    return QuotaSnapshot(
        fetched_at=time.time() if now is None else now,
        provider="grok", plan_type=plan,
        limits=[RateLimit(limit_id="grok", plan_type=plan, primary=window)],
    )


class GrokProvider:
    name = "grok"
    display_name = "Grok"
    color = "#94a3b8"
    aliases = ("grokbot",)
    show_primary_bucket = False
    command_examples = ("grok on/off", "grokbot on/off")

    def __init__(self, *, timeout: float = 15.0):
        self._timeout = timeout

    def fetch(self) -> QuotaSnapshot:
        grok_bin = find_grok_bin()
        if grok_bin is None:
            raise GrokError("未找到 Grok CLI，请安装后执行 grok login，或设置 GROK_BIN")
        options: dict[str, Any] = {}
        if proc.IS_WINDOWS:
            options["creationflags"] = (
                proc._CREATE_NEW_PROCESS_GROUP | proc._CREATE_NO_WINDOW
            )
        else:
            options["start_new_session"] = True
        try:
            child = proc.popen_external(
                proc.wrap_cmd_shim([grok_bin, "agent", "stdio"]),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, **options,
            )
        except OSError:
            raise GrokError("无法启动 Grok CLI，请检查安装路径和执行权限") from None

        messages: queue.Queue = queue.Queue(maxsize=32)
        stopped = threading.Event()

        def deliver(value: Any) -> None:
            while not stopped.is_set():
                try:
                    messages.put(value, timeout=0.1)
                    return
                except queue.Full:
                    continue

        def read_stdout() -> None:
            try:
                while not stopped.is_set():
                    line = child.stdout.readline(1024 * 1024 + 1)
                    if not line:
                        break
                    if len(line) > 1024 * 1024:
                        deliver(GrokError("Grok CLI 响应过大"))
                        return
                    try:
                        response = json.loads(line)
                    except (ValueError, UnicodeError):
                        deliver(GrokError("Grok CLI 返回无效 JSON 响应"))
                        return
                    deliver(response)
            except (OSError, ValueError):
                deliver(GrokError("Grok CLI 输出读取失败"))
            finally:
                deliver(None)

        reader = threading.Thread(target=read_stdout, daemon=True, name="grok-billing-reader")
        deadline = time.monotonic() + self._timeout

        def request(method: str, params: dict[str, Any], request_id: int) -> dict[str, Any]:
            wire = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
            child.stdin.write((json.dumps(wire) + "\n").encode("utf-8"))
            child.stdin.flush()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise GrokError("Grok 用量查询超时，请检查 CLI 登录状态和网络")
                try:
                    response = messages.get(timeout=remaining)
                except queue.Empty:
                    raise GrokError("Grok 用量查询超时，请检查 CLI 登录状态和网络") from None
                if response is None:
                    raise GrokError("Grok CLI 提前退出，未返回用量数据")
                if isinstance(response, GrokError):
                    raise response
                if not isinstance(response, dict):
                    raise GrokError("Grok CLI 返回无效 RPC 响应")
                if response.get("id") != request_id:
                    continue  # 通知和不相关响应不影响当前请求。
                _check_rpc_error(response)
                if not isinstance(response.get("result"), dict):
                    raise GrokError("Grok CLI 响应缺少 result 对象")
                return response

        try:
            reader.start()
            request("initialize", {"protocolVersion": "1", "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False,
            }}, 1)
            return parse_grok_billing(request("_x.ai/billing", {}, 2))
        except OSError:
            raise GrokError("Grok CLI 通信失败，请检查 CLI 状态后重试") from None
        finally:
            stopped.set()
            try:
                proc.kill_tree(child, timeout=2.0)
                try:
                    child.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    pass
            finally:
                if reader.ident is not None:
                    reader.join(timeout=1.0)
                for stream in (child.stdin, child.stdout, child.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass  # CLI 提前退出时 stdin 关闭可能再次触发 BrokenPipe。

    def close(self) -> None:
        pass  # 每次 fetch 都在 finally 中释放本次子进程。
