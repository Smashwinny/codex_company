"""codex-quota: 跨平台多 provider 额度监控。

默认启动悬浮窗（HUD）；`--cli` 进入 CLI 模式。
"""

from __future__ import annotations

import os
import sys


def _start_tunnel_guarded(tunnel, stopping, gate):
    """与退出置位原子互斥：stopping 生效后不得再 spawn cloudflared。"""
    with gate:
        if stopping.is_set():
            return None
        return tunnel.start()


def _quiesce_tunnel_restart(watchdog, stopping, gate, thread,
                            join_timeout: float = 12.0) -> None:
    """关闭重连入口并有界等待在途 worker；调用者随后才能 stop tunnel/删 pidfile。

    stopping 先无锁置位（Event.set 原子，立即阻断新的重连——gate 只在
    worker 侧保证"检查+spawn"的原子性，置信号方不需要它）。join 必须有界：
    在途 tunnel.start() 最长 startup_timeout(30s)+kill_tree(3s)，无界 join
    会把退出挂住 33s，用户强杀反而绕过 finally 清理。超时放行后若 worker
    后来仍 spawn 了 cloudflared，由 children.pid 在下次启动时兜底回收。
    """
    import logging

    if watchdog is not None:
        watchdog.stop()
    if stopping is not None:
        stopping.set()
    if thread is not None and thread.is_alive():
        thread.join(timeout=join_timeout)
        if thread.is_alive():
            logging.getLogger("codex_quota").warning(
                "隧道重连线程 %ss 内未结束，退出清理继续（残留由 pidfile 兜底）",
                join_timeout)


def _ensure_console_streams() -> None:
    """pythonw.exe / 冻结 windowed 下 sys.stdout/sys.stderr 都是 None——不先
    接到日志文件，任何 print(..., file=sys.stderr)/logging（含 --cli 的
    argparse --help）都 AttributeError，且无控制台无日志，静默崩溃。"""
    if sys.stderr is None:
        from .sysdirs import cache_dir, log_path

        os.makedirs(cache_dir(), exist_ok=True)
        sys.stdout = sys.stderr = open(log_path(), "a", encoding="utf-8",
                                       buffering=1)


def main() -> int:
    _ensure_console_streams()  # 必须在 --cli 分支之前：argparse 也写 stdout
    args = sys.argv[1:]
    if "--cli" in args:
        args.remove("--cli")
        from .cli import run_cli

        return run_cli(args)
    return _run_hud(args)


def _run_hud(args: list[str]) -> int:
    try:
        from PyQt6.QtWidgets import QApplication, QSystemTrayIcon
    except ImportError:
        print(
            "悬浮窗模式需要 PyQt6：pip install PyQt6\n"
            "或使用 CLI 模式：python -m codex_quota --cli",
            file=sys.stderr,
        )
        return 69  # EX_UNAVAILABLE

    import logging

    from PyQt6.QtCore import QTimer

    # 日志进 stderr → 启动器重定向（POSIX）或上面的守卫（pythonw）写 hud.log
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%m-%d %H:%M:%S",
    )

    from .providers import default_providers
    from .ui import FloatingHud

    # 日志自解释：版本/形态/codex 定位结果——远程排障靠 hud.log 一次定位
    _log0 = logging.getLogger("codex_quota")
    from . import __version__

    _log0.info("codex-quota v%s 启动（frozen=%s, exe=%s）", __version__,
               getattr(sys, "frozen", False), sys.executable)
    try:
        from .app_server import find_codex_bin

        _log0.info("codex CLI: %s", find_codex_bin())
    except Exception as exc:
        _log0.warning("codex CLI 定位失败: %s", exc)

    app = QApplication([sys.argv[0], *args])
    app.setApplicationName("codex-quota")

    # 单实例必须最先判定（QApplication 之后、其余一切之前）：
    # 第二实例通知已有实例 raise 窗口后立即退出——否则它会先跑 janitor
    # 把第一实例正在运行的 cloudflared/kimi-web 当"孤儿"杀掉，还会
    # 重复占端口、起第二条隧道
    from .single_instance import SingleInstance

    single = SingleInstance()
    if not single.try_acquire():
        return 0

    # 记录主进程 PID（.cmd 启动器/未来 exe 的存活探测用）；过了单实例判定
    # 才写，第二实例不覆盖第一实例的 app.pid
    from .sysdirs import cache_dir

    app_pid_path = os.path.join(cache_dir(), "app.pid")
    try:
        os.makedirs(cache_dir(), exist_ok=True)
        with open(app_pid_path, "w") as f:
            f.write(str(os.getpid()))
    except OSError:
        app_pid_path = ""  # 写不进就不提供该能力

    # 清扫上轮异常退出遗留的子进程（kill -9/断电场景兜底）。
    # 过了单实例判定才来清扫：此刻必然没有其他存活的实例
    from .janitor import cleanup_orphans

    swept = cleanup_orphans()
    if swept:
        logging.getLogger("codex_quota").info("清理上轮遗留进程 %d 个", swept)

    hud = FloatingHud(default_providers())
    hud.restore_position()
    settings = hud._settings
    single.set_raise_callback(hud.show_and_activate)

    # 告警阈值（黄线/红线）：settings.json 或托盘菜单"告警阈值"可调
    from .ui.widgets import set_thresholds

    try:
        set_thresholds(float(settings.get("color_warn_threshold")),
                       float(settings.get("color_crit_threshold")))
    except (TypeError, ValueError) as exc:
        logging.getLogger("codex_quota").warning("阈值配置无效，用默认值: %s", exc)

    # 首启向导：环境检测 + 修复引导（先于 web/隧道/通知初始化，勾选结果即生效）
    from .doctor import run_checks
    from .ui.wizard import SetupWizardDialog, should_show_wizard

    # 关键依赖缺失时继续提供修复入口；若客户明确选择
    # “暂不配置 Codex”，则持久尊重该选择，不阻断其他 provider。
    checks = run_checks()
    if should_show_wizard(settings, checks):
        SetupWizardDialog(settings, parent=hud).exec()

    # 手机访问：局域网 Web 服务（token 在 URL 里鉴权）+ 可选公网隧道
    web_server = None
    tunnel = None
    tunnel_watchdog = None
    tunnel_restart_stop = None
    tunnel_restart_gate = None
    tunnel_restart_thread = None
    if settings.get("web_enabled"):
        from .web import WebServer, generate_token

        token = settings.get("web_token")
        if not token:
            token = generate_token()
            settings.set("web_token", token)
        web_server = WebServer(hud._current_views,
                               port=int(settings.get("web_port")), token=token,
                               get_thresholds=lambda: {
                                   "warn": settings.get("color_warn_threshold"),
                                   "crit": settings.get("color_crit_threshold"),
                               })
        try:
            web_server.start()
            hud.web_url = web_server.url
            print(f"手机访问(局域网): {hud.web_url}", file=sys.stderr)
        except OSError as exc:
            print(f"Web 服务启动失败（不影响悬浮窗）: {exc}", file=sys.stderr)
            web_server = None

        # 公网隧道：任意网络（4G/外出）可访问；cloudflared 缺失时仅局域网
        if web_server is not None and settings.get("tunnel_enabled"):
            from .tunnel import Tunnel, TunnelError

            tunnel = Tunnel(web_server.port)
            try:
                public_base = tunnel.start()
                hud.public_url = f"{public_base}/t/{token}/"
                print(f"手机访问(公网): {hud.public_url}", file=sys.stderr)
            except TunnelError as exc:
                print(f"公网隧道不可用（仅局域网访问）: {exc}", file=sys.stderr)
                # 保留实例，让看门狗和手机指令可重试首次启动失败的隧道。

    # 额度重置推送：ntfy 主题（主题即凭证，自动生成持久化）
    new_ntfy_topic = False
    if settings.get("notify_enabled"):
        from .notify import NtfyNotifier
        from .reset_channels import configure_channels
        from .web import generate_token

        topic = settings.get("ntfy_topic")
        if not topic:
            topic = "codex-quota-" + generate_token()[:12]
            settings.set("ntfy_topic", topic)
            new_ntfy_topic = True
        channels = settings.get("reset_channels")
        disabled = channels.get("disabled") if isinstance(channels, dict) else None
        hud.notifier = NtfyNotifier(server=settings.get("ntfy_server"), topic=topic,
                                    reset_enabled=not (isinstance(disabled, list) and "ntfy" in disabled))
        configure_channels(hud.notifier, channels)

    # 启动即把访问地址推到 ntfy（隧道 URL 每次随机，不推就没法在手机上主动找到）；
    # 手机点通知直接打开网页。之后想再要地址可从托盘菜单"推送访问地址到手机"重发
    if hud.notifier is not None:
        url = hud.public_url or hud.web_url
        if url:
            hud.notifier.publish(
                "codex-quota",
                f"📱 手机访问地址（点通知直接打开）：\n{url}",
                tags="link", click=url)

    if QSystemTrayIcon.isSystemTrayAvailable():
        from .ui.tray import QuotaTray

        # 有托盘：关窗只是隐藏，从托盘菜单退出
        app.setQuitOnLastWindowClosed(False)
        tray = QuotaTray(hud, app)
        tray.show()
    else:
        # GNOME 默认无托盘（需 AppIndicator 扩展）：关窗即退出
        print("提示：未检测到系统托盘，仅运行悬浮窗（关窗即退出）。", file=sys.stderr)

    hud.show_and_activate()

    # 首次生成 ntfy 主题时自动弹一次订阅指引：订阅关系刚建立，
    # 正是用户最需要"手机上要做什么"的时刻；之后从托盘菜单再开
    if new_ntfy_topic and hud.notifier is not None:
        from .ui.notify_dialog import NotifyGuideDialog

        NotifyGuideDialog(hud.notifier, parent=hud, first_run=True).exec()

    restart_url = None

    # 隧道看门狗：cloudflared 死亡 → 限流自动重连 → ntfy 推送新地址
    if tunnel is not None:
        import threading

        from .tunnel import RestartPolicy

        _policy = RestartPolicy()
        _log = logging.getLogger("codex_quota")
        _restart_busy = threading.Lock()
        tunnel_restart_stop = threading.Event()
        tunnel_restart_gate = threading.Lock()

        def _restart_tunnel(manual=False):
            try:
                if tunnel_restart_stop.is_set():
                    return
                _log.warning("尝试%s重连 cloudflared", "手机手动" if manual else "自动")
                hud.public_url = None
                try:
                    base = _start_tunnel_guarded(
                        tunnel, tunnel_restart_stop, tunnel_restart_gate)
                except Exception as exc:
                    _log.warning("隧道重连失败: %s", exc)
                    if manual and hud.notifier is not None and not tunnel_restart_stop.is_set():
                        hud.notifier.publish("codex-quota", "公网隧道重连失败，请稍后发送 urlrestartcmd 重试。")
                    return
                if base is None or tunnel_restart_stop.is_set():
                    return
                hud.public_url = f"{base}/t/{token}/"
                print(f"手机访问(公网): {hud.public_url}", file=sys.stderr)
                if hud.notifier is not None:
                    hud.notifier.publish(
                        "codex-quota",
                        f"📱 手机访问新地址（隧道已重连）：\n{hud.public_url}",
                        tags="link", click=hud.public_url)
            finally:
                _restart_busy.release()

        def _request_restart(manual=False):
            nonlocal tunnel_restart_thread
            if tunnel_restart_stop.is_set():
                return "程序正在退出，无法重连"
            if not manual and tunnel.is_alive():
                return ""
            # 手机监听线程与 Qt 看门狗共用非阻塞锁，原子阻止重复启动。
            if not _restart_busy.acquire(blocking=False):
                return "隧道正在重连，请等待新地址通知"
            if not _policy.allow():
                _restart_busy.release()
                return "隧道重连过于频繁，请稍后重试（10 分钟内最多 5 次）"
            try:
                tunnel_restart_thread = threading.Thread(
                    target=_restart_tunnel, args=(manual,), daemon=True,
                    name="cloudflared-restart")
                tunnel_restart_thread.start()
            except Exception as exc:
                _restart_busy.release()
                _log.warning("隧道重连线程启动失败: %s", exc)
                return "无法启动重连任务，请稍后重试"
            return "已开始重建公网隧道，完成后会推送新地址；域名生效可能需要稍等片刻"

        restart_url = lambda: _request_restart(manual=True)

        tunnel_watchdog = QTimer()
        tunnel_watchdog.setInterval(30_000)
        tunnel_watchdog.timeout.connect(_request_restart)
        tunnel_watchdog.start()
        hud._tunnel_watchdog = tunnel_watchdog  # 防 GC

    # 手机反向触发：向 <主题>-cmd 发命令 → 回推结果（点通知直达网页）。
    # url=要地址；列表=看重置提醒开关；kimi5/spark 等关键词=切换对应提醒。
    # 地址类回调读取的是触发时刻的 hud.public_url，隧道重连后始终推最新值
    cmd_listener = None
    command_bridge = None
    if hud.notifier is not None:
        from .notify import NtfyCommandListener
        from .remote_cmd import handle_command
        from .ui.phone_commands import PhoneCommandBridge

        def _on_phone_command(msg: str):
            return handle_command(msg, hud._current_views(), settings,
                                         url=hud.public_url or hud.web_url,
                                         restart_url=restart_url)

        command_bridge = PhoneCommandBridge(_on_phone_command, hud.notifier.publish, parent=hud)
        cmd_topic = hud.notifier.topic + "-cmd"
        cmd_listener = NtfyCommandListener(hud.notifier.server, cmd_topic,
                                           command_bridge.received.emit)
        cmd_listener.start()

    # 优雅退出：SIGTERM/SIGINT → 正常退出事件循环，finally 回收子进程
    # （kimi web / cloudflared 都在独立进程组，主进程被杀不会连带，必须主动清理）
    import signal

    def _graceful_quit(signum, frame):
        logging.getLogger("codex_quota").info("收到信号 %s，正在退出", signum)
        QApplication.quit()

    for _sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(_sig, _graceful_quit)
        except (ValueError, OSError, AttributeError, RuntimeError):
            pass  # Windows 无 POSIX 信号语义，注册失败不致命
    # Python 信号处理器只在解释器执行字节码时运行，app.exec() 阻塞在 C++ 层；
    # 用空 QTimer 周期唤醒解释器，让挂起的信号处理器得以及时执行
    _sig_timer = QTimer()
    _sig_timer.start(500)
    _sig_timer.timeout.connect(lambda: None)
    try:
        return app.exec()
    finally:
        # 先原子关闭重连入口，再等待已在途的 start() 完成；这样后面的 stop()
        # 与 children.pid 删除之后，绝不会有后台线程重新 spawn cloudflared。
        if tunnel_restart_stop is not None:
            tunnel_restart_stop.set()
        if command_bridge is not None:
            command_bridge.close()
        if cmd_listener is not None:
            cmd_listener.stop()
        _quiesce_tunnel_restart(
            tunnel_watchdog, tunnel_restart_stop,
            tunnel_restart_gate, tunnel_restart_thread)
        if hud.notifier is not None:
            hud.notifier.close()
        if tunnel is not None:
            tunnel.stop()
        if web_server is not None:
            web_server.stop()
        hud.shutdown_providers()
        # 子进程已全部回收，清掉 pidfile——正常退出的实例不留"孤儿"记录，
        # 下次启动 sweep 只会命中真正被强杀遗留的进程
        try:
            os.remove(os.path.join(cache_dir(), "children.pid"))
        except OSError:
            pass
        if app_pid_path:
            try:
                os.remove(app_pid_path)
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
