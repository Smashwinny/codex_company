"""PyInstaller GUI entry point for the frozen Windows application."""

from __future__ import annotations

import os
import sys
import time

from codex_quota.__main__ import main


def smoke_ui() -> int:
    """构建时用离线样本核实冻结程序能生成二维码、额度图和微信上传数据。"""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PyQt6.QtWidgets import QApplication

    from codex_quota.app_server import QuotaSnapshot, QuotaWindow, RateLimit
    from codex_quota.scan_channels import _encrypt_image
    from codex_quota.state import ProviderView, ViewState
    from codex_quota.ui.quota_image import quota_png
    from codex_quota.ui.scan_dialog import qr_pixmap

    app = QApplication([])
    if qr_pixmap("https://example.org/qr").isNull():
        return 1
    limit = RateLimit("demo", primary=QuotaWindow(25, 300, time.time() + 900))
    snap = QuotaSnapshot(time.time(), "Demo", [limit], "demo")
    view = ProviderView("demo", "Demo", ViewState(snapshot=snap))
    png = quota_png([view], {"hud_theme": "iris"})
    key, encrypted = _encrypt_image(png)
    app.quit()
    return 0 if png.startswith(b"\x89PNG") and len(key) == 16 and len(encrypted) > len(png) else 1


if __name__ == "__main__":
    raise SystemExit(smoke_ui() if sys.argv[1:] == ["--smoke-ui"] else main())
