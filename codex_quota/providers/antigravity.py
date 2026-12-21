"""读取当前账户运行中的 Antigravity 共享额度（Linux）。

本机 CSRF 凭据仅在内存缓存，不复制 Google 登录凭据。
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import shutil
import ssl
import sys
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Iterator

from ..app_server import QuotaSnapshot, QuotaWindow, RateLimit


class AntigravityError(Exception):
    pass


def is_installed() -> bool:
    """首次登录前可能尚无用户目录，桌面自启也可能缺少 ~/.local/bin。"""
    return (Path("~/.gemini/antigravity").expanduser().is_dir()
            or shutil.which("antigravity") is not None
            or os.access(os.path.expanduser("~/.local/bin/antigravity"), os.X_OK))


def parse_status(payload: dict[str, Any]) -> QuotaSnapshot:
    """解析服务端共享额度，不使用逐模型投影值。"""
    groups = (payload.get("response") or {}).get("groups") or []
    limits: list[RateLimit] = []
    for group in groups:
        windows: dict[str, QuotaWindow] = {}
        group_id = None
        for bucket in group.get("buckets") or []:
            period = bucket.get("window")
            if period not in ("weekly", "5h"):
                continue
            bucket_id = bucket.get("bucketId", "")
            candidate = bucket_id.removesuffix("-weekly").removesuffix("-5h")
            if group_id is not None and candidate != group_id:
                raise AntigravityError("Antigravity 共享额度分组结构发生变化")
            group_id = candidate
            fraction = bucket.get("remainingFraction")
            if (not isinstance(fraction, (int, float)) or isinstance(fraction, bool)
                    or not math.isfinite(fraction) or not 0 <= fraction <= 1):
                raise AntigravityError("Antigravity 共享额度缺少有效剩余比例")
            reset = None
            try:
                reset = datetime.fromisoformat(bucket["resetTime"].replace("Z", "+00:00")).timestamp()
            except (KeyError, ValueError, TypeError, AttributeError):
                pass
            windows[period] = QuotaWindow(
                used_percent=(1 - fraction) * 100,
                window_minutes=10080 if period == "weekly" else 300, reset_at=reset)
        if not windows:
            continue
        if set(windows) != {"weekly", "5h"} or not group_id:
            raise AntigravityError("Antigravity 未返回完整的周额度和5小时额度")
        name = {"gemini": "Gemini", "3p": "Claude / GPT"}.get(
            group_id, group.get("displayName") or group_id)
        limits.append(RateLimit(limit_id=group_id, limit_name=name,
                                primary=windows["weekly"], secondary=windows["5h"]))
    if not limits:
        raise AntigravityError("Antigravity 未返回共享额度，请确认已登录并使用支持额度摘要的版本")
    limits.sort(key=lambda limit: (limit.limit_id != "gemini", limit.limit_id))
    return QuotaSnapshot(fetched_at=time.time(), provider="antigravity",
                         plan_type=None, limits=limits)


def _csrf_token(proc: Path, args: list[str]) -> str | None:
    """兼容旧版启动参数与 2.38 的进程环境；令牌仅在内存使用。"""
    for index, arg in enumerate(args):
        if arg == "--csrf_token" and index + 1 < len(args) and args[index + 1]:
            return args[index + 1]
        if arg.startswith("--csrf_token=") and arg.partition("=")[2]:
            return arg.partition("=")[2]
    try:
        for entry in (proc / "environ").read_bytes().split(b"\0"):
            key, _, value = entry.partition(b"=")
            if key == b"ANTIGRAVITY_SERVER_CSRF_TOKEN" and value:
                return value.decode("utf-8")
    except (OSError, UnicodeError):
        pass
    return None


def discover() -> Iterator[tuple[int, str]]:
    """只发现当前账户 Antigravity 进程持有的回环监听端口。"""
    if not sys.platform.startswith("linux"):
        raise AntigravityError("Antigravity 本机额度查询目前仅支持 Linux")
    sockets = None
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            exe = (proc / "exe").resolve()
            if exe.name != "language_server" or "antigravity" not in str(exe).lower():
                continue
            args = (proc / "cmdline").read_bytes().decode().split("\0")
            token = _csrf_token(proc, args)
            if token is None:
                continue
            if sockets is None:
                try:
                    sockets = subprocess.run(
                        ["ss", "-ltnp"], capture_output=True, text=True, timeout=3, check=True,
                    ).stdout
                except (OSError, subprocess.SubprocessError):
                    raise AntigravityError("无法发现 Antigravity 本机端口（需要 Linux ss 命令）") from None
            for line in sockets.splitlines():
                if re.search(r"pid=" + proc.name + r",", line):
                    match = re.search(r"127\.0\.0\.1:(\d+)", line)
                    if match:
                        yield int(match.group(1)), token
        except (OSError, ValueError, IndexError):
            continue


class AntigravityProvider:
    name = "antigravity"
    display_name = "Antigravity"
    show_primary_bucket = True
    compact_all_buckets = True
    poll_interval_ms = 5_000
    aliases = ("ag",)
    command_groups = (("gemini", "gemini"), ("claude", "3p"), ("gpt", "3p"))
    bare_command_groups = ("gemini",)
    command_examples = ("ag on/off", "gemini本周 on", "gemini5 off",
                        "agclaude本周 on", "agclaude5 off")

    def __init__(self) -> None:
        self._endpoint: tuple[int, str] | None = None
        self.waiting_for_login = False

    def _fetch_endpoint(self, endpoint: tuple[int, str]) -> QuotaSnapshot:
        # 仅本机自签名 HTTPS 关闭证书校验，不通过代理发送本机令牌。
        port, token = endpoint
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=context),
        )
        req = urllib.request.Request(
            f"https://127.0.0.1:{port}/exa.language_server_pb."
            "LanguageServerService/RetrieveUserQuotaSummary",
            # 本机服务默认返回缓存；forceRefresh 是其正式请求字段。
            data=b'{"request":{},"forceRefresh":true}',
            headers={"Content-Type": "application/json",
                     "X-Codeium-Csrf-Token": token},
        )
        with opener.open(req, timeout=3) as response:
            return parse_status(json.load(response))

    def fetch(self) -> QuotaSnapshot:
        # 缓存成功端点；服务重启/凭据轮换后重新发现，不缓存查询结果。
        self.waiting_for_login = False
        failed = self._endpoint
        if failed is not None:
            try:
                return self._fetch_endpoint(failed)
            except (OSError, ValueError, AntigravityError) as exc:
                self.waiting_for_login = isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403)
                self._endpoint = None
        found = False
        for endpoint in discover():
            found = True
            if endpoint == failed:
                continue
            try:
                snapshot = self._fetch_endpoint(endpoint)
                self.waiting_for_login = False
                self._endpoint = endpoint
                return snapshot
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    self.waiting_for_login = True
            except (OSError, ValueError, AntigravityError):
                continue
        if not found:
            self.waiting_for_login = True
            raise AntigravityError("等待 Antigravity 启动并登录，将自动重试")
        raise AntigravityError("暂时无法读取 Antigravity 额度，登录后将自动重试")

    def close(self) -> None:
        self._endpoint = None
