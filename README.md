<div align="center">

# Claude Desktop Remote

**在手机上继续你电脑里的 Claude 会话**

把 Windows 上 Claude 桌面 App（Code 标签）的会话搬到浏览器里：看实时输出、接着发消息、停止、开新会话。<br>
电脑不开任何入站端口，经一台小云服务器 + HTTPS 访问。

[![License: MIT](https://img.shields.io/badge/license-MIT-c96442.svg)](LICENSE)
![Platform](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-2b2520.svg)
![Python](https://img.shields.io/badge/python-3.9%2B-3776ab.svg)
![Dependencies](https://img.shields.io/badge/dependencies-none-2ea44f.svg)
[![CI](https://github.com/hdzwxd-prog/claude-desktop-remote/actions/workflows/ci.yml/badge.svg)](https://github.com/hdzwxd-prog/claude-desktop-remote/actions/workflows/ci.yml)

[English](README.en.md) · [部署](#部署) · [安全](docs/security.md) · [常见问题](#常见问题)

<img src="docs/images/hero.png" alt="桌面浏览器与手机上的 Claude Desktop Remote" width="100%">

</div>

> [!NOTE]
> 这是社区项目，与 Anthropic 无关，也不是官方功能。它通过 Windows UI 自动化操作桌面 App，并读取 App 的本地文件；App 更新后可能需要跟着调整。

## 特点

| | |
|---|---|
| 🪟 **和桌面 App 是同一个会话** | 消息由 UI 自动化直接打进 App，电脑屏幕上同步可见；不另开分支、不丢上下文 |
| 📋 **侧栏和 App 一致** | 置顶、手动分组、按文件夹分组、子会话；运行中 / 等你回复 / 未读状态点 |
| ⚡ **实时跟随** | 运行中的轮次逐条推送；任务列表、小结卡、压缩折叠和 App 一样显示 |
| ✍️ **完整的输入** | 选模型、推理强度、权限模式、Ultracode；运行中发送会排到下一轮；粘贴图片、上传文件 |
| 📶 **弱网友好** | gzip、增量拉取、断线自动重发且只送达一次；手机锁屏回来自动对齐最新状态 |
| 📊 **额度剩余** | 顶栏显示套餐额度还剩多少（5 小时 / 每周 / 分模型），侧栏底部有进度条和重置时间；数据与 App「设置 › 用量」一致 |
| 📂 **看文件** | 对话里提到的文件可直接打开预览或下载（只限该会话出现过的路径） |
| 🔒 **默认安全** | 公网端口每个请求都要登录；电脑只向外拨 SSH；云端只开 22/80/443 |
| 🧩 **零依赖** | 纯 Python 标准库 + 一个 HTML 文件；无需管理员权限 |

<table>
<tr>
<td width="33%"><img src="docs/images/phone-running.png" alt="手机上跟随运行中的会话"></td>
<td width="33%"><img src="docs/images/phone-sidebar.png" alt="手机上的侧栏"></td>
<td width="33%"><img src="docs/images/login.png" alt="登录页"></td>
</tr>
<tr align="center"><td>运行中实时跟随</td><td>侧栏与 App 一致</td><td>公网入口登录</td></tr>
</table>

## 工作原理

<img src="docs/architecture.svg" alt="架构：手机 → 云服务器 Caddy HTTPS → ssh -R 隧道 → 电脑上的 claude_remote.py → Claude 桌面 App" width="100%">

- **claude_remote.py** 读 `~/.claude/projects` 里的会话记录和桌面 App 的侧栏数据，提供网页和 API。它开两个只绑定 `127.0.0.1` 的端口：`8787` 给电脑本机用，免登录；`8788` 给公网用，每个请求都要登录。
- **发消息**：桌面 App 的会话由 `app_drive.ps1` 通过 UI Automation 在 App 里选中会话、输入、点发送；纯命令行会话用 `claude -p --resume`。
- **supervisor.py** 由计划任务在登录时启动、每 5 分钟补一次。它守护服务进程，并保持一条到云服务器的 `ssh -R` 反向隧道。
- **云服务器** 上的 Caddy 自动申请 HTTPS 证书，把请求转给隧道端口。

## 部署

### 需要

- Windows 10/11，已安装并登录 Claude 桌面 App（Code 标签可用）
- Python 3.9+（[python.org](https://www.python.org/downloads/windows/) 版本，不要用应用商店版）
- 一台有公网 IP 的 Linux 云服务器（1 核 512 MB 足够），Ubuntu 22.04/24.04
- 发送消息时，电脑桌面需要处于渲染状态：本机已登录；远程桌面断开时用 `scripts\rdp-detach.cmd`，详见[常见问题](#常见问题)

### 1. 在电脑上生成隧道钥匙

```powershell
ssh-keygen -t ed25519 -N '""' -C claude-remote-tunnel -f $HOME\.ssh\claude_remote_tunnel
Get-Content $HOME\.ssh\claude_remote_tunnel.pub
```

### 2. 配置云服务器

把仓库里的 `relay/setup-relay.sh` 传到服务器，用上一步的公钥运行：

```bash
sudo bash setup-relay.sh --pubkey "ssh-ed25519 AAAA... claude-remote-tunnel"
# 有域名就加 --domain remote.example.com；没有就自动用 <IP>.sslip.io
```

它会装好 Caddy（自动 HTTPS）、防火墙、fail2ban 和自动安全更新，并建一个只能开这一个隧道端口的用户 `cdr-tunnel`。最后会打印下一步要用的 SSH 配置。

### 3. 在电脑上安装

把脚本打印的配置加到 `~/.ssh/config`，先手动连一次，确认服务器指纹：

```powershell
ssh claude-relay   # 显示 "This account is currently not available." 并断开，属正常
```

然后安装（会让你设置网页密码，至少 12 位）：

```powershell
git clone https://github.com/hdzwxd-prog/claude-desktop-remote
cd claude-desktop-remote
powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -RelayHost claude-relay
```

打开 `https://<你的域名>`，登录即可。电脑本机也可以直接开 `http://127.0.0.1:8787`。

<details>
<summary>只在局域网或自己的 VPN 里用，不要云服务器</summary>

不加 `-RelayHost` 安装即可。别的设备用 SSH 端口转发访问：`ssh -L 8788:127.0.0.1:8788 <电脑>`，再打开 `http://127.0.0.1:8788`（仍需密码）。

</details>

<details>
<summary>改密码 / 卸载 / 日志</summary>

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -RelayHost claude-relay -SetPassword   # 改密码，所有设备需重新登录
powershell -ExecutionPolicy Bypass -File scripts\uninstall.ps1 [-KeepData]
Get-Content $HOME\.claude-remote\claude_remote.log -Tail 30   # 也有 supervisor.log
```

</details>

## 安全

这个网页能在你的电脑上让 Claude 执行命令，请按服务器密码的标准对待它。设计要点（详见 [docs/security.md](docs/security.md)）：

- 公网流量只能到达 `8788`，那里每个请求都要登录，与请求头无关；免登录的 `8787` 从公网不可达。
- 密码以 scrypt 哈希保存；登录令牌只存 SHA-256；Cookie 为 `HttpOnly; Secure; SameSite=Lax`。
- 登录失败按 IP 和全局两级限速，并发猜测也会计数。日志记录每次登录的 IP 和浏览器。
- 电脑不开入站端口。隧道用户在云服务器上没有 shell，只能监听那一个回环端口。
- 文件查看只限该会话记录里出现过的路径，且排除 `~/.ssh`、`~/.secrets` 和本项目的认证文件。

## 常见问题

<details>
<summary>发送失败，提示 App 没响应 / no-composer</summary>

UI 自动化需要桌面在渲染。远程桌面断开后（锁屏时可能也一样），Chromium 不再提供界面树，发送会失败；失败都发生在点“发送”之前，所以不会误发。远程桌面用户可以运行 `scripts\rdp-detach.cmd`，把会话移到本机控制台后再断开；或者用 `scripts\install-autodetach.ps1`（需管理员）让它在断开时自动执行。注意：移到控制台后，电脑显示器会显示未锁定的桌面。

</details>

<details>
<summary>手机上看到的和电脑不一样</summary>

页面每 8 秒对一次侧栏，打开的会话记录有变化就自动重载。如果一直不对，下拉刷新一次；仍不对，请把 `claude_remote.log` 末尾附到 issue 里。

</details>

<details>
<summary>支持 macOS / Linux 吗？</summary>

读会话、看输出、命令行会话续写在其他系统上原则上可用（未测试）。操作桌面 App 的部分依赖 Windows UI Automation，目前只支持 Windows。

</details>

<details>
<summary>界面是中文的</summary>

目前界面文字是中文。欢迎提交多语言 PR。

</details>

## 本地开发

```powershell
python demo\make_demo.py                       # 生成假会话数据（不读你的真实会话）
$env:CLAUDE_REMOTE_PROJECTS = "demo\data\projects"
$env:CLAUDE_REMOTE_APP_DATA = "demo\data\app"
python src\claude_remote.py                    # http://127.0.0.1:8787
```

截图就是这样生成的。环境变量：`CLAUDE_REMOTE_PORT`、`CLAUDE_REMOTE_PUBLIC_PORT`（0 关闭）、`CLAUDE_REMOTE_PROJECTS`、`CLAUDE_REMOTE_APP_DATA`、`CLAUDE_REMOTE_UPLOADS`、`CLAUDE_REMOTE_USAGE_PROXY`（额度指示访问 api.anthropic.com 用的代理；留空走系统代理，`off` 关闭）。

额度指示用本机 Claude Code CLI 的登录（`~/.claude/.credentials.json`）读取用量；令牌过期时调用 `claude auth status` 让 CLI 自己刷新，服务本身不刷新、不记录令牌。

## 许可

[MIT](LICENSE)。“Claude” 是 Anthropic 的商标，本项目仅用于说明兼容对象。
