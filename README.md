# me —— 每个人的数字分身

**中文** | [English](README.en.md)

me 替你盯着企业微信、邮件和会议：看出哪些是要你回的话、要你办的事，拟好回复、把事办到只差你点一下；
你点过的、改过的、驳回的，它都记下来，下次照着办。跑熟了的那类活，你可以放手让它自己办。

它常驻在你自己的电脑上，底层是 [Claude Agent SDK](https://docs.claude.com/en/api/agent-sdk/overview)，
架构照 Anthropic 的《Building always-on agents》和《The components of agent memory》两篇文章搭。

![me 架构](docs/img/architecture.svg)

## 它能做什么

- **分拣**：新消息进来，模型判断是要回的话、要办的事、还是只是知道一下；同一件事在不同会话里的说法并成一件。
- **办事**：在网页上点「去办」，它开一个办理对话，用浏览器、命令行和你配好的工具去做；每一步都过权限规则，
  对外发消息、改线上系统这类事停下来等你点头，你可以改了再批。
- **等人、跟进**：在等别人回复的事，对方一回就接着办；到点没回，它自己设的定时器会叫醒它去催。
- **记忆**：办事时随手记下人、做法、坑和你的纠正；每天夜里整理一次（核对、合并、去掉过时的），
  每次整理都留版本，可以看改了什么、一键退回。
- 在「设置 → 规则」用自己的话写下怎么处理消息，逐条选择是否允许自动回复。关闭时仍能拟稿、记录或办事，自动办事由「权限」控制。点击规则下方的时间可查看执行记录。
- **技能**：一类活一个 Markdown 文件，写着什么情况算这类活、怎么做、有哪些规则；你驳回或改过的地方会变成规则提议，你点了才写进去。
- **放权**：某类活连续 10 次原样采纳，会出现「以后这类直接办」按钮；点了它就能自己开办这类活（对外发消息仍要过规则）。
- **定时任务**：每天、每周固定的活，写清楚做什么、几点，到点它自己去办。
- **网站账号**：存好账号，办事时登录过期了程序替你登录；密码不给模型看，要验证码的还是请你来。
- **提醒有分寸**：只在「等你批准」和「出错了」时推送，其余的进每天的日报。

## 怎么运作

```
拉取器（企微 / 邮件 / 会议）、网页按钮、你的答复
        ↓
   事件收件箱 → worker → 一次 run（Agent SDK 会话，新开或接着上次）
                          ├ 读：CLAUDE.md（你的指令）+ 记忆索引 + 这件事的进度 + 最近告诉过你的
                          ├ 工具：发消息、设定时器、写进度、记忆、浏览器、命令行……
                          ├ 权限：allow / ask / deny 规则 → 自动模式分类器 → 等你批准
                          └ 结束：发件箱（发消息 / 提醒你）/ 不说话 / 等你批准
每夜一次：整理记忆（对照当天的办理记录纠错、合并、整理索引、补进度）
```

详细设计见 [docs/ALWAYS-ON.md](docs/ALWAYS-ON.md)，所有拍过板的决定见 [DESIGN.md](DESIGN.md)。

## 快速开始

需要：macOS（后台服务用 launchd）、Python 3.11+、[uv](https://docs.astral.sh/uv/)、
可用的 Claude、Codex 或 WorkBuddy Code 账号。

```bash
git clone https://github.com/fangsaturday6/digital-me.git
cd digital-me
uv sync
```

开通一个人（`alice` 是目录名，只能用英文字母、数字、下划线和短横线）：

```bash
.venv/bin/python -m core --user alice init --me 爱丽丝 --at @爱丽丝
```

会生成 `users/alice/`：`config.toml`（来源、端口、凭证文件路径）、`profile.md`（身份、说话方式、红线）、
`cards/`（技能）、`memory/`（记忆）、`launchd/`（后台服务的配置）。

先在前台跑起来看看：

```bash
.venv/bin/python -m core --user alice serve
```

浏览器打开 `config.toml` 里写的端口（例如 `http://127.0.0.1:8766/`）。密钥、授权码在页面的「设置」里填，
存在 `~/.config/me/<用户>.env`（权限 0600），不会进仓库，也不会回显到页面上。

给不写代码的人用：`.venv/bin/python -m core start`，浏览器会打开开通页，填云坊 Key 就建好，再选模型（Claude、Claude 密钥、Codex 或 WorkBuddy）。

**WorkBuddy** 在「设置 → 模型」里选。点「安装」会通过 npm 安装[腾讯官方 CLI](https://www.codebuddy.cn/docs/cli/quickstart)，电脑上需要先有 Node.js 和 npm。已安装的点「登录」，在终端选择国内站（Chinese Site），用有 CLI 权限的 WorkBuddy 账号登录。回到 me 选中 WorkBuddy 后，会消耗少量积分验证一次，通过才切换。可随时选回 Codex。

默认使用 CLI 的模型。如需指定，在个人 `config.toml` 的 `[workbuddy]` 下填 `model = "模型 ID"`。工具仍走 me 的授权规则。macOS 上的命令执行借用本机 Codex 的沙箱，没有可用的 Codex CLI 时不开放命令工具。

**Windows**：`python packaging/windows/build.py` 打出 `dist/me-windows-<日期>.zip`，对方解压后双击「安装.cmd」，不用先装别的。
Windows 上办理对话暂时不能运行命令（Claude 的命令沙箱不支持 Windows）。

要常驻后台，把 `users/alice/launchd/` 下的 plist 拷到 `~/Library/LaunchAgents/` 再 `launchctl load`。

## 消息来源

在 `users/<人>/config.toml` 的 `sources` 里启用，每个来源是 `core/connectors/` 下的一个文件：

| 来源 | 怎么读 | 怎么发 |
|---|---|---|
| `wecom` 企业微信 | 企业微信会话存档（经公司网关） | WAS 发送服务，用本人自己的企微 |
| `mail` 邮件 | 主邮箱用 IMAP，个人 Outlook 用 Chrome 网页或 Microsoft Graph，均不改变已读状态 | 主邮箱用 SMTP，Outlook 网页手动发送或通过 Graph 回复 |
| `meetings` 会议 | 本机会议记录的逐句对话 | 不发 |
| `buyer` 采购数字人 | 本机接口 | 不发 |

企业微信这一路是按作者公司的内部网关写的，换成你自己的环境要改 `core/connectors/wecom.py` 和
`core/templates/config.toml` 里的地址。加一个新来源：照 `core/connectors/base.py` 写一个类，
在 `core/connectors/__init__.py` 的 `REGISTRY` 里登记一行。

### 主邮箱的附件和图片

工作台在邮件正文下显示本地图片和附件下载链接。分拣和办理时，AI 可以读取这封信的附件、正文内嵌图及 Office 文件内的图片。原件存在个人数据目录的 `media/mail/`，不自动加载外链图片，不运行宏。文件内容可能交给当前模型，图片和二进制原件不做文字打码。

支持 PNG、JPEG、GIF、WebP、文本及常见 Office、PDF 文件。XLSX、XLSM、DOCX、PPTX 会尝试提取文字，文字 PDF 需要本机有 `pdftotext`。扫描 PDF 和老版 Office 文件可能只有原件。单封邮件含编码最多 30 MB，单个文件最多 20 MB，每封最多 24 项，含内嵌图合计最多 40 MB。超限或无法读取时会提示原因。

### 同时使用主邮箱和个人 Outlook

在自己电脑的「设置 → 账号 → Outlook 邮箱 → 添加」中连接。原来的「邮箱」仍是主邮箱。

**使用已登录的 Chrome（Mac）**。在日常 Chrome 打开 [Outlook 收件箱](https://outlook.live.com/mail/)，保持文件夹栏展开，点「连接当前 Chrome」。若浏览器尚未开放调试入口，按提示到 `chrome://inspect/#remote-debugging` 设置。Chrome 的授权覆盖整个浏览器会话，可能访问其他网站和登录数据。me 只对 Outlook 邮件页执行读取脚本，不导出 Cookie 或保存浏览器令牌。暂停或断开 Outlook 会释放连接，重启 Chrome 或 me 后需要重新连接。

网页模式读取最近 3 天内可见会话的最新邮件，每个列表最多检查 100 条。me 会在临时后台页用 Outlook 自带的下载功能取得原信，提取正文、附件和内嵌图。正文最多保留 20 万字符，链接会被遮盖。附件范围和大小限制与主邮箱相同，不自动加载外链图片。滚动位置、折叠会话、语言和网页改版可能影响读取。

在「设置 → 账号 → Outlook 邮箱」点「立即同步」，最近的来信可点「查看原文」。每轮最多尝试下载 5 封，待补全的邮件标为「仅摘要」，自动重试。新信取得原文后才交给当前模型整理和拟稿。系统会尝试过滤验证码和登录链接，自动通知不触发办理。已有摘要补全后保留处理状态。回复时点「复制并打开 Outlook」，核对原信后粘贴发送。

**可选的 Microsoft Graph 接入**。需要独立的微软应用授权。

1. 首次部署需在有注册权限的 [Microsoft Entra 目录](https://learn.microsoft.com/zh-cn/entra/identity-platform/quickstart-register-app)注册支持个人 Microsoft 帐户的应用。目录可以由部署者管理，使用者只需要应用程序（客户端）ID。
2. 在「身份验证」中添加「移动和桌面应用程序」，重定向 URI 填 `http://localhost/outlook/callback`。本机运行时自动带上工作台端口，微软对 [localhost 的端口](https://learn.microsoft.com/zh-cn/entra/identity-platform/reply-url#localhost-exceptions)允许动态匹配。
3. 选择 Microsoft Graph 委托权限 `User.Read`、`Mail.Read`、`Mail.Send`。me 还会请求 `offline_access` 来续期。在工作台填应用 ID，或在个人 `config.toml` 的 `[outlook]` 下设置 `client_id`。无需客户端密钥。
4. 点「登录微软账号」，选择个人邮箱并授权。首次同步最近 3 天的收件箱和已发送邮件。邮件正文会交给当前模型整理、拟稿，附件只标记有无。系统会尝试跳过群发、自动通知和验证码邮件。

Outlook 的草稿由本人确认后发送，个人待办手动开办。暂停同步时也停用该账户发信。账号切换或断开后，旧邮件不会借用主邮箱发出。个人邮件不会作为公司审批依据，相关提醒只留在本机。两个邮箱共用当前工作台的本地数据库、日报和记忆。

Graph 刷新令牌保存在 `~/.config/me/<用户>.outlook.json`，macOS 文件权限为 0600。断开连接会移除本机令牌并保留历史。如需撤销微软端许可，在[微软账号应用管理](https://account.live.com/consent/Manage)中移除应用。

## 安全

- **权限规则**：每人一份 `users/<人>/claude/permissions.json`，写法同 Claude Code 的 allow / ask / deny，
  另有 `Browser(site:域名)`（在这个网站上操作浏览器）和 `Start(技能)`（这类活可以自己开办）。
  默认禁止读写 `~/.ssh`、`~/.aws`、`~/.config/me` 和各人的数据库。
- **凭证不给模型**：要用密钥的服务都包成进程内工具，密钥只在后台进程里，模型的命令行拿不到。
- **打码**：送给模型之前先给密钥、手机号打码，可以在 `config.toml` 的 `[mask] extra` 里加规则。
- **对外的事要你点头**：办理对话中发给公司外的人、改线上系统或碰钱，仍需你批准。若在个人配置的 `[wecom]` 下设置 `external_auto_reply = true`，允许自动回复的规则命中时，外部私聊和外部群直接 @ 本人的消息也能自动回复。

## 目录

```
core/              框架：事件收件箱、分拣、办理、权限、记忆、发件箱、网页
core/connectors/   消息来源
core/webui/        工作台页面（单个 HTML 文件）
core/templates/    开通新用户用的模板
client/            macOS 小客户端（把工作台包成一个 App）
packaging/         Windows 安装包
tests/             测试
docs/              设计文档和各阶段的实施计划
users/<人>/        每个人的配置、档案、技能、记忆和数据（不进仓库）
```

## 开发

```bash
uv sync
.venv/bin/python -m pytest -q
```

欢迎提 issue 和 pull request，见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 许可

[MIT](LICENSE)：随便用、随便改、随便发，保留版权声明就行。
