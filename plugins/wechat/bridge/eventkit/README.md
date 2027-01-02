# Apple 提醒事项桥 0.2.0

已配对的 Mac 可以在系统默认提醒清单中创建用户刚刚逐条确认的提醒。每条包含标题、到期时间和一个定时闹钟。Mac 只核验刚创建的记录，不枚举用户已有提醒。既有微信跟进、模拟到期和发送队列均不会触发真实创建。没有远程创建接口，也不提供修改、删除或完成回传。

## 配对和升级

Ubuntu 仅绑定配置指定的 Tailscale IPv4 地址和 18766 端口。服务检查 Mac 来源地址、HTTPS 与配对令牌。Mac 通过系统 curl 使用私有 CA，禁止跳转和代理，凭据由标准输入传递。Ubuntu 私有配置 `~/.config/beeper-personal/eventkit.json` 包含 `local`、`peer`、`token`。Mac 私有配置 `~/Library/Application Support/WeChatReminderBridge/pair.json` 包含原有 `endpoint`（路径仍为 `/v1/preview`）、`token` 和 `anchor`（专属 CA 的 DER 证书经 Base64 编码）。本地生成配对材料，通过已验证的通道传递。两个配置只允许当前用户读取，签发私钥仅留 Ubuntu。

1. 先将 Ubuntu 项目的 `bridge/eventkit/` 与 `src/beeper_personal/apple_actions.py` 一起更新到 `~/projects/beeper-personal/`，保留目录结构。使用以下命令启用服务。已有 0.1 客户端继续使用只读统计。

   ```sh
   cd "$HOME/projects/beeper-personal"
   mkdir -p "$HOME/.config/systemd/user"
   install -m 600 bridge/eventkit/beeper-personal-eventkit.service "$HOME/.config/systemd/user/"
   systemctl --user daemon-reload
   systemctl --user enable beeper-personal-eventkit.service
   systemctl --user restart beeper-personal-eventkit.service
   ```

2. Mac 需要 macOS 14 或以上及 Xcode 命令行工具。将 `Bridge.swift`、`Info.plist` 和 `*-mac.sh` 传到当前桌面用户的 `~/Library/Application Support/WeChatReminderBridge/build/`。在该用户会话中构建并升级。首次安装最后一行改用 `bash install-mac.sh`。

   ```sh
   cd "$HOME/Library/Application Support/WeChatReminderBridge/build"
   bash build-mac.sh
   bash upgrade-mac.sh
   ```

   升级程序检查原应用签名、标识和登录项，备份应用到 `previous.*`，只退出预期路径的旧程序，替换并启动新版。保留原配对、登录项和本地防重目录。临时签名变化可能需要在系统设置重新允许提醒事项完整访问。回滚时先退出菜单栏应用，用备份恢复同一路径的旧应用并打开。不要删除 `attempts`、`pending-receipt.json` 或 Ubuntu 的 `eventkit/actions.sqlite3`。

3. 菜单栏显示清单统计和私网状态。Ubuntu `apple_status(data)` 中 `fresh` 只代表六分钟内有统计，`ready` 才表示有已授权、默认清单可写的实时连接。旧桥、Mac 睡眠、断网、未授权或没有可写默认清单时不能投递。每次长轮询最多 15 秒，换连接时可能短暂不可用。默认清单由用户在 Mac 设置中选择，可能是本地、共享或其他账户。iCloud 来源数为估算，不能据此确认手机同步或通知。

## 单次确认与回执

调用方先展示准确标题、到期时间、系统默认清单，获得用户对此单次操作的明确同意后，才可调用 `create_reminder(data, request_id=..., title=..., due_ms=...)`。参数为全新 UUID4 的 32 位小写十六进制字符串、1–200 个可打印字符和未来的 Unix 毫秒时间。相同 ID 不能更换参数。查询使用 `reminder_status(data, request_id)`，禁止根据超时自动换 ID 重试。

| 状态 | 含义 |
| --- | --- |
| `pending` / `dispatched` | 已绑定当前连接 / 已交出，尚无成功回执 |
| `created` | Mac 已提交并读回同一条记录，核验标题、清单、到期分钟与闹钟。手机通知另行核验 |
| `unavailable` / `expired` / `failed` | 未接单、已过期或 Mac 明确拒绝。重新创建需要新的明确确认 |
| `unknown` | 创建结果不确定，请先在默认清单中人工核对，不能盲目重试 |
| `conflict` / `invalid` / `not_found` | ID 被其他参数占用、输入不合法或无该记录 |

`GET /v1/preview` 只交换原有模拟统计。新桥使用认证的 `POST /v2/poll` 和 `POST /v2/receipt`。原始聊天、联系人、清单名称和 Apple 标识不发送。仅在当前连接收到确认时传递单条标题、时间和随机标识。Ubuntu 的独立 SQLite 保存防重摘要与状态，领取或关闭时清除待传标题。每个请求只可在确认后 10 秒内且到期前创建。旧连接中断、替换或超时后，任何新连接都无法再领取它。Mac 在调用 EventKit 前持久化请求占位，崩溃恢复只能重传回执。超过投递期限 20 秒尚未收到回执，查询返回 `unknown`，迟到回执可更新结果。

合成测试只使用临时数据库和回环 HTTPS。运行 `python -m pytest tests/test_eventkit*.py` 不会连接真实 Mac 或创建实际提醒。
