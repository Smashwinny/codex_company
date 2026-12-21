"""Provider 协议与注册。

一个 Provider 是一个用量数据源（Codex、Kimi……）。
QuotaSnapshot.provider 标识来源，HUD 按 provider 分区渲染。

装配：default_providers() 读 providers.toml 应用开关，并挂载配置里的
预设 provider（如 deepseek）；CODEX_QUOTA_PROVIDERS 环境变量可最终过滤。
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, fields
from typing import Protocol, runtime_checkable

from ..app_server import QuotaSnapshot
from .config import load_providers_config


@dataclass(frozen=True)
class ProviderMetadata:
    """通用展示/命令能力；旧 provider 通过 metadata_for 自动获得默认值。"""

    color: str = "#8b949e"
    aliases: tuple[str, ...] = ()
    show_primary_bucket: bool = False
    compact_all_buckets: bool = False
    command_groups: tuple[tuple[str, str], ...] = ()
    bare_command_groups: tuple[str, ...] = ()
    command_examples: tuple[str, ...] = ()
    poll_interval_ms: int = 0  # > 0 时独立轮询，不等待其他 provider


def metadata_for(provider: object) -> ProviderMetadata:
    return ProviderMetadata(**{
        f.name: getattr(provider, f.name, f.default) for f in fields(ProviderMetadata)
    })


@runtime_checkable
class Provider(Protocol):
    name: str          # 机器标识："codex" / "kimi"
    display_name: str  # 展示名："Codex" / "Kimi"

    color: str = "#8b949e"
    aliases: tuple[str, ...] = ()
    show_primary_bucket: bool = False
    compact_all_buckets: bool = False
    command_groups: tuple[tuple[str, str], ...] = ()
    bare_command_groups: tuple[str, ...] = ()
    command_examples: tuple[str, ...] = ()
    poll_interval_ms: int = 0

    def fetch(self) -> QuotaSnapshot:
        """取一次用量快照。失败抛异常，由调度层兜底。"""
        ...

    def close(self) -> None:
        """释放资源（如 kimi web 保活进程）。应用退出时调用。"""
        ...


def default_providers(config_path: str | None = None) -> list[Provider]:
    from .claude_code import ClaudeCodeProvider, credentials_path
    from .codex import CodexProvider
    from .deepseek import DeepSeekProvider, read_dsh_api_key
    from .grok import GrokProvider, find_grok_bin
    from .kimi import KimiProvider, find_kimi_bin
    from .openrouter import OpenRouterProvider
    from .zai import ZaiProvider

    from .antigravity import AntigravityProvider, is_installed

    cfg = load_providers_config(config_path)

    def enabled(name: str) -> bool:
        return bool(cfg.get(name, {}).get("enabled", True))

    providers: list[Provider] = []
    if enabled("codex"):
        providers.append(CodexProvider())
    if (sys.platform.startswith("linux") and enabled("antigravity")
            and ("antigravity" in cfg or is_installed())):
        providers.append(AntigravityProvider())
    # 本地凭证存在则自动启用；配置显式声明也加载（无凭证时显示引导错误）
    if enabled("claude") and (credentials_path() is not None
                              or cfg.get("claude", {}).get("type") == "claude"):
        providers.append(ClaudeCodeProvider())
    if enabled("kimi") and (find_kimi_bin() is not None
                            or os.path.isdir(os.path.expanduser("~/.kimi-code/server/instances"))):
        providers.append(KimiProvider())
    if enabled("grok") and (find_grok_bin() is not None or "grok" in cfg):
        providers.append(GrokProvider())

    # 配置中的密钥型预设 provider
    for name, section in cfg.items():
        if not section.get("enabled", True):
            continue
        if section.get("type") == "deepseek":
            providers.append(DeepSeekProvider(
                api_key=section.get("api_key"),
                display_name=section.get("display_name") or "DeepSeek",
            ))
        elif section.get("type") == "openrouter":
            providers.append(OpenRouterProvider(
                api_key=section.get("api_key"),
                display_name=section.get("display_name") or "OpenRouter",
            ))
        elif section.get("type") == "zai":
            providers.append(ZaiProvider(
                api_key=section.get("api_key"),
                display_name=section.get("display_name") or "GLM (Z.ai)",
            ))
        elif section.get("type") == "manual":
            from .manual import ManualProvider

            # dsh 凭证可用时 DeepSeek 走自动查询，手动余额自动停用
            if read_dsh_api_key():
                continue
            providers.append(ManualProvider.from_section(section))

    # dsh（DeepSeek Harness）凭证自动启用：key 已在 ~/.dsh/.credentials.yaml，
    # 用户零输入；显式配置或禁用过 deepseek 节则不自动加
    if "deepseek" not in cfg and read_dsh_api_key():
        providers.append(DeepSeekProvider())

    filt = os.environ.get("CODEX_QUOTA_PROVIDERS")
    if filt:
        allow = {x.strip() for x in filt.split(",") if x.strip()}
        providers = [p for p in providers if p.name in allow]
    return providers
