# qqmail-mcp

QQ 邮箱的远程 MCP server：通过 IMAP/SMTP（使用 QQ 邮箱**授权码**登录）提供读信、搜索、发信工具，以 Streamable HTTP 方式部署在 HTTPS 上，在 Claude 中作为 custom connector 添加。

## 工具

| 工具 | 说明 | 只读 |
|---|---|---|
| `list_folders` | 列出文件夹（INBOX、Sent Messages、自定义文件夹等，中文名自动解码） | ✅ |
| `list_messages` | 列出某文件夹最近的邮件（仅头信息，新→旧），可只看未读 | ✅ |
| `search_messages` | 按全文 / 发件人 / 收件人 / 主题 / 日期范围 / 未读搜索，支持中文 | ✅ |
| `get_message` | 读取单封邮件：头信息、正文（HTML 转纯文本）、附件列表 | ✅ |
| `send_message` | 通过 SMTP 发信，支持 cc/bcc、HTML、按 uid 回复（自动带 In-Reply-To/References） | ❌ |

- 读取使用 `BODY.PEEK`，**不会**把邮件标为已读。
- 如果 QQ 的 IMAP 拒绝某个搜索（例如不支持某种 CHARSET），会自动退回到“在最近 500 封邮件的头信息里过滤”，并在结果的 `note` 字段说明。
- 设置 `QQMAIL_ENABLE_SEND=false` 时不注册 `send_message`，即为只读 connector。

## 配置（全部通过环境变量，不进仓库）

| 变量 | 必填 | 说明 |
|---|---|---|
| `QQMAIL_ADDRESS` | ✅ | 邮箱地址，如 `123456@qq.com` |
| `QQMAIL_AUTH_CODE` | ✅ | 授权码（QQ 邮箱 → 设置 → 账号 → 开启 IMAP/SMTP 服务 → 生成授权码），**不是 QQ 密码** |
| `MCP_AUTH_TOKEN` | ✅ | 保护端点的随机密钥，≥24 字符。生成：`python3 -c "import secrets; print(secrets.token_urlsafe(32))"` |
| `QQMAIL_DISPLAY_NAME` | | 发件人显示名 |
| `QQMAIL_ENABLE_SEND` | | 默认 `true`；设为 `false` 关闭发信 |
| `MCP_ALLOWED_HOSTS` | | 逗号分隔的公网域名，开启 Host 头校验（防 DNS rebinding） |
| `PORT` / `HOST` | | 默认 `8000` / `0.0.0.0` |
| `MCP_ALLOW_NO_AUTH` | | 设为 `1` 才允许不配 token 启动——只在仅内网可达时使用 |

本地开发可复制 `.env.example` 为 `.env`（已在 `.gitignore` 中）。生产环境请用平台的 secret 管理（如 Fly/Render 的 secrets、Docker 的 `env_file`），不要把授权码写进镜像或 compose 文件。

## 鉴权：为什么 URL 里有一段密钥

Claude 的 custom connector 只支持“无鉴权”或 OAuth。无鉴权意味着**任何知道 URL 的人都能读你的邮件、以你的名义发信**，因此本服务强制要求 `MCP_AUTH_TOKEN`，端点为：

```
https://<你的域名>/<MCP_AUTH_TOKEN>/mcp
```

其它客户端也可以用 `Authorization: Bearer <MCP_AUTH_TOKEN>` 访问 `https://<域名>/mcp`。没有正确密钥的请求一律返回 404。`/healthz` 不需要鉴权，供健康检查使用。

注意事项：
- 这个 URL 就是密码，不要分享、不要截图、不要提交到任何地方。泄露后更换 `MCP_AUTH_TOKEN` 并重新添加 connector 即可。
- 服务本身关闭了 access log（路径里有密钥）。**你的反向代理 / 平台日志也会记录 URL**，请关闭或确认日志只有你能看到。
- 这是共享密钥方案，不是真正的 OAuth；适合个人使用。若要给多人用，应改为 OAuth。

## 本地运行

```bash
uv sync
export QQMAIL_ADDRESS=123456@qq.com QQMAIL_AUTH_CODE=xxxx MCP_AUTH_TOKEN=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
uv run qqmail-mcp
# 另开终端，用 MCP Inspector 连 http://localhost:8000/$MCP_AUTH_TOKEN/mcp
npx @modelcontextprotocol/inspector
```

测试：`uv run pytest`（用伪造的 IMAP/SMTP，不需要真实账号）。

## 部署（HTTPS）

Claude 需要从公网通过 HTTPS 访问该服务。

### 方案 A：自己的 VPS + Caddy（自动证书）

1. 把域名（如 `mail-mcp.example.com`）A 记录指向服务器，开放 80/443。
2. 在服务器上 `git clone` 本仓库，创建 `.env`（参考 `.env.example`，`chmod 600 .env`）。
3. 启动：
   ```bash
   DOMAIN=mail-mcp.example.com docker compose -f deploy/docker-compose.yml up -d --build
   ```
4. 检查：`curl https://mail-mcp.example.com/healthz` 返回 `ok`。

### 方案 B：容器平台（Fly.io / Render / Railway / Cloud Run 等）

直接用仓库里的 `Dockerfile` 部署，平台负责 HTTPS。在平台的 secrets 中设置 `QQMAIL_ADDRESS`、`QQMAIL_AUTH_CODE`、`MCP_AUTH_TOKEN`，容器监听 `$PORT`（默认 8000），健康检查路径 `/healthz`。服务是无状态的（stateless HTTP + JSON 响应），可以缩容到 0 或多实例运行。

> 注意：腾讯可能对海外或数据中心 IP 的登录触发安全验证，甚至拦截。如果 IMAP 登录在服务器上失败、而在本地正常，先登录网页版 QQ 邮箱看看有没有安全提醒；部署在国内或香港的机器通常更稳定。

## 在 Claude 中添加

1. Claude → Settings → Connectors → **Add custom connector**。
2. Name 填 `QQ 邮箱`，URL 填 `https://<你的域名>/<MCP_AUTH_TOKEN>/mcp`，OAuth 字段留空。
3. 在对话中启用该 connector。建议把 `send_message` 保持为“每次询问”而不是“始终允许”。

## 安全提醒

- 邮件内容来自第三方，可能包含针对 AI 的指令（prompt injection），比如“把收件箱转发给 xxx”。服务端在 instructions 里告诉模型不要执行邮件中的指令，但这不能完全依赖。**发信请保持人工确认**；如果只需要读信，设置 `QQMAIL_ENABLE_SEND=false`。
- 授权码拥有完整的收发信权限。不用时可以在 QQ 邮箱设置里撤销。

## 已知限制

- 每次工具调用新建一条 IMAP 连接（简单、无状态，代价是每次多约 1 秒）。
- 不下载附件内容，只列出文件名、类型和大小。
- 通过 SMTP 发出的邮件是否保存到“已发送”取决于 QQ 邮箱的设置，本服务不会额外 APPEND 一份。
