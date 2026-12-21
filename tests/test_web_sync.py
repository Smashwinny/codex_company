"""在 Node 模拟手机断网、切后台及恢复，直接执行页面中的脚本。"""
from __future__ import annotations

import re
import shutil
import subprocess

import pytest

from codex_quota.web import render_page


@pytest.mark.skipif(not shutil.which("node"), reason="需要 Node 执行页面脚本")
def test_sync_lifecycle():
    script = re.search(r"<script>(.*?)</script>", render_page("unused"), re.S).group(1)
    harness = """
const assert = require("assert");
const cards = [], elements = {app:{appendChild:c=>cards.push(c)},fresh:{},sync:{},next:{}};
const intervals = [];
let calls = 0, timeoutFn, result, expanded = [];
global.setInterval=(fn,ms)=>intervals.push([fn,ms]);
global.setTimeout=(fn,ms)=>{timeoutFn=fn;return 1;};
global.clearTimeout=()=>{};
global.document={hidden:true, location:{pathname:"/t/test"},
  getElementById:id=>elements[id],createElement:()=>({}),
  querySelectorAll:s=>s==="details[open]"?expanded:[]};
global.fetch=async(url,opts)=>{
  assert.strictEqual(url,"/t/test/api/quotas");
  calls++;
  if (!result) return new Promise((resolve,reject)=>opts.signal.onabort=reject);
  return result;
};
"""
    checks = """
(async()=>{
  assert.strictEqual(cd(Date.now()/1000-2),T.resetting);
  assert(cd(Date.now()/1000+20).includes(T.soon));
  assert.strictEqual(calls,0);
  assert(intervals.some(([fn,ms])=>fn===load && ms===5000));
  document.hidden=false;
  document.onvisibilitychange();
  await load();
  assert.strictEqual(calls,1);
  timeoutFn();
  await new Promise(setImmediate);
  assert(elements.fresh.textContent.includes(T.failed));
  assert.strictEqual(elements.sync.textContent,T.retry);
  const provider = {name:'a',display_name:'A',windows:[{remaining:0,label:'W'}],
    stale:true,fetched_at:Date.now()/1000-3601,error:'<img src=x>'};
  result={ok:true,json:async()=>({providers:[provider,{...provider,name:'b',
    stale:false,fetched_at:Date.now()/1000}]})};
  await load();
  assert(elements.fresh.textContent.includes(T.synced));
  assert(cards[0].innerHTML.includes(T.stale));
  assert(cards[0].className.includes('old'));
  assert(!cards[0].innerHTML.includes(T.empty));
  assert(cards[1].innerHTML.includes(T.empty));
  assert(cards[0].innerHTML.includes("1"+T.ago_h));
  assert(cards[0].innerHTML.includes("&lt;img"));
  assert(cards[1].innerHTML.includes(T.updated));
  expanded=[{dataset:{source:'a'}}];
  document.location.pathname="/t/test/";
  await load();
  assert(cards[2].innerHTML.includes(' open>'));
  result={ok:false};
  await load();
  assert(elements.fresh.textContent.includes(T.last));
  assert(elements.next.hidden);
  assert.strictEqual(elements.app.className,"offline");
  assert.strictEqual(cards.length,4);
  document.hidden=true;document.onvisibilitychange();
  await load();
  assert.strictEqual(calls,4);
  document.hidden=false;document.onvisibilitychange();
  assert.strictEqual(calls,5);
  render({providers:[{name:"past", windows:[{remaining:0, reset_at:Date.now()/1000-10}]}]});
  assert(!cards[4].innerHTML.includes(T.empty));
  assert(cards[4].innerHTML.includes(T.resetting));
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    result = subprocess.run(["node", "-e", harness + script + checks], capture_output=True,
                            encoding="utf-8", timeout=10)
    assert result.returncode == 0, result.stderr
