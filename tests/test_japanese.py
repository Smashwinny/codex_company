"""日语词典完整性、占位符、自动检测及手机语言切换。"""
from __future__ import annotations

from string import Formatter

from codex_quota import i18n, web


def test_japanese_placeholders_and_coverage():
    def fields(text):
        return sorted(k for _, k, _, _ in Formatter().parse(text) if k is not None)

    assert i18n._EN.keys() == i18n._JA.keys()
    for key, ja in i18n._JA.items():
        assert ja and fields(ja) == fields(key), key


def test_japanese_locale_detection_and_override(monkeypatch):
    monkeypatch.delenv("CODEX_QUOTA_LANG")
    monkeypatch.setenv("LC_ALL", "ja_JP.UTF-8")
    i18n.set_language(None)
    assert i18n.language() == "ja"
    assert i18n.tr("本周") == "今週"
    monkeypatch.setenv("CODEX_QUOTA_LANG", "en")
    i18n.set_language(None)
    assert i18n.language() == "en"


def test_phone_follows_current_language():
    for lang, label in [("ja", "最新データを同期"), ("zh", "同步最新数据"), ("en", "Sync data")]:
        i18n.set_language(lang)
        page = web.render_page("unused")
        assert f'<html lang="{lang}">' in page
        assert f'>{label}</button>' in page
        assert web.views_to_payload([])["language"] == lang


def test_open_phone_page_reloads_on_switch():
    import re
    import shutil
    import subprocess

    import pytest

    if not shutil.which("node"):
        pytest.skip("需要 Node 执行手机页面脚本")
    i18n.set_language("ja")
    script = re.search(r"<script>(.*?)</script>", web.render_page("unused"), re.S).group(1)
    harness = """
const assert = require("assert");
let reloads = 0;
global.document = {hidden:true, getElementById:()=>({}),
                   location:{pathname:"/t/test/", reload:()=>reloads++}};
global.fetch = async()=>({ok:true,json:async()=>({language:"en",providers:[]})});
global.setInterval = ()=>{};
"""
    checks = """
assert.strictEqual(pctText(45), "残り 45%");
assert(cd(Date.now()/1000+125).includes("2分後にリセット"));
document.hidden = false;
load().then(()=>assert.strictEqual(reloads, 1)).catch(()=>process.exitCode=1);
"""
    subprocess.run(["node", "-"], input=harness + script + checks, encoding="utf-8", check=True, timeout=10)
