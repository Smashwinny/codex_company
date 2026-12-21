"""仅转发额度重置，不转发 ntfy 的命令回复和私有访问链接。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import urllib.parse
import urllib.request

from .net import https_context
from .notify import NtfyNotifier
from .scan_channels import FIELDS, send_direct, valid_binding
from .sysdirs import cache_dir

PATTERNS = {
    "feishu": r"https://open\.feishu\.cn/open-apis/bot/v2/hook/[a-zA-Z0-9_-]+",
    "serverchan": r"SCT[A-Za-z0-9_-]+",
}


def valid_channel(channel: str, value: str | dict) -> bool:
    if channel in FIELDS:
        return valid_binding(channel, value)
    return channel in PATTERNS and isinstance(value, str) and bool(re.fullmatch(PATTERNS[channel], value))


def send_reset(channel: str, value: str | dict, title: str, body: str, timeout: float = 8, *, png: bytes | None = None) -> bool:
    if not valid_channel(channel, value):
        return False
    if channel in FIELDS:
        try:
            return send_direct(channel, value, body, timeout, png=png, fallback=True)
        except Exception as exc:
            logging.getLogger("codex_quota.notify").warning("%s 推送异常 %s", channel, type(exc).__name__)
            return False
    if channel == "feishu":
        data = json.dumps({"msg_type": "text", "content": {"text": body}}, ensure_ascii=False)
        req = urllib.request.Request(value, data.encode(), {"Content-Type": "application/json"})
    else:
        data = urllib.parse.urlencode({"title": f"{title} · 额度提醒", "desp": body})
        req = urllib.request.Request(f"https://sctapi.ftqq.com/{value}.send", data.encode())
    log = logging.getLogger("codex_quota.notify")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=https_context()) as response:
            result = json.loads(response.read(65536))
            code = result.get("code")
            if response.status == 200 and type(code) is int and code == 0:
                return True
            log.warning("%s 推送未被接受 code=%s", channel, code if type(code) is int else "?")
    except Exception as exc:
        # 异常文本可能含有完整机器人地址。
        log.warning("%s 推送异常 %s", channel, type(exc).__name__)
    return False


class ResetChannel(NtfyNotifier):
    """沿用持久队列。不同接收人隔离，避免把原来的待发消息发到新群。"""

    def __init__(self, channel: str, value: str | dict):
        self.channel = channel
        self.use_images = False
        self._value = value
        identity = json.dumps(value, sort_keys=True) if isinstance(value, dict) else value
        fingerprint = hashlib.sha256(identity.encode()).hexdigest()[:16]
        path = os.path.join(cache_dir(), f"notify-{channel}-{fingerprint}.json")
        super().__init__(topic=channel, outbox_path=path)

    def publish(self, title: str, body: str, **kwargs) -> bool:
        if self.use_images and kwargs.get("png"):
            return send_reset(self.channel, self._value, title, body, self.timeout, png=kwargs["png"])
        return send_reset(self.channel, self._value, title, body, self.timeout)


def configure_channels(notifier: NtfyNotifier, config: dict) -> None:
    active = {c.channel: c for c in notifier.channels}
    targets = []
    if not isinstance(config, dict):
        config = {}
    disabled = config.get("disabled", [])
    if not isinstance(disabled, list):
        disabled = []
    notifier.set_reset_enabled("ntfy" not in disabled)
    for channel in (*PATTERNS, *FIELDS):
        if channel in disabled:
            continue
        value = config.get(channel)
        if not valid_channel(channel, value):
            continue
        if channel in active and active[channel]._value == value:
            targets.append(active.pop(channel))
        else:
            targets.append(ResetChannel(channel, value))
    images = config.get("images")
    for target in targets:
        target.use_images = target.channel in FIELDS and isinstance(images, list) and target.channel in images
    notifier.channels = tuple(targets)
    for retired in active.values():
        retired.stop()
