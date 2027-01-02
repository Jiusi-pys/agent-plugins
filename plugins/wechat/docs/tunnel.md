# ChatGPT 私有隧道

Ubuntu 使用 [OpenAI 官方隧道](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels) 主动向 OpenAI 发起 HTTPS 长轮询。收到工具请求后通过标准输入输出访问同机的 Beeper Personal。无需任何公网入站端口、Tailscale Funnel 或 8001 OAuth 服务。健康检查仅使用当前用户私有目录中的 Unix 套接字。原来的本地 HTTP 令牌和 Beeper 登录信息不交给 ChatGPT。

## 账户范围

该模式仅用于本人独享的个人组织和个人 ChatGPT 工作区。**所有能使用该隧道的人或服务都能调用相同的工具。** [stdio 不提供逐次用户认证](https://github.com/openai/tunnel-client/blob/master/docs/architecture.md#caller-identity-and-per-channel-server-authentication)。先检查现有成员、服务账号、API 密钥和关联的工作区。不要关联团队、发布插件给其他人或共享隧道。如果无法保证独享，请停止服务，采用带逐用户 OAuth 的部署。项目密钥的权限不能单独限制到某一条隧道。

1. 在 [Platform 隧道管理](https://platform.openai.com/settings/organization/tunnels) 选择本人个人组织并创建专用隧道 Beeper Personal。检查仅关联预期的个人组织和个人工作区，记下 Tunnel ID。管理隧道需要 Tunnels Read 和 Manage。
2. 在 [Platform API keys](https://platform.openai.com/settings/organization/api-keys) 创建独立运行密钥，仅允许 Tunnels Read 和 Use。不要使用管理密钥。具体权限见 [官方说明](https://github.com/openai/tunnel-client/blob/master/docs/permissions.md)。
3. 安装及本机验证可在准备凭据前完成。要求 Ubuntu x86_64 和已安装的 Beeper Personal。固定版本和 SHA-256 见 `src/beeper_personal/tunnel.py`。安装只写入用户目录，不会立即启动。

```bash
cd ~/projects/beeper-personal
scripts/tunnel.sh install
scripts/tunnel.sh check
```

`check` 使用临时假密钥和仅回环可达的模拟控制端，拉起已校验的官方客户端和本机实际 MCP，确认工具清单（启用微信时共 19 个）及 worker、sync 心跳，不会发消息。它不能证明实际工作区已连通。

## 连接和验收

在本人交互式终端执行下列命令。输入 Tunnel ID 和专用运行密钥时屏幕不会回显，核对权限后输入 YES。不要把密钥放入命令参数、聊天或代码仓库。

```powershell
ssh -t beeper@beeper-host /home/beeper/projects/beeper-personal/scripts/tunnel.sh connect write
```

凭据保存在 Ubuntu 的 `~/.config/beeper-personal/tunnel/runtime.key`，权限 600。profile.yaml 引用该文件。命令启用并启动 `beeper-personal-tunnel.service`，使用 systemd 用户服务常驻。一个隧道 ID 只能运行一个 stdio 客户端。切换只读模式或轮换密钥时分别使用 `connect read` 或 `connect write` 重新配置，检查成功后从 Platform 撤销旧密钥。

在 [ChatGPT 插件](https://chatgpt.com/plugins) 中添加自定义 MCP 服务器，使用“隧道”并选择对应的 ID。确认仅个人组织和个人工作区可用后，在该私有 stdio 连接上选择“无需身份验证”。这里由隧道权限保护访问，不使用额外的 MCP OAuth。请勿将这个设置用于公网地址。评估风险提示，只创建私人插件。安装后设置写操作逐次批准。发送或改期必须展示完整预览，由用户明确批准后调用 confirm_message。两步协议本身不能代替用户身份验证或客户端的批准机制。

在新对话中要求 @wechat 只读检查 beeper_status、archive_status。服务端核验命令如下。

```bash
cd ~/projects/beeper-personal
scripts/tunnel.sh status
systemctl --user is-active beeper-personal-tunnel.service
```

- poll_ok 与 child_running 均为 true 表示客户端当前成功轮询且子进程在运行。首次长轮询可等待几十秒。401、403 或 404 时核查 ID、权限和组织归属。
- ChatGPT 发现工具后检查 initialized 为 true，启用微信时，读写模式 tools 为 19、can_confirm 为 true，只读模式 tools 为 14。禁用微信时分别为 17 和 12。服务或子进程重启后需重新初始化。只看到 systemd active 或 readyz 成功不足以证明连接可用。
- 修改平台清单或重新登录 Beeper 后，重启 `beeper-personal-tunnel.service` 使其重新加载。若不再使用，执行 `scripts/tunnel.sh disable`，在 Platform 撤销密钥并移除隧道关联，在 ChatGPT 移除插件。停用不删除本地配置或取消此前已经确认的预约。
