"""手机页重置提示：候选池、转义与定位。"""
from __future__ import annotations

import re
import shutil
import subprocess

import pytest

from codex_quota.web import render_page


@pytest.mark.skipif(not shutil.which("node"), reason="需要 Node 验证页面交互")
def test_quota_insight():
    script = re.search(r"<script>(.*?)</script>", render_page("unused"), re.S).group(1)
    harness = r"""
const assert = require('assert');
const link = {focus(){document.activeElement=link}}, alt={}, card={}, marks = new Set();
let focused = false, scrolled = false, timer;
const row = {focus(){focused=true},scrollIntoView(){scrolled=true},
    classList:{add:x=>marks.add(x), remove:x=>marks.delete(x)}};
const altRow = {...row, focus(){document.activeElement=altRow}};
global.document = {hidden:true, getElementById:id=>({next:card, 'next-main':link, 'next-other':alt,
    'quota-0-0':row, 'quota-0-1':altRow})[id]};
global.setInterval=()=>{};
global.setTimeout=fn=>{timer=fn};
"""
    cases = r"""
const future = Date.now()/1000 + 3600;
const first = {bucket:'A',label:'5h',remaining:0,reset_at:future};
const other = {bucket:'B<img>',label:'5h',remaining:32.5};
const weekly = {bucket:'B<img>',label:'week',remaining:43};
const p = {display_name:'Foo', windows:[first,other,weekly]};
renderNext([p]);
assert.equal(link.href,'#quota-0-0');
assert.equal(card.className,'exhausted');
assert.equal(alt.href,'#quota-0-1');
assert(!alt.hidden);
alt.onclick({preventDefault(){}});
assert(document.activeElement===altRow && marks.has('highlight'));
timer();
assert(!marks.has('highlight'));
assert(alt.innerHTML.includes('B&lt;img&gt;'));
assert(alt.innerHTML.includes(esc(pctText(other.remaining))));
assert(!alt.innerHTML.includes('<img>'));
link.onclick({preventDefault(){}});
assert(focused && scrolled && marks.has('highlight'));
timer();
assert(!marks.has('highlight'));
document.activeElement=alt;
renderNext([p]);
assert(document.activeElement===alt);
for (const bad of [0,null,NaN,-1,101]) {
    weekly.remaining = bad;
    renderNext([p]);
    assert(alt.hidden);
}
assert(document.activeElement===link);
weekly.remaining=43;
other.label='day';
renderNext([p]);
assert(alt.hidden);
first.remaining=65;
renderNext([p]);
assert.equal(card.className,'');
assert(alt.hidden);
p.stale=true;
renderNext([p]);
assert(card.hidden);
"""
    subprocess.run(["node", "-"], input=harness + script + cases, text=True, encoding="utf-8", check=True)
