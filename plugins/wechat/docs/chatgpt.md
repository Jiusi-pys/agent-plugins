# 可选的 HTTPS 和 OAuth 接入方式

当前使用 [官方私有隧道](tunnel.md)，无需运行本页命令。仅在决定另行对外提供 HTTPS 服务时参考本页。

本指南适用于单人部署。ChatGPT 通过 HTTPS 访问 Ubuntu 上的独立 MCP 入口，使用 [OAuth、PKCE 和动态客户端注册](https://developers.openai.com/plugins/build/auth)。此方案不使用 OpenAI API 密钥。只有 ChatGPT 发起的工具调用会返回相应数据，归档数据库仍在 Ubuntu。授权后模型可以按需读取已开放平台的会话、归档和发送记录，包括可能包含个人信息的消息。只安装到你自己的账户。不要分享配对码。

## 1. 安装仅本机监听的入口

确认已有 P2 和 P3 服务，所有命令在 Ubuntu 部署目录执行。下例使用当前节点的 Tailscale 域名，也可以用自己控制的 HTTPS 域名。仅运行 install 不会改动 DNS、Tailscale 策略或开启公网访问。

```bash
cd ~/projects/beeper-personal
origin=$(tailscale status --json | python3 -c 'import json,sys; print("https://"+json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')
scripts/remote.sh install "$origin" read
scripts/remote.sh status
scripts/remote.sh check --exercise
```

- `read` 在启用微信时发布 14 个查询工具。若确实需要写入，使用 `scripts/remote.sh install "$origin" write`。最多发布 19 个工具。禁用微信时两个跟进工具均不发布。读写模式下授权页仍可选只读。确认或取消任务需在 ChatGPT 侧开启逐次批准。发送和预约始终先展示完整预览，用户明确同意后再调用 `confirm_message`。
- 更换域名、切换读写模式时安装脚本撤销原授权。更改权限后在 ChatGPT 重新注册或重建插件，避免沿用旧客户端的权限范围。修改 networks 或重新登录 Beeper 后需重启远程进程。切换账号前先执行 `scripts/remote.sh revoke-all`。
- `check` 仅验证服务发现和拒绝未授权请求。`check --exercise` 在本机模拟 OAuth 配对、刷新、MCP 初始化、工具枚举、读取两个服务状态，以及撤销。会替换旧的**未使用配对码**，不要在本人配对过程中运行。此测试不会访问 ChatGPT 或发送消息。
- service 为 `beeper-personal-remote.service`，配置在 `~/.config/beeper-personal/remote.json`，独立授权库在 `~/.local/state/beeper-personal/oauth.sqlite3`。使用用户级 systemd 和 linger 保持后台运行。脚本不更改 Beeper 登录。

## 2. 启用一个 HTTPS 入口

仅对外转发到 `127.0.0.1:8001`，保留原始 Host、Authorization、Origin、查询参数和路径。必须同时支持 `/mcp`、`/.well-known/*` 和授权页面等根路径。TLS 在本机反向代理终止。关闭带查询参数、授权头和请求正文的访问日志。不要转发本机令牌入口 8000 或原生 API 23373。

使用 [Tailscale Funnel](https://tailscale.com/docs/features/tailscale-funnel) 时，先确认可以公开此节点域名和 OAuth 入口。Funnel 使互联网用户能访问授权页面和服务发现，读取消息仍须本人配对。Tailscale 默认的 Funnel 策略可能覆盖全部成员，启用前核对范围，优先限制到需要的节点。以下命令仅适用于没有现存 Serve 或 Funnel 映射的节点。

```bash
scripts/remote.sh funnel
tailscale funnel status
scripts/remote.sh check --public
```

按终端提示在自己的设备上完成 sudo 和 Tailscale 管理员授权。首次开通可能需要等待 DNS 与证书就绪。若已有自己的反向代理，跳过 funnel，按上面的转发要求设置后运行 `check --public`。该命令通过 HTTPS 检查发现、拒绝未授权访问、Host 以外的来源限制和隔离路径，不携带密钥。另从外网检查 `GET /mcp` 返回 401 且带有 `WWW-Authenticate`。只有外网 HTTPS 正常后再创建插件。

## 3. 创建并配对

1. 打开 [ChatGPT 插件页](https://chatgpt.com/plugins)，点击加号并选择添加自定义 MCP 服务器，名称为 Beeper Personal。以所在账户和工作区显示的功能为准。参阅 [官方连接指南](https://developers.openai.com/plugins/deploy/connect-chatgpt)。
2. 选择 URL，填写 `scripts/remote.sh status` 输出的完整 resource（以 `/mcp` 结尾）。选择 OAuth，使用动态客户端注册，无需填写本地令牌或 API Key。阅读风险说明后创建私人插件并连接。
3. 在自己的 SSH 终端运行 `scripts/remote.sh pair`。Windows 可直接使用下列命令。只在本人从 ChatGPT 刚打开的 HTTPS 授权页输入配对码，核对地址和权限后授权。配对码单次使用，10 分钟过期，授权页面的请求有效期为 5 分钟。

   ```powershell
   ssh -t beeper@beeper-host /home/beeper/projects/beeper-personal/scripts/remote.sh pair
   ```

4. 安装后在新对话中选择 `@Beeper Personal`，输入“只调用 beeper_status 和 archive_status，告诉我调度和归档是否在线，不要读取消息或发送内容”。检查返回的权限和工具数量，避免与旧的 Beeper 插件混淆。

授权仅接受 [ChatGPT 官方回调路径](https://developers.openai.com/plugins/build/auth)。授权码 60 秒且仅用一次。访问令牌 1 小时，有 offline_access 时签发 30 天刷新令牌，每次刷新都会更换。重复使用旧刷新令牌会撤销该次授权。登录凭据以摘要保存，授权记录按服务地址和客户端隔离。远程接口不接受 P2 静态令牌、查询串令牌或任意来源的浏览器请求。授权服务按单用户限流，公网流量异常时新配对可能暂时受限。

## 停用与排查

```bash
scripts/remote.sh status
systemctl --user status beeper-personal-remote.service
scripts/remote.sh revoke-all
# 仅在确认 443 是本项目独占的 Funnel 映射时执行
tailscale funnel status
sudo tailscale funnel --https=443 off
# 如使用自有代理，请移除对应转发
scripts/remote.sh disable
```

撤销立即阻止后续远程调用，已确认的预约仍由 P2 执行。在 ChatGPT 中移除插件不会取消任务。停用远程服务时同时关闭转发，防止端口被后续进程复用。如果突然无法配对，先核对 HTTPS 地址和 Host 是否一致、两端时钟、权限以及是否刚重新生成配对码。勿将含有 code、state 或令牌的 URL、请求头和页面截图交给他人。
