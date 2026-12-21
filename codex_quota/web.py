"""内置 Web 服务：在手机上查看额度。

- 数据源是 HUD 的 StateStore 快照（get_views 回调），Web 端零额外查询开销
- 鉴权：随机 token 藏在 URL 路径里（/t/<token>/…），无 token 一律 404
- 仅监听局域网；外出访问请走 Tailscale 等私有组网
- 纯标准库（http.server），不引入新依赖
"""

from __future__ import annotations

import ipaddress
import json
import secrets
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from .i18n import language, tr
from .state import ProviderView, bucket_label

DEFAULT_PORT = 8642
MAX_PORT_ATTEMPTS = 20

_BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_RFC1918_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)

# 与 HUD 一致的三档阈值（按剩余量）
THRESHOLDS = {"warn": 30, "crit": 10}


def generate_token() -> str:
    return secrets.token_urlsafe(16)


def _usable_lan_ipv4(value: str) -> bool:
    """是否可作为手机访问地址。

    198.18.0.0/15 常被代理/TUN 软件用作虚拟默认路由；它和 loopback、
    link-local 等地址都不应出现在发给手机的 LAN URL 里。
    100.64.0.0/10（CGNAT）放行：Tailscale 等 overlay 网络里手机与电脑
    正是通过这个段互访，过滤掉会让 URL 退化成 127.0.0.1。
    """
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    if not isinstance(ip, ipaddress.IPv4Address) or ip in _BENCHMARK_NET:
        return False
    if ip.is_unspecified or ip.is_loopback or ip.is_link_local or ip.is_multicast:
        return False
    if ip in _CGNAT_NET:
        return True
    # 手机同网段通常是 RFC1918；也允许真实公网 IPv4 直连的少数网络。
    return any(ip in network for network in _RFC1918_NETS) or ip.is_global


def _parse_windows_default_routes(output: str) -> list[str]:
    """从 ``route print -4`` 提取默认路由的接口 IPv4，按 metric 排序。"""
    routes: list[tuple[int, str]] = []
    for line in output.splitlines():
        fields = line.split()
        if len(fields) < 5 or fields[:2] != ["0.0.0.0", "0.0.0.0"]:
            continue
        interface = fields[3]
        try:
            metric = int(fields[4])
        except ValueError:
            continue
        if _usable_lan_ipv4(interface):
            routes.append((metric, interface))
    return [interface for _, interface in sorted(routes)]


def _windows_default_route_ips() -> list[str]:
    """Windows 上列出真实默认路由；失败时由 lan_ip() 的 socket 路径兜底。"""
    if sys.platform != "win32":
        return []
    try:
        from .proc import hidden_console_kwargs, run_external

        # errors="replace"：Windows 开"Beta: UTF-8 全球语言支持"时 route.exe 仍
        # 输出 OEM 代码页（GBK），硬解码会抛 UnicodeDecodeError 一路炸进 Qt 槽
        completed = run_external(
            ["route", "print", "-4"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=3,
            **hidden_console_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return _parse_windows_default_routes(completed.stdout) if completed.returncode == 0 else []


def lan_ip() -> str:
    """返回适合手机同局域网访问的本机 IPv4。

    Windows 代理/TUN 软件可能把 UDP 默认路由指到 198.18/15；先从路由表
    过滤这类地址并选下一条真实默认路由，再回退到 socket 探测/主机地址。
    """
    candidates = _windows_default_route_ips()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 80))  # 只选路由，不真正发包
            candidates.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        candidates.extend(
            item[4][0]
            for item in socket.getaddrinfo(
                socket.gethostname(), None, socket.AF_INET, socket.SOCK_DGRAM
            )
        )
    except OSError:
        pass
    return next((ip for ip in candidates if _usable_lan_ipv4(ip)), "127.0.0.1")


def views_to_payload(views: list[ProviderView]) -> dict[str, Any]:
    """把 provider 视图序列化为 Web 端 JSON。"""
    providers = []
    for v in views:
        st = v.state
        entry: dict[str, Any] = {
            "name": v.name,
            "display_name": v.display_name,
            "color": v.metadata.color,
            "stale": st.stale,
            "error": st.error,
            "fetched_at": st.fetched_at,
            "plan": None,
            "windows": [],
        }
        snap = st.snapshot
        if snap is not None:
            entry["plan"] = snap.plan_type
            for limit in snap.limits:
                bucket = bucket_label(v, limit)
                for w in (limit.primary, limit.secondary):
                    if w is None:
                        continue
                    entry["windows"].append({
                        "bucket": bucket,
                        "label": w.label,
                        "remaining": w.remaining_percent,
                        "reset_at": w.reset_at,
                        "abs_text": w.abs_text,      # 余额型（无百分比时用）
                        "abs_level": w.abs_level,
                    })
        providers.append(entry)
    return {"server_time": time.time(), "providers": providers, "language": language()}


_PAGE = r"""<!doctype html>
<html lang="{lang}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0d1117">
<title>{title}</title>
<style>
  :root {{ color-scheme: dark; }}
  * {{ box-sizing: border-box; margin: 0; }}
  body {{ background: #0d1117; color: #e6edf3; font-family: system-ui, sans-serif;
         padding: 16px; max-width: 480px; margin: 0 auto; }}
  h1 {{ font-size: 18px; margin-bottom: 4px; }}
  body {{ font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }}
  .phead {{ display:flex; align-items:baseline; flex-wrap:wrap; gap:4px 10px; }}
  .phead .stamp {{ margin-left:auto; font-weight:400; }}
  .provider.old .pct, .offline .pct {{ color:#a7b0bd !important; }}
  .provider.old .fill, .offline .fill {{ background:#747e8b !important; }}
  .offline .depleted {{ display:none; }}
  .wrow {{ scroll-margin-block: 60px; }}
  .depleted {{ color:#ff9996; font-size:11px; font-weight:600; }}
  .timing {{ display:grid; grid-template-columns:52px 1fr; align-items:baseline; margin-top:4px; }}
  .timing .cd {{ grid-column:2; }}
  .depleted + .cd {{ color:#ffb9ba; }}
  .offline .cd {{ color:#a7b0bd; }}
  summary:focus-visible, button:focus-visible, a:focus-visible {{ outline:2px solid #79b8ff; outline-offset:3px; }}
  .provider {{ background: #161b22; border: 1px solid #30363d; border-radius: 12px;
              padding: 14px; margin-bottom: 12px; }}
  .phead {{ font-weight: 600; font-size: 14px; margin-bottom: 10px; }}
  .dot {{ font-size: 10px; vertical-align: 1px; }}
  .plan {{ color: #8b949e; font-weight: 400; font-size: 12px; }}
  .bucket {{ color:#bccbda; font-weight:600; font-size:12px; margin:14px 0 4px; }}
  .wrow {{ margin: 10px 0; }}
  .wtop {{ display: flex; align-items: center; gap: 8px; }}
  .wlabel {{ font-weight: 600; font-size: 13px; width: 44px; flex: none; }}
  .track {{ flex: 1; height: 10px; background: #30363d; border-radius: 5px; overflow: hidden; }}
  .fill {{ height: 100%; border-radius: 5px; transition: width .4s; }}
  .pct {{ font-size: 13px; font-weight: 600; width: 64px; text-align: right; flex: none; }}
  .cd {{ color:#a7b0bd; font-size:12px; }}
  .err {{ color: #d29922; font-size: 12px; word-break: break-all; }}
  .wrow:last-child {{ margin-bottom: 0; }}
  .sync {{ display: flex; align-items: center; justify-content: space-between; gap: 8px;
           margin: 8px 0 14px; color: #adb7c4; font-size: 12px; }}
  .stamp {{ color: #adb7c4; font-size: 12px; margin: 4px 0; }}
  .stale {{ color: #f3b64c; }}
  details {{ margin: 6px 0; overflow-wrap: anywhere; }}
  summary {{ cursor: pointer; }}
  button {{ min-height: 42px; flex: none; }}
  button {{ background: #21262d; color: #e6edf3; border: 1px solid #30363d;
           border-radius: 8px; padding: 6px 14px; font-size: 13px; }}
  #next:not([hidden]) {{ display:grid; margin-bottom:14px;
    border-radius:12px; background:#142944; color:#add6ff; text-decoration:none;
    overflow-wrap:anywhere; font-size:12px; }}
  #next strong {{ font-size:16px; color:#f4f8ff; }}
  #next.exhausted:not([hidden]) {{ background:#382028; color:#ffb9ba; }}
  #next a {{ color:inherit; text-decoration:none; }}
  #next a:focus-visible {{ outline:2px solid #79b8ff; outline-offset:-3px; border-radius:10px; }}
  #next-main {{ display:grid; gap:5px; padding:14px 16px; }}
  #next-other:not([hidden]) {{ border-top:1px solid #ffffff26; margin:0 16px; min-height:44px;
    display:flex; align-items:center; justify-content:space-between; gap:6px; color:#ebdce1; }}
  #next-other::after {{ content:"›"; font-size:18px; }}
  .wrow.highlight {{ outline:2px solid #79b8ff; outline-offset:4px; border-radius:4px; }}
</style>
</head>
<body>
<h1>{title}</h1>
<div class="sync"><span id="fresh" role="status">{loading}</span>
<button id="sync" onclick="load()">{refresh}</button></div>
<div id="next" hidden><a id="next-main"></a><a id="next-other" hidden></a></div>
<div id="app"></div>
<script>
const LANG = {lang_js};
const T = {{
  zh: {{left: "剩", reset_unknown: "重置时间未知", resetting: "已到重置时间，等待确认", soon: "不到 1 分钟后重置", empty: "已耗尽",
       d: "天", h: "小时", m: "分后重置", suffix: "后重置",
       ago_s: "秒前", ago_m: "分钟前", ago_h: "小时前", updated: "更新于 ",
       nodata: "无数据", stale: "上次成功数据 · ", details: "查看失败原因",
       synced: "已同步桌面 · ", failed: "同步失败", last: "上次同步 ", retry: "重试", sync: "同步最新数据"}},
  ja: {{left: "残り", reset_unknown: "リセット時刻不明", resetting: "リセット時刻を過ぎました。確認中",
       soon: "1分以内にリセット", empty: "使い切り",
       ago_s: "秒前", ago_m: "分前", ago_h: "時間前", updated: "更新 ",
       nodata: "データなし", stale: "前回の取得データ · ", details: "失敗の理由を表示",
       synced: "デスクトップと同期 · ", failed: "同期失敗", last: "前回の同期 ", retry: "再試行", sync: "最新データを同期"}},
  en: {{left: "", reset_unknown: "reset unknown", resetting: "Reset due · awaiting confirmation", soon: "Resets in under 1 min", empty: "Empty",
       d: "d", h: "h", m: "m", suffix: "",
       ago_s: "s ago", ago_m: "m ago", ago_h: "h ago", updated: "updated ",
       nodata: "no data", stale: "Last good data · ", details: "Show error",
       synced: "Desktop synced · ", failed: "Sync failed", last: "Last sync ", retry: "Retry", sync: "Sync data"}}
}}[LANG];

function color(rem) {{
  if (rem == null) return "#8b949e";
  return rem <= {crit} ? "#f85149" : rem <= {warn} ? "#d29922" : "#3fb950";
}}
function absColor(level) {{
  return level === "crit" ? "#f85149" : level === "warn" ? "#d29922" : level === "ok" ? "#3fb950" : "#8b949e";
}}
function pctText(rem) {{
  if (rem == null) return "?";
  const value = rem > 0 && rem < 1 ? "<1" : rem > 99 && rem < 100 ? ">99" : Math.round(rem);
  return LANG === "en" ? value + "% left" : T.left + " " + value + "%";
}}
function cd(resetAt) {{
  if (!Number.isFinite(resetAt) || !resetAt) return T.reset_unknown;
  let s = resetAt - Date.now() / 1000;
  if (s <= 0) return T.resetting;
  const d = Math.floor(s / 86400); s %= 86400;
  const h = Math.floor(s / 3600); const m = Math.floor(s % 3600 / 60);
  const date = new Date(resetAt * 1000);
  const mm = String(date.getMonth()+1).padStart(2,"0"), dd = String(date.getDate()).padStart(2,"0");
  const hm = String(date.getHours()).padStart(2,"0") + ":" + String(date.getMinutes()).padStart(2,"0");
  const stamp = date.toDateString() === new Date().toDateString() ? hm : mm + "-" + dd + " " + hm;
  let t = T.soon;
  if (d || h || m) {{
    if (LANG === "zh")
      t = d ? `${{d}} 天 ${{h}} 小时后重置` : h ? `${{h}} 小时 ${{m}} 分后重置` : `${{m}} 分后重置`;
    else if (LANG === "ja")
      t = (d ? `${{d}}日${{h}}時間` : h ? `${{h}}時間${{m}}分` : `${{m}}分`) + "後にリセット";
    else
      t = d ? `resets in ${{d}}d ${{h}}h` : h ? `resets in ${{h}}h ${{m}}m` : `resets in ${{m}}m`;
  }}
  return t + " · " + stamp;
}}
function ago(ts) {{
  if (!ts) return T.nodata;
  const a = Math.max(0, Date.now()/1000 - ts);
  if (a < 60) return Math.floor(a) + T.ago_s;
  if (a < 3600) return Math.floor(a/60) + T.ago_m;
  return Math.floor(a/3600) + T.ago_h;
}}
function esc(value) {{
  return String(value ?? "").replace(/[&<>"']/g, ch => ({{
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }}[ch]));
}}
// 已耗尽的窗口优先。同类按重置时间排序，旧数据不参与推荐。
function nextReset(providers, now) {{
  let best = null;
  providers.forEach((p, i) => {{
    if (p.stale || p.error) return;
    p.windows.forEach((w, j) => {{
      if (!Number.isFinite(w.remaining) || w.remaining < 0 || w.remaining > 100 || w.abs_text ||
          !Number.isFinite(w.reset_at) || w.reset_at <= now) return;
      const empty = w.remaining === 0;
      if (!best || (empty && !best.empty) ||
          (empty === best.empty && w.reset_at < best.w.reset_at)) {{
        best = {{p, w, empty, id: 'quota-' + i + '-' + j}};
      }}
    }});
  }});
  return best;
}}
function renderNext(providers) {{
  const card = document.getElementById("next");
  const best = nextReset(providers, Date.now()/1000);
  card.hidden = !best;
  if (!best) return;
  const {{p, w, empty, id}} = best;
  const link = document.getElementById("next-main");
  const alt = document.getElementById("next-other");
  card.className = empty ? 'exhausted' : '';
  const locate = target => event => {{
    const row = document.getElementById(target);
    if (!row || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    row.tabIndex = -1;
    row.focus({{preventScroll:true}});
    row.scrollIntoView({{block:'center'}});
    row.classList.add('highlight');
    clearTimeout(row.highlightTimer);
    row.highlightTimer = setTimeout(() => row.classList.remove('highlight'), 1800);
  }};
  link.href = '#' + id;
  link.onclick = locate(id);
  const title = empty ? (LANG === 'zh' ? '额度已用尽' : LANG === 'ja' ? '利用枠を使い切りました' : 'Quota exhausted')
                      : (LANG === 'zh' ? '最近重置' : LANG === 'ja' ? '次のリセット' : 'Next reset');
  const name = [p.display_name, w.bucket, w.label].filter(Boolean).join(' · ');
  link.innerHTML = '<span>' + title + '</span><strong>' + esc(name) +
      '</strong><span>' + esc(cd(w.reset_at)) + '</span>';
  // 仅展示同一来源、同一周期的其他池；任一关联窗口耗尽或未知则不推荐。
  const now = Date.now()/1000;
  const other = empty && w.bucket && w.label &&
    p.windows.filter(x => x.bucket && x.bucket !== w.bucket && x.label === w.label &&
      p.windows.every(y => y.bucket !== x.bucket || (!y.abs_text && Number.isFinite(y.remaining) &&
        y.remaining > 0 && y.remaining <= 100 && (y.reset_at == null || y.reset_at > now))))
    .sort((a, b) => b.remaining - a.remaining)[0];
  if (!other && document.activeElement === alt) link.focus({{preventScroll:true}});
  alt.hidden = !other;
  if (other) {{
    const target = 'quota-' + providers.indexOf(p) + '-' + p.windows.indexOf(other);
    alt.href = '#' + target;
    alt.onclick = locate(target);
    const prefix = LANG === 'zh' ? '其他额度池' : LANG === 'ja' ? '他の利用枠' : 'Other pool';
    alt.innerHTML = '<span>' + prefix + ' · ' + esc(other.bucket) + ' · ' +
        esc(other.label) + ' ' + esc(pctText(other.remaining)) + '</span>';
  }}
}}
function render(data) {{
  renderNext(data.providers);
  const app = document.getElementById("app");
  const focusedSource = document.activeElement?.closest?.("details")?.dataset.source;
  const expanded = new Set(Array.from(document.querySelectorAll("details[open]"), el => el.dataset.source));
  app.innerHTML = "";
  for (const [i, p] of data.providers.entries()) {{
    const card = document.createElement("div"); card.className = p.stale ? "provider old" : "provider";
    const c = /^#[0-9a-f]{{6}}$/i.test(p.color || "") ? p.color : "#8b949e";
    const stamp = `<div class="stamp${{p.stale ? " stale" : ""}}">` +
      `${{p.stale ? "⚠ " + T.stale : T.updated}}<span data-age="${{esc(p.fetched_at || "")}}">` +
      `${{ago(p.fetched_at)}}</span></div>`;
    let html = `<div class="phead"><span><span class="dot" style="color:${{c}}">●</span> ` +
      `${{esc(p.display_name)}} <span class="plan">${{esc(p.plan || "")}}</span></span>` +
      (p.windows.length && !p.stale ? stamp : "") + "</div>";
    if (!p.windows.length) {{
      html += `<div class="err">⚠ ${{esc(p.error || T.nodata)}}</div>`;
    }} else {{
      if (p.stale) html += stamp;
      if (p.stale && p.error) {{
        html += `<details class="err" data-source="${{esc(p.name)}}" ${{expanded.has(p.name) ? "open" : ""}}>` +
                `<summary>${{T.details}}</summary>${{esc(p.error)}}</details>`;
      }}
      let bucket = null;
      for (const [j, w] of p.windows.entries()) {{
        if (w.bucket !== bucket) {{
          bucket = w.bucket;
          if (bucket) html += `<div class="bucket">${{esc(bucket)}}</div>`;
        }}
        const rem = w.remaining;
        if (w.abs_text) {{
          // 余额型：无进度条，显示绝对余额
          html += `<div class="wrow" id="quota-${{i}}-${{j}}"><div class="wtop"><span class="wlabel">${{esc(w.label)}}</span>` +
            `<span class="pct" style="flex:1;color:${{absColor(w.abs_level)}}">${{esc(w.abs_text)}}</span></div></div>`;
        }} else {{
          html += `<div class="wrow" id="quota-${{i}}-${{j}}"><div class="wtop"><span class="wlabel">${{esc(w.label)}}</span>` +
            `<div class="track"><div class="fill" data-reset="${{esc(w.reset_at||"")}}" ` +
            `style="width:${{rem==null?0:Math.min(rem,100)}}%;background:${{color(rem)}}"></div></div>` +
            `<span class="pct" style="color:${{color(rem)}}">${{esc(pctText(rem))}}</span></div>` +
            '<div class="timing">' +
            (rem === 0 && !p.stale && (w.reset_at == null || w.reset_at > Date.now()/1000) ? `<span class="depleted">${{T.empty}}</span>` : "") +
            `<div class="cd" data-cd="${{esc(w.reset_at||"")}}">${{cd(w.reset_at)}}</div></div></div>`;
        }}
      }}
    }}
    card.innerHTML = html;
    app.appendChild(card);
  }}
  if (!data.providers.length) app.textContent = T.nodata;
  if (focusedSource) {{
    for (const el of app.querySelectorAll("details")) {{
      if (el.dataset.source === focusedSource) el.querySelector("summary").focus({{preventScroll:true}});
    }}
  }}
}}
let active = null, lastSync = null, offline = false;
function updateStatus() {{
  const status = document.getElementById("fresh");
  if (!lastSync && !offline) return;
  if (offline) document.getElementById("next").hidden = true;
  document.getElementById("app").className = offline ? "offline" : "";
  status.className = offline ? "stale" : "";
  status.textContent = offline
    ? "⚠ " + T.failed + (lastSync ? " · " + T.last + ago(lastSync) : "")
    : T.synced + ago(lastSync);
  document.getElementById("sync").textContent = offline ? T.retry : T.sync;
}}
async function load() {{
  if (active || document.hidden) return;
  const controller = new AbortController();
  active = controller;
  const button = document.getElementById("sync");
  button.disabled = true;
  const timeout = setTimeout(() => controller.abort(), 8000);
  try {{
    const endpoint = document.location.pathname.replace(/\/?$/, "/api/quotas");
    const r = await fetch(endpoint, {{signal: controller.signal, cache: "no-store"}});
    if (!r.ok) throw new Error();
    const data = await r.json();
    if (active !== controller) return;
    if (data.language && data.language !== LANG) {{
      document.location.reload();
      return;
    }}
    render(data);
    lastSync = Date.now()/1000;
    offline = false;
  }} catch (e) {{
    if (active === controller) offline = true;
  }} finally {{
    clearTimeout(timeout);
    if (active === controller) {{
      active = null;
      button.disabled = false;
      updateStatus();
    }}
  }}
}}
document.onvisibilitychange = () => {{
  if (document.hidden) {{
    if (active) active.abort();
    active = null;
  }} else load();
}};
setInterval(load, 5000);
setInterval(() => {{
  if (document.hidden) return;
  updateStatus();
  document.querySelectorAll("[data-age]").forEach(el => {{
    el.textContent = ago(Number(el.dataset.age));
  }});
  document.querySelectorAll("[data-cd]").forEach(el => {{
    const ts = parseFloat(el.dataset.cd);
    el.textContent = cd(ts || null);
  }});
}}, 5000);
load();
</script>
</body>
</html>
"""


def render_page(token: str, thresholds: Optional[dict[str, float]] = None) -> str:
    thresholds = thresholds or THRESHOLDS
    try:
        warn, crit = float(thresholds["warn"]), float(thresholds["crit"])
        if not 0 < crit < warn <= 100:
            raise ValueError("invalid thresholds")
    except (KeyError, TypeError, ValueError):
        warn, crit = THRESHOLDS["warn"], THRESHOLDS["crit"]
    lang = language()  # 跟随服务进程语言
    return _PAGE.format(
        lang=lang,
        lang_js=json.dumps(lang),
        title=tr("⚡ 额度监控"),
        loading=tr("加载中…"),
        refresh=tr("同步最新数据"),
        warn=warn,
        crit=crit,
    )


class WebServer:
    """托管手机页面的 HTTP 服务。start() 后从 url 取访问地址。"""

    def __init__(self, get_views: Callable[[], list[ProviderView]], *,
                 port: int = DEFAULT_PORT, token: Optional[str] = None,
                 host: str = "0.0.0.0",
                 get_thresholds: Optional[Callable[[], dict[str, float]]] = None):
        self._get_views = get_views
        self._get_thresholds = get_thresholds or (lambda: THRESHOLDS)
        self._req_port = port
        self.token = token or generate_token()
        self._host = host
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def port(self) -> Optional[int]:
        return self._httpd.server_address[1] if self._httpd else None

    @property
    def url(self) -> Optional[str]:
        if self._httpd is None:
            return None
        return f"http://{lan_ip()}:{self.port}/t/{self.token}/"

    def start(self) -> int:
        """启动并返回实际端口；端口占用时自动递增。"""
        last_err: Optional[OSError] = None
        for attempt in range(MAX_PORT_ATTEMPTS):
            port = self._req_port + attempt
            try:
                self._httpd = ThreadingHTTPServer((self._host, port), self._make_handler())
                break
            except OSError as exc:
                last_err = exc
        if self._httpd is None:
            raise OSError(f"无可用端口（{self._req_port} 起尝试 {MAX_PORT_ATTEMPTS} 个）: {last_err}")
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self.port

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None

    def _make_handler(self):
        token = self.token
        get_views = self._get_views
        get_thresholds = self._get_thresholds

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path = urlparse(self.path).path.rstrip("/")
                # 按路径段鉴权，不解码 %2F，不接受 token 前缀或多余路径段。
                parts = path.split("/")
                authenticated = (len(parts) >= 3 and parts[:2] == ["", "t"]
                                 and secrets.compare_digest(parts[2].encode("utf-8"),
                                                            token.encode("utf-8")))
                if authenticated and len(parts) == 3:
                    self._send(200, render_page(token, get_thresholds()).encode(), "text/html; charset=utf-8")
                elif authenticated and parts[3:] == ["api", "quotas"]:
                    payload = json.dumps(views_to_payload(get_views()), ensure_ascii=False)
                    self._send(200, payload.encode(), "application/json; charset=utf-8")
                else:
                    self._send(404, b"not found", "text/plain")  # 无 token 一律 404

            def _send(self, code: int, body: bytes, content_type: str):
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Security-Policy",
                                 "default-src 'self'; script-src 'unsafe-inline' 'self'; "
                                 "style-src 'unsafe-inline'; connect-src 'self'; "
                                 "object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass  # 静默

        return Handler
