<div align="center">

# Claude Desktop Remote

**Continue your PC's Claude sessions from your phone**

A browser front-end for the Claude desktop App's Code sessions on Windows: follow live output, send the next message, stop a turn, start a new session.<br>
Your PC opens no inbound port; you reach it over HTTPS through a small relay VPS.

[![License: MIT](https://img.shields.io/badge/license-MIT-c96442.svg)](LICENSE)
![Platform](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-2b2520.svg)
![Python](https://img.shields.io/badge/python-3.9%2B-3776ab.svg)
![Dependencies](https://img.shields.io/badge/dependencies-none-2ea44f.svg)
[![CI](https://github.com/hdzwxd-prog/claude-desktop-remote/actions/workflows/ci.yml/badge.svg)](https://github.com/hdzwxd-prog/claude-desktop-remote/actions/workflows/ci.yml)

[中文](README.md) · [Deploy](#deploy) · [Security](docs/security.md) · [FAQ](#faq)

<img src="docs/images/hero.png" alt="Claude Desktop Remote in a desktop browser and on a phone" width="100%">

</div>

> [!NOTE]
> Community project, not affiliated with Anthropic and not an official feature. It drives the desktop App through Windows UI Automation and reads the App's local files, so App updates may require changes here. The UI text is currently Chinese.

## Features

| | |
|---|---|
| 🪟 **Same session as the App** | Messages are typed into the App itself and show up on the PC live; no forked transcript |
| 📋 **Same sidebar as the App** | Pinned, manual groups, folders, child sessions; running / awaiting you / unread dots |
| ⚡ **Live follow** | Running turns stream in; task list, recap card and compaction look like the App |
| ✍️ **Full composer** | Model, effort, permission mode, Ultracode; sending mid-turn queues for the next turn; paste images, upload files |
| 📶 **Weak-network friendly** | gzip, incremental fetches, retried sends delivered once; catches up after the phone sleeps |
| 📊 **Usage left** | A pill in the top bar shows how much of your plan limits is left (5-hour / weekly / per model); bars and reset times at the bottom of the sidebar, same numbers as the App's Settings › Usage |
| 📂 **File viewer** | Open or download files named in the chat (only paths that appear in that session) |
| 🔒 **Safe by default** | Every request on the public port needs a login; the PC only dials out; relay exposes 22/80/443 |
| 🧩 **Zero dependencies** | Python standard library + one HTML file; no admin rights |

## How it works

<img src="docs/architecture.svg" alt="Phone → relay (Caddy HTTPS) → ssh -R tunnel → claude_remote.py on the PC → Claude desktop App" width="100%">

- **claude_remote.py** reads transcripts in `~/.claude/projects` and the App's sidebar data, and serves the page and API on two loopback-only ports: `8787` for the PC itself (no login) and `8788` for the internet (login on every request).
- **Sending**: App sessions are driven by `app_drive.ps1` (UI Automation: select the session, type, press Send). CLI-only sessions use `claude -p --resume`.
- **supervisor.py** starts at logon (scheduled task, re-run every 5 min as a watchdog), keeps the server up and holds an `ssh -R` tunnel to the relay.
- **The relay** runs Caddy with automatic HTTPS and proxies to the tunnel port.

## Deploy

Requirements: Windows 10/11 with the Claude desktop App signed in; Python 3.9+ from python.org; a Linux VPS with a public IP (Ubuntu 22.04/24.04, the smallest size is enough). Sending needs the desktop to be rendered (see the [FAQ](#faq)).

**1. Tunnel key on the PC**

```powershell
ssh-keygen -t ed25519 -N '""' -C claude-remote-tunnel -f $HOME\.ssh\claude_remote_tunnel
Get-Content $HOME\.ssh\claude_remote_tunnel.pub
```

**2. Relay** — copy `relay/setup-relay.sh` to the server:

```bash
sudo bash setup-relay.sh --pubkey "ssh-ed25519 AAAA... claude-remote-tunnel"   # optional: --domain remote.example.com
```

It installs Caddy, ufw, fail2ban and unattended upgrades, and creates `cdr-tunnel`, a user that can only open the one reverse port. It prints the `~/.ssh/config` block for the next step.

**3. PC** — add that block to `~/.ssh/config`, connect once to accept the host key (`ssh claude-relay` prints "This account is currently not available." — expected), then:

```powershell
git clone https://github.com/hdzwxd-prog/claude-desktop-remote
cd claude-desktop-remote
powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -RelayHost claude-relay
```

Open `https://<your domain>` and log in. On the PC itself: `http://127.0.0.1:8787`.

No relay? Install without `-RelayHost` and use `ssh -L 8788:127.0.0.1:8788 <pc>` from your own network or VPN.

## FAQ

**Sending fails (no-composer / App not answering).** UI Automation needs a rendered desktop. After a Remote Desktop disconnect (and possibly when locked) Chromium exposes no UI tree. Every failure happens before Send is pressed, so nothing is sent twice. Run `scripts\rdp-detach.cmd` to move the session to the console before leaving RDP, or `scripts\install-autodetach.ps1` (admin) to do it on every disconnect. The PC's monitor then shows the unlocked desktop.

**macOS / Linux?** Reading sessions and CLI sessions should work (untested); driving the App is Windows-only.

## Development

```powershell
python demo\make_demo.py
$env:CLAUDE_REMOTE_PROJECTS = "demo\data\projects"; $env:CLAUDE_REMOTE_APP_DATA = "demo\data\app"
python src\claude_remote.py
```

Environment: `CLAUDE_REMOTE_PORT`, `CLAUDE_REMOTE_PUBLIC_PORT` (0 = off), `CLAUDE_REMOTE_PROJECTS`, `CLAUDE_REMOTE_APP_DATA`, `CLAUDE_REMOTE_UPLOADS`, `CLAUDE_REMOTE_USAGE_PROXY` (proxy for api.anthropic.com used by the usage indicator; empty = system proxy, `off` = disabled).

The usage indicator reads your plan usage with this PC's Claude Code CLI login (`~/.claude/.credentials.json`). When the token has expired it runs `claude auth status` so the CLI refreshes its own login; the server never refreshes or logs the token.

## License

[MIT](LICENSE). "Claude" is a trademark of Anthropic, used here only to name what this tool works with.
