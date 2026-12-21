"""轻量设置持久化（路径由 sysdirs.config_dir() 按平台分发）。

仅存 UI 偏好（透明度、紧凑模式、窗口位置），损坏时回退默认值。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from copy import deepcopy
from typing import Any, Optional

from .sysdirs import config_dir


def default_settings_path() -> str:
    return os.path.join(config_dir(), "settings.json")


DEFAULTS: dict[str, Any] = {
    "hud_theme": "mint",
    "language": None,      # 未选择时按系统环境显示
    "opacity": 1.0,        # 窗口透明度 0.3–1.0
    "compact": False,      # 紧凑模式：只显示主限额行
    "all_workspaces": False,  # 在所有工作区显示；仍允许手动隐藏
    "pos": None,           # 窗口位置记忆 [x, y]
    "web_enabled": False,   # 手机访问（局域网 Web 服务）
    "web_port": 8642,      # Web 服务起始端口（冲突自动递增）
    "web_token": None,     # URL 鉴权 token，首次运行生成后持久化
    "tunnel_enabled": False,  # cloudflared 公网隧道（任意网络可访问）
    "notify_enabled": False,  # 额度重置回 100% 时推送手机通知（ntfy）
    "ntfy_server": "https://ntfy.sh",
    "reset_channels": {},  # 可选飞书机器人与 Server酱，仅接收重置提醒
    "ntfy_topic": None,      # ntfy 订阅主题，首次运行生成后持久化（主题即凭证）
    "wizard_done": False,    # 首启向导是否已完成
    "codex_setup_snoozed": False,  # 客户选择暂不使用 Codex，不再强制弹向导
    "color_warn_threshold": 30,  # 黄线：剩余量 ≤ 此百分比显示黄色
    "color_crit_threshold": 10,  # 红线：剩余量 ≤ 此百分比显示红色
    "tray_color_excludes": [],   # 不参与托盘取色的额度桶 ["provider:桶名", ...]
    "notify_excludes": [],       # 不发送重置推送的额度桶 ["provider:桶名", ...]
    "hud_hidden": [],            # 悬浮窗不显示的额度项 ["provider:桶:窗口", ...]
}


class Settings:
    def __init__(self, path: Optional[str] = None) -> None:
        self._lock = threading.RLock()
        self._path = path or default_settings_path()
        self._data: dict[str, Any] = deepcopy(DEFAULTS)
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                # 已完成向导的老配置，缺失字段沿用旧默认；显式值始终优先。
                if raw.get("wizard_done") is True:
                    for key in ("web_enabled", "tunnel_enabled", "notify_enabled"):
                        self._data[key] = True
                for key in DEFAULTS:
                    if key in raw:
                        self._data[key] = raw[key]
        except (OSError, ValueError):
            pass  # 文件不存在或损坏 → 默认值

    def get(self, key: str) -> Any:
        with self._lock:
            return deepcopy(self._data.get(key, DEFAULTS.get(key)))

    def set(self, key: str, value: Any) -> bool:
        with self._lock:
            previous = self._data.get(key)
            self._data[key] = deepcopy(value)
            if not self._save():
                self._data[key] = previous
                return False
            return True

    def _save(self) -> bool:
        with self._lock:
            try:
                os.makedirs(os.path.dirname(self._path), exist_ok=True)
                fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self._path), suffix=".tmp")
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(self._data, f)
                os.replace(tmp, self._path)
                return True
            except OSError:
                return False
