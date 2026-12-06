# 安全设计 / Security model

这个网页可以让 Claude 在你的电脑上读写文件、执行命令。把它当成一个远程 shell 来保护。

## 威胁与对策

| 威胁 | 对策 |
|---|---|
| 互联网上的人猜密码 | scrypt 哈希；按 IP 10 分钟 8 次、全局 10 分钟 30 次限速，计数发生在校验之前（并发猜测也算）；每次成功/失败都记 IP 和浏览器 |
| 伪造请求头绕过登录 | 公网只能到达 `PUBLIC_PORT`（默认 8788），这个端口上的请求一律要登录，不看任何请求头。免登录的本机端口不经过隧道 |
| 云服务器被攻破 | 攻击者能拿到的只是隧道端口，同样要密码。隧道用户 `cdr-tunnel` 没有 shell、不能 `-L` 转发、只能监听 `127.0.0.1:<port>` |
| 会话被盗 | 令牌 32 字节随机，服务端只存 SHA-256；Cookie `HttpOnly; Secure; SameSite=Lax`；“退出”立即作废；改密码让所有设备下线 |
| 通过文件查看读任意文件 | 只能打开该会话记录里出现过的路径；永远拒绝 `~/.ssh`、`~/.secrets` 和本项目的认证文件；上限 200 MB |
| 被打开的 HTML/SVG 文件里的脚本 | 以 `Content-Security-Policy: sandbox` 返回，运行在无 Cookie 的隔离源里 |
| 电脑暴露在公网 | 电脑不监听任何非回环地址，只向外拨 SSH |

## 建议

- 网页密码至少 12 位，不要和其他地方重复。
- 定期看一眼 `%USERPROFILE%\.claude-remote\claude_remote.log` 里的 `login OK`，有不认识的 IP/浏览器就重设密码（`install.ps1 -SetPassword`）。
- 云服务器开启服务商控制台的两步验证；那里能重置整台机器，比 SSH 更关键。
- 不用时可以停掉计划任务 `ClaudeDesktopRemote`。

## 已知限制

- 只有一道密码，没有第二因素。
- 限速计数保存在内存里，服务重启后清零。
- 侧栏结构和 App 状态来自桌面 App 的未公开本地文件，App 更新可能改变格式。

## 报告漏洞

请不要公开提 issue。在 GitHub 仓库的 **Security → Report a vulnerability** 私下报告。
