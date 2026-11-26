"""Read quota from the current user's running Antigravity on Linux.

The local CSRF credential stays in memory; no Google credentials are copied.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import ssl
import subprocess
import time
import urllib.request
from datetime import datetime

from ..app_server import QuotaSnapshot, QuotaWindow, RateLimit


class AntigravityError(Exception):
    pass


def parse_status(payload):
    """Parse the server's shared pools, not individual model quota projections."""
    groups = (payload.get('response') or {}).get('groups') or []
    limits = []
    for group in groups:
        windows = {}
        group_id = None
        for bucket in group.get('buckets') or []:
            period = bucket.get('window')
            if period not in ('weekly', '5h'):
                continue
            bucket_id = bucket.get('bucketId', '')
            candidate = bucket_id.removesuffix('-weekly').removesuffix('-5h')
            if group_id is not None and candidate != group_id:
                raise AntigravityError('Antigravity 共享额度分组结构发生变化')
            group_id = candidate
            fraction = bucket.get('remainingFraction')
            if not isinstance(fraction, (int, float)) or isinstance(fraction, bool) or not math.isfinite(fraction) or not 0 <= fraction <= 1:
                raise AntigravityError('Antigravity 共享额度缺少有效剩余比例')
            reset = None
            try:
                reset = datetime.fromisoformat(bucket['resetTime'].replace('Z', '+00:00')).timestamp()
            except (KeyError, ValueError, TypeError, AttributeError):
                pass
            windows[period] = QuotaWindow(used_percent=(1-fraction)*100,
                window_minutes=10080 if period == 'weekly' else 300, reset_at=reset)
        if not windows:
            continue
        if set(windows) != {'weekly', '5h'} or not group_id:
            raise AntigravityError('Antigravity 未返回完整的周额度和5小时额度')
        name = {'gemini': 'Gemini', '3p': 'Claude / GPT'}.get(group_id, group.get('displayName') or group_id)
        limits.append(RateLimit(limit_id=group_id, limit_name=name,
                                primary=windows['weekly'], secondary=windows['5h']))
    if not limits:
        raise AntigravityError('Antigravity 未返回共享额度，请确认已登录并使用支持额度摘要的版本')
    limits.sort(key=lambda limit: (limit.limit_id != 'gemini', limit.limit_id))
    return QuotaSnapshot(fetched_at=time.time(), provider='antigravity',
                         plan_type=None, limits=limits)


def discover():
    """Only use loopback sockets owned by this user's Antigravity language server."""
    try:
        sockets = subprocess.run(['ss', '-ltnp'], capture_output=True, text=True, timeout=3, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        raise AntigravityError('无法发现 Antigravity 本机端口（需要 Linux ss 命令）') from None
    for proc in Path('/proc').iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            exe = (proc/'exe').resolve()
            if exe.name != 'language_server' or 'antigravity' not in str(exe).lower():
                continue
            args = (proc/'cmdline').read_bytes().decode().split('\0')
            token = args[args.index('--csrf_token')+1]
            for line in sockets.splitlines():
                if re.search(r'pid='+proc.name+r',', line):
                    match = re.search(r'127\.0\.0\.1:(\d+)', line)
                    if match:
                        yield int(match.group(1)), token
        except (OSError, ValueError, IndexError):
            continue


class AntigravityProvider:
    name = 'antigravity'
    display_name = 'Antigravity'

    def fetch(self):
        # The app uses a self-signed loopback certificate. Disable verification only
        # for these discovered localhost endpoints and never forward through proxies.
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=context))
        for port, token in discover():
            req = urllib.request.Request(
                f'https://127.0.0.1:{port}/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary',
                data=b'{"request":{}}', headers={'Content-Type':'application/json', 'X-Codeium-Csrf-Token':token})
            try:
                with opener.open(req, timeout=3) as response:
                    payload = json.load(response)
                return parse_status(payload)
            except (OSError, ValueError):
                continue
        raise AntigravityError('无法读取 Antigravity 额度，请保持本账户 Antigravity 已启动并登录')

    def close(self):
        pass
