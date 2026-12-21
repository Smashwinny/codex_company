"""手机与桌面不能把少量剩余或接近满额误报为端点。"""
from __future__ import annotations

import json
import re
import shutil
import subprocess

from codex_quota.app_server import QuotaWindow
from codex_quota.web import render_page


def test_remaining_text_boundaries():
    values = [None, 0, 0.4, 1, 2.5, 99, 99.6, 100]
    expected = ["?", "剩 0%", "剩 <1%", "剩 1%", "剩 3%", "剩 99%", "剩 >99%", "剩 100%"]
    assert [QuotaWindow(None if n is None else 100 - n).remaining_text for n in values] == expected
    if shutil.which("node"):
        script = re.search(r"<script>(.*?)</script>", render_page("unused"), re.S).group(1)
        js = "global.document={hidden:true}; global.setInterval=()=>{};\n" + script
        js += "\nconsole.log(JSON.stringify(" + json.dumps(values) + ".map(pctText)));"
        result = subprocess.run(["node", "-e", js], check=True, capture_output=True, encoding="utf-8")
        assert json.loads(result.stdout) == expected
