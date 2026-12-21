# codex-quota

Windows / Linux 桌面端 AI 编程工具额度实时监控（Codex、Kimi、Grok 等），悬浮窗 + 系统托盘。

- **Codex 数据源**：本地 `codex app-server` 的只读 JSON-RPC 方法 `account/rateLimits/read`，
  通过已登录的 Codex 客户端获取额度。
- **Kimi 数据源**：复用本机已有 `kimi web` 的只读接口 `GET /api/v1/oauth/usage`。
  本应用不启动、不停止、不重启 Kimi Web，也不会执行 `kimi login`；Ubuntu 上由
  当前系统账户的 `kimi-code-web.service` 唯一负责生命周期，不依赖飞书机器人启动。
- **隐私**：配置和快照保存在本机。启用手机访问或通知后，额度信息会通过所选服务传输。请妥善保管配置文件和访问链接。

![六种悬浮窗主题（示例数据）](docs/quota-themes.png)

> 设计调研与整体规划见 [DESIGN.md](DESIGN.md)。

## 快速开始

### 依赖项

| 依赖 | 必需性 | 说明 |
|------|--------|------|
| Python ≥ 3.10 | 源码安装必需 | Windows 独立安装包已内置，无需另装 |
| Codex CLI（已 `codex login`） | **必需** | Codex 额度的数据源 |
| libxcb-cursor0 | 悬浮窗必需 | Qt xcb 插件依赖；无 root 时安装脚本自动下载到 `vendor/` |
| Kimi CLI（`kimi login`） | 可选 | 检测到就自动增加 Kimi 分区，没有则只显示 Codex |
| 系统托盘（GNOME 需 AppIndicator 扩展） | 可选 | 没有托盘也能用，悬浮窗是主形态 |

### 一键安装

```bash
git clone --branch v0.3.0 https://github.com/Smashwinny/codex_company.git
cd codex_company
./install.sh
```

安装脚本会自动：检查依赖（Python 版本 / codex / kimi）→ 创建 `.venv` 并安装 PyQt6
→ 处理 libxcb-cursor（系统没有就免 root 下载到 `vendor/`）→ 准备 cloudflared
→ 创建应用菜单桌面入口（含图标）→ 软链 `codex-quota` 命令到 `~/.local/bin`。
幂等，可重复运行；交互终端下装完会问是否立即启动。

### Windows

#### 独立安装包（推荐）

1. 打开 [GitHub Releases](https://github.com/Smashwinny/codex_company/releases/latest)
2. 下载 `codex-quota-*-windows-x64-setup.exe`
3. 双击安装，然后从开始菜单启动 **Codex Quota**

安装包已内置 Python、PyQt6、二维码生成和微信图片传输依赖以及 cloudflared，不需要先配置 Python
环境；Codex CLI 仍需单独安装并完成 `codex login`。

#### 从源码安装

```powershell
git clone --branch v0.3.0 https://github.com/Smashwinny/codex_company.git
cd codex_company
powershell -ExecutionPolicy Bypass -File install.ps1
```

与 Linux 版一致的流程：检查依赖 → 创建 `.venv` 装 PyQt6 → 下载
`cloudflared-windows-amd64.exe` → 创建开始菜单快捷方式（**Codex Quota**，黄色闪电图标）。
启动：开始菜单搜索 Codex Quota，或 `bin\codex-quota.cmd`。开机自启走注册表
Run 键（托盘菜单勾选即可，免管理员）。配置在 `%APPDATA%\codex-quota\`，
日志在 `%LOCALAPPDATA%\codex-quota\hud.log`。

### 运行（三选一）

| 方式 | 命令/操作 |
|------|-----------|
| 应用菜单 | 搜索 **Codex Quota**（黄色闪电图标）点击启动（推荐） |
| 命令行 | `codex-quota`（安装时已软链到 `~/.local/bin`；脱离终端后台运行，关终端不影响） |
| 开机自启 | 启动后在托盘菜单勾选"开机自启" |

已在运行时重复启动只会提示"已在运行"，不会开第二个实例。

Kimi provider 扫描 `~/.kimi-code/server/instances/*.json`，使用120秒内的心跳并优先端口58627，随后按请求读取 `~/.kimi-code/server.token`。HTTP 401 时重新读取 token 并只重试一次；日志只记录端口、PID和HTTP状态，禁止输出 token。Linux 当前 owner 启动命令为 `/home/hulk/.kimi-code/bin/kimi web --no-open --port 58627`。

**首次启动会弹出设置向导**：自动检测 Codex CLI（安装/登录）、Kimi、cloudflared，
缺失项旁边直接给"复制命令"按钮，修好点"全部重新检测"即可，全程不用查文档。
之后随时可从托盘菜单"初始设置 / 环境自检"重新打开。

- 停止：`pkill -f "m codex_quota"`（或托盘菜单 → 退出）
- 日志：`~/.cache/codex-quota/hud.log`
- 设置：`~/.config/codex-quota/settings.json`（透明度/紧凑模式/位置）

### 手机查看

应用内置零依赖 Web 服务，提供两种访问地址（控制台和托盘菜单"复制手机访问地址"均可获取）：

| 场景 | 地址形式 | 说明 |
|------|----------|------|
| **任意网络（4G/外出）** | `https://<随机>.trycloudflare.com/t/<token>/` | cloudflared 免费隧道，免 root 免注册，install.sh 自动下载 |
| 同一局域网 | `http://<电脑IP>:8642/t/<token>/` | 不经过公网，延迟更低 |

- 手机浏览器打开后"添加到主屏幕"，当 App 用；页面在前台每 5 秒同步桌面快照，切到后台暂停，返回时立即同步。断线后保留上次数据并显示重试入口
- **鉴权**：token 藏在 URL 里（无 token 一律 404），首启生成并持久化；别把完整 URL 分享出去
- **隧道地址是临时的**：每次应用重启会变，以托盘菜单/日志里的当前地址为准
  （需要固定域名可接 Cloudflare 账号的 Named Tunnel，后续可加）
- 关闭手机访问：settings.json 设 `"web_enabled": false`；只关公网隧道：`"tunnel_enabled": false`

### 管理额度来源（providers）

悬浮窗标题栏 **＋（添加额度来源）**，或托盘菜单 → **管理额度来源 / Manage providers**，无需编辑文件：

- **本地工具**（开关即可）：Codex、Kimi、Claude Code（自动读本地登录凭证）、Grok（由本机 CLI 管理登录）
- **云端服务**（填 API key）：GLM (Z.ai)、DeepSeek、OpenRouter——key 可填 `$环境变量` 引用，
  点"测试连接"即时验证，保存即热重载（不用重启）
- **手动余额**（免 key）：不想提供任何 key 时用——定期把网页上看到的余额
  手填进来，按余额型显示，"更新于 x 天前"的新鲜度会提醒你该更新了

各服务显示形态：

| 服务 | 数据来源 | 显示 |
|------|----------|------|
| Codex | 本地 `codex app-server` JSON-RPC | 5小时/本周窗口 % |
| Kimi | 本地 `kimi web` `/api/v1/oauth/usage` | 5小时/本周窗口 % |
| Grok | 本地 `grok agent stdio` 的 `_x.ai/billing` | 套餐用量 %、服务端周期与重置时间 |
| Claude Code | `api.anthropic.com/api/oauth/usage`（本地 OAuth token） | 5小时/本周窗口 % |
| DeepSeek | `api.deepseek.com/user/balance` | 余额 ¥xx |
| OpenRouter | `openrouter.ai/api/v1/credits` | 已用 % + 余额 $xx |

> DeepSeek key 解析链：配置值 → `$环境变量` → **自动读取 dsh（DeepSeek Harness）
> 的 `~/.dsh/.credentials.yaml`**——装了 dsh 并配过 key 的话开箱即用，无需任何输入。

配置文件为 `~/.config/codex-quota/providers.toml`（权限 600），也可手写：

GLM (Z.ai) 使用国际版 Coding Plan 密钥，只读查询
`https://api.z.ai/api/monitor/usage/quota/limit`，显示 5 小时、周与 MCP 月度额度。
`https://api.z.ai/api/anthropic` 是模型调用入口，不用于查询额度；添加来源不会调用模型。
托盘摘要刷新会复用菜单项，避免长期运行不断分配原生菜单编号。

```toml
[providers.kimi]
enabled = false

[providers.deepseek]
type = "deepseek"
enabled = true
api_key = "$DEEPSEEK_API_KEY"   # 推荐：引用环境变量

[providers.openrouter]
type = "openrouter"
enabled = true
api_key = "$OPENROUTER_API_KEY"
```

### 额度重置推送（ntfy、飞书、微信）

在托盘打开「手机通知（ntfy）订阅指引」。先在「ntfy 订阅与命令」查看主题，用手机 ntfy 订阅。
「推送通道」里可同时勾选 ntfy、飞书私聊、微信 ClawBot。已有 ntfy 默认保持开启。点「扫码绑定」，用对应手机应用确认，再点「发送测试推送」核对手机、点「保存」。取消勾选保留绑定；移除只清除本机设置，需在手机端另行撤销授权。

- 飞书私聊和微信 ClawBot 支持「发送额度图」，也可分别勾选「重置时发长图」并保存。图片包含未隐藏的额度及余额，不截取桌面。图片只在内存生成，上传失败或重启补发时使用文字。飞书群机器人和 Server酱仍发送文字。
- 飞书会创建个人应用并使用扫码人的身份标识投递私聊，请先检查授权范围。仅支持国内飞书，组织管理策略可能限制创建。
- 微信扫码可能替换已有 ClawBot 绑定。绑定后请先给机器人发一条消息，长期不互动可能停推。建议保留 ntfy。发送前短暂查询机器人更新，只使用已绑定收件人的会话凭据，本机缓存会话凭据和同步游标，不保存聊天正文。
- 取码和投递参考[飞书的配套工具](https://www.npmjs.com/package/@larksuite/openclaw-lark-tools)和[腾讯微信插件](https://github.com/Tencent/openclaw-weixin)的协议，平台变更可能影响可用性。「手动配置」仍可使用以下方式。

- [飞书自定义机器人](https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot?lang=zh-CN)填写群机器人 Webhook，建议使用私人群和关键词「额度」。暂不支持签名校验。
- [Server酱 Turbo](https://sct.ftqq.com/docs/getting-started/sendkey/)绑定微信后填写 SCT 开头的 SendKey。注意服务商每日限额。
- 配置以明文保存在本机 settings.json，勿分享凭据或订阅主题。额外通道只接收额度重置消息，群成员或中转服务能看到来源、额度和时间。网页访问链接、远程命令回复只走 ntfy。
- 每个通道各自排队、发送和退避重试。重启后继续补发到原目标。服务端接收成功无法确认手机已弹出提醒。
- 余量从低于 99.5% 恢复至该阈值时触发。错过满额采样时，若旧窗口到期、新周期已开始且余量上升，也会推送实际余量。排除项对所有通道生效。
- 开启通知后，常规查询成功时下一轮最多等待 60 秒，已知重置点临近时提前安排复查。独立来源按各自频率刷新，断网、休眠或上游延迟仍会影响时效。
- 设置 `notify_enabled` 为 false 关闭全部通道。可通过 `ntfy_server` 更换服务器。

### 只要 CLI（无 GUI 依赖）

CLI 模式只用 Python 标准库，不装 PyQt6 也能跑：

```bash
python3 -m codex_quota --cli          # 人类可读
python3 -m codex_quota --cli --json   # JSON（供脚本消费）
```

## 功能

### 悬浮窗（默认模式）

- 无边框、置顶、半透明圆角悬浮窗，左键拖动移动位置（**位置记忆**）
- **多 provider 分区**：● Codex（绿）/ ● Kimi（紫），各自显示套餐/模型与限流窗口；
  单个 provider 失败只影响自己的分区（显示内联错误），其余正常
- **模型徽章**：标题栏显示当前模型与推理强度（读 `~/.codex/config.toml`，每次刷新重读），
  fast 模型（Spark / fast tier）显示 ⚡ 橙色实心徽章，effort 分级着色（low 绿 / medium 黄 / high 红）
- 每个限流窗口一行：进度条 + 剩余百分比 + 重置倒计时（显示**剩余**额度；绿 >30% / 黄 ≤30% / 红 ≤10%）
- 附加限额桶（如 GPT-5.3-Codex-Spark）自动列出
- **滚轮调透明度**（0.3–1.0，持久化）；**双击切换紧凑模式**（只留主限额行）
- 取数在后台线程，界面不卡；⟳ 按钮手动刷新
- **智能刷新**：窗口可见 60s / 隐藏 180s；检测到 codex 会话活跃（正在跑任务）加速到 30s；
  连续失败指数退避（30s→5min 封顶），成功后恢复
- **缓存降级**：成功快照存 `~/.cache/codex-quota/last-good.json`（24h 有效）；
  启动即显示缓存，查询失败时展示陈旧数据并标注"数据陈旧"
- **错误引导**：未安装 CLI / 未登录 / 超时分别给出可操作的提示
- **悬浮窗主题**：点击滑杆按钮，在面板上方选择薄荷蓝、经典黑、极光、暖纸、紫藤或终端。切换立即生效并自动保存，手机页面与托盘告警颜色保持独立。
- **连续选择额度**：点悬浮窗右上角滑杆按钮，或从托盘进入“显示内容 / 主模型显示 / 重置提醒”。各页可连续勾选、全选或全不选，立即自动保存，点“完成”关闭。
- **三种界面语言**：面板右上角或托盘“语言 / Language”切换简体中文、English、日本語，手机网页下一次同步时跟随。未手动选择时读取 `CODEX_QUOTA_LANG=zh|en|ja` 或系统语言。
- 每个来源的标题右侧显示数据新鲜度（"更新于 x 前"），每 30s 重排倒计时

### 系统托盘

托盘可用时（KDE 开箱即用；GNOME 需 AppIndicator 类扩展）自动启用：

- 彩色圆点图标反映**最低剩余量**（绿 >30% / 黄 ≤30% / 红 ≤10%，无数据灰）
- 左键单击：显示/隐藏悬浮窗
- 右键菜单：显隐悬浮窗 / 立即刷新 / 开机自启（勾选，写 `~/.config/autostart/`）/ 额度摘要 / 退出
- 悬浮窗的 × 变为"隐藏到托盘"，从托盘菜单退出应用
- 托盘不可用（如未装扩展的 GNOME）时自动回退：仅悬浮窗，关窗即退出

### CLI 输出示例

```
Codex（套餐: prolite）
  本周     █░░░░░░░░░░░░░░░░░░░   剩 3%  🔴 5 天 10 小时后重置（08-18 10:10）
  ── GPT-5.3-Codex-Spark ──
  本周     ████████████████████  剩 98%  🟢 5 天 12 小时后重置（08-18 11:31）
更新于 23:30:35

Kimi（套餐: kimi-code/k3）
  本周     ████████████████░░░░  剩 82%  🟢 6 天 15 小时后重置（08-19 14:32）
  5小时    ██░░░░░░░░░░░░░░░░░░  剩 10%  🔴 1 分后重置（08-12 23:32）
更新于 23:30:39
```

退出码：`0` 至少一个 provider 成功；`2` 未安装 CLI 类错误；`3` 全部查询失败。

## 测试

```bash
./install.sh                              # 已建好 .venv 则跳过
.venv/bin/pip install -e ".[test]"
.venv/bin/python -m pytest                # 130+ 项，无需显示服务器（offscreen）
```

## 路线图

- [x] M1 数据源 + CLI
- [x] M2 PyQt6 悬浮窗（进度条、倒计时、拖动、置顶、60s 自动刷新）
- [x] M3 缓存降级、失败退避、未登录引导
- [x] M4 系统托盘（GNOME 需 AppIndicator 扩展）
- [x] M5 透明度/紧凑展开/开机自启/i18n/位置记忆
- [x] M6 多模型用量（Codex + Kimi 双 provider 分区显示）
- [x] M7 手机查看（内置 Web 服务 + token 鉴权 + 移动端页面）
- [x] M8 公网访问（cloudflared 隧道，免 root 免注册，4G/外出可看）
- [x] M9 重置推送（额度回 100% 时 ntfy 通知手机）
- [x] M10 首启向导 + provider 管理（开关/DeepSeek/余额显示/热重载）

## 环境变量

| 变量 | 作用 |
|------|------|
| `CODEX_BIN` | 指定 codex 可执行文件路径 |
| `CODEX_HOME` | 指定 codex 数据目录（默认 `~/.codex`） |
| `KIMI_BIN` | 指定 kimi 可执行文件路径（默认自动探测 `~/.kimi-code/bin/kimi`） |
| `CODEX_QUOTA_PROVIDERS` | 启用的 provider，逗号分隔（如 `codex,kimi`，默认全部可用者） |
| `CODEX_QUOTA_LANG` | 强制界面语言 `zh` / `en`（默认跟随 `LANG`） |

设置存于 `~/.config/codex-quota/settings.json`（透明度/紧凑模式/位置），
缓存存于 `~/.cache/codex-quota/last-good.json`。

## License

MIT


### 手机远程指令

向 ntfy 通知指引中的 **命令主题**（通知主题后加 `-cmd`）发送文本，
电脑通过原通知主题回复。指令通道独立于 Cloudflare 隧道，电脑联网且程序运行时，
即使仪表盘链接失效也能请求重连。

- `url`：获取当前地址。
- `urlrestartcmd`：手动重建公网隧道，完成后推送新地址，旧地址随之失效。
  重复请求不会同时启动多个隧道；手动和自动重连合计 10 分钟最多 5 次。
  新域名生效可能稍有延迟，重连失败会回复失败通知。
- `列表`：同时查看各窗口的额度重置提醒状态和全部可用命令；
  `help`：查看全部命令。输入无法识别的指令也会返回完整帮助。
- `zai5 on` / `zai5 off`：开启 / 关闭 GLM 5 小时重置提醒。
- `zai本周 on` / `zai本月 off`：按周 / 月窗口控制提醒。
- `zai on` / `zai off`：开启 / 关闭 GLM 全部现有窗口提醒，`glm` 是 `zai` 的别名。
- 不加 `on` / `off` 时切换状态，如 `zai5`；明确开关可以重复发送而不反转状态。

这些开关只控制额度重置时的通知，不会重置平台额度。未取得额度数据的窗口不能操作。
不增加公网健康轮询，仍保留原有的进程退出自动恢复；主机断网或程序退出时无法接收指令。


### Kimi 账户凭据与独立运行

Kimi 登录凭据由本账户的 Kimi CLI 统一维护在 `~/.kimi-code`，
额度程序不另存一份，也不从飞书机器人读取 API Key。
`server.token` 仅用于访问本机 Kimi Web；平台登录凭据由 Kimi 自身管理。
飞书机器人恢复后也应继续复用同一账户服务，不另起 Kimi Web 或另存登录凭据。

若提示“登录已失效”，在桌面登录账户下运行 `kimi login` 完成授权，再刷新额度。
若没有 Kimi Web 实例，检查 `systemctl --user status kimi-code-web.service`；
已安装该服务时可运行 `systemctl --user enable --now kimi-code-web.service`。
此服务可独立运行，不需要启动飞书机器人。

### Grok

检测到官方 `grok` CLI 时自动加入；先在本机终端执行 `grok login`。
本项目只调用 `grok agent stdio` 的 `_x.ai/billing`，认证由 CLI 管理，
不读取登录凭据、不发起模型任务，每次查询结束即清理查询子进程。
可用 `GROK_BIN` 指定可执行文件，或在“管理额度来源”中开关。
显示服务端套餐用量，周期由起止时间计算（明确标记 weekly 时可回退周窗口）；
缺失百分比会报错，未知重置时间不推算。这里不是 xAI Console API 余额，
是否与 Grok Bot 共享额度以实际账户套餐为准。
ntfy 支持 `grok本周 off`、`grokbot off` 等提醒开关；不会重置平台额度。

### Gemini / Antigravity

Linux 下自动检测本账户 `~/.gemini/antigravity`，读取运行中 Antigravity 的本机只读用户状态接口，按服务端共享分组显示周额度和5小时额度。需保持 Antigravity 启动并已登录；无需另填 Google API Key。可在管理额度来源中关闭。此处不是 Gemini 网页或 AI Studio 额度；不累加可能共享的模型额度。使用 `RetrieveUserQuotaSummary` 返回的窗口周期，不从逐模型接口猜测。展开显示两组各两行，折叠保留两组周额度。

监控可先于 Antigravity 启动。检测到安装或已启用时，等待启动和登录期间每 5 秒自动探测，无需重启监控。Antigravity 每次查询完成后 5 秒再刷新（隐藏窗口时也保持），请求 `forceRefresh` 绕过本机服务缓存；其他来源保持原刷新频率。失败自动退避并标记旧数据。此为秒级轮询，上游记账延迟仍以服务端实际返回为准。

ntfy：`ag on/off` 控制全部 Antigravity 提醒；`gemini本周 on`、`gemini5 off`、`agclaude本周 on`、`agclaude5 off` 按组和窗口控制。`列表` 同时显示四个开关和命令帮助。未返回重置时间时显示“重置时间未知”，不推算不存在的倒计时。
