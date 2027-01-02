# Apple 提醒事项桥 0.3.0

配对 Mac 只在已绑定的 iCloud「社交」清单创建和勾选提醒。手动请求由本人逐条批准。指定微信私聊可单独授予持续规则，在已批准的动作和时限内自动执行。找不到唯一可写的已绑定目标时暂停。不会切换到 Daily，不会移动或删除其他清单的内容，不会改动系统默认清单。单独的聊天分析、隔离回放、模拟授权和普通跟进台操作均不授予 Apple 写入权限。

## 配对和升级

Ubuntu 仅绑定配置指定的 Tailscale IPv4 地址和 18766 端口。服务检查 Mac 来源地址、HTTPS 与配对令牌。Mac 通过系统 curl 使用私有 CA，禁止跳转和代理，凭据由标准输入传递。Ubuntu 私有配置 `~/.config/beeper-personal/eventkit.json` 包含 `local`、`peer`、`token`。Mac 私有配置 `~/Library/Application Support/WeChatReminderBridge/pair.json` 包含原有 `endpoint`（路径仍为 `/v1/preview`）、`token` 和 `anchor`（专属 CA 的 DER 证书经 Base64 编码）。本地生成配对材料，通过已验证的通道传递。两个配置只允许当前用户读取，签发私钥仅留 Ubuntu。

1. 先备份归档、授权和回执库，按[部署说明](../../docs/social-control.md)使用同一版本的完整 `bridge/eventkit/`、`src/beeper_personal/` 与 `scripts/` 更新 Ubuntu 上的 `~/projects/beeper-personal/`，保留目录结构。已启用社交分析的旧库需运行 `scripts/run.sh social-enable` 幂等建表后重启相关服务。已迁移的数据库在升级插件包时无需重新创建授权。以下命令启用桥接服务。已有 0.1 客户端继续使用只读统计，已配对的 0.3.0 客户端可直接复用。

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
   # 仅首次绑定时执行。须已获本人同意在缺失时创建「社交」。
   base="$HOME/Library/Application Support/WeChatReminderBridge"
   if [ ! -e "$base/social-binding" ]; then
     (umask 077 && touch "$base/enable-social-list")
   fi
   bash upgrade-mac.sh
   ```

   升级程序检查原应用签名、标识和登录项，备份应用到 `previous.*`，只退出预期路径的旧程序，替换并启动新版。保留原配对、登录项和本地防重目录。临时签名变化可能需要在系统设置重新允许提醒事项完整访问。回滚时先退出菜单栏应用，用备份恢复同一路径的旧应用并打开。回滚到旧桥时暂停真实写入，防止重新使用默认清单。不要删除 `social-binding`、`attempts`、`pending-receipt.json` 或 Ubuntu 的 `eventkit/actions.sqlite3`。

3. 在首轮已授权检查中核对名称、账户来源、清单标识与可写性。只有在存在上述一次性安装标记、从未绑定且 iCloud 来源唯一时才允许创建清单。重名、不可写、绑定漂移、改名或已有未完成安装记录都会阻止错误写入。切勿删除绑定目录来绕过保护。检查 Mac 状态文件中的 social_bound、social_list_created、default_unchanged、social_state；检查 Ubuntu 控制中心的清单及接单状态。状态报告过期或只有旧版桥接程序时不接单。

## 个人持续授权

本人在私网「事件与授权」页为指定微信私聊选择真实 Apple 模式、动作、有效期和每日配额，核对提醒时机与夜间静默，预览并一次性批准。普通模拟授权不会自动升级。只处理批准之后的新消息，规则到期或撤销后不再下发。家人或伴侣限定规则还会校验当前关系。

- 同学和一般朋友从末条来信计时 5 分钟。家人、伴侣、特别好友有即时授权时首条即提醒。仅在核实尚未回复后建项，未完成时保留原项。本人手动回复后只勾选该项。
- 启用角色策略后，旧的游戏自动建项暂停。晚间计划由本人在控制页核对时间并逐项批准。
- 领导需由本人标记并单独授权。核实明确交办后立即建立提醒，时间可验证时按约定设闹钟，否则立即提醒核对时间。持续规则保留 23:00 至 08:00 静默，每人每天最多新建 8 次。
- 配对 Mac 领取前复核联系人、规则版本、清单绑定与当日配额。超过 15 分钟的未投递操作失效。已领取的操作无法通过撤销授权追回。回执未知时不重复写入，实际结果可在决策审计和事件与授权页核对。

## 手动单次请求

1. 在私网控制页或通过 Social 的 social_request 申请 reminder，提供准确的 title 和未来的 due_ms，建议整分钟。预览显示北京时间和「社交」清单。到期和内置闹钟同一时刻。
2. 仅本人能在控制页批准。预览十分钟或到期前有效，较早者为准。核准时重验同一绑定，离线不积压，旧版预览不执行。
3. 新建成功后，可单独申请 complete_reminder。提供原创建请求编号 origin_id 和完整原始 title。Ubuntu 核对原创建摘要，Mac 只读取本桥管理的特定原项。已经移动、修改、失去映射、已完成或旧版创建的条目不能自动勾选。手动勾选需要独立预览与批准。
4. 按原编号查询 social_receipt。审批记录和通知不代替终端回执。单次请求不会产生持续授权。桥接服务不支持改期或删除。

| 状态 | 含义 |
| --- | --- |
| pending / issued / dispatched | 等待批准或投递结果 |
| created | 已读回同一记录，核验标题、清单、到期分钟和闹钟时刻 |
| completed | 已读回同一原项且已勾选，保留原项 |
| failed / expired / unavailable | 未执行、过期或被拒绝。核对原因 |
| unknown | 可能已经写入，先核对原回执和「社交」清单，不盲目补写 |
| conflict / invalid / not_found | 重复效果、参数不符或不存在 |

私网 HTTPS 长轮询继续使用 `POST /v2/poll` 与 `POST /v2/receipt`，限定版本 0.3.0。Mac 持有清单和提醒标识，本地绑定版本替代原来的默认清单可写标志。Ubuntu 保存批准请求和防重摘要，接单后清除待传标题。每次操作绑定当前连接，10 秒内有效。创建还必须在到期前执行。协议中的 `local_simulation` 仅指普通跟进统计，持续规则状态以 `lifecycle` 和对应回执为准。接单后丢失回执时保留效果占位，Mac 仅重传回执。连接状态和保存回执均无法证明 iPhone 已同步或实际响铃。

使用 `python -m pytest tests/test_eventkit*.py tests/test_social_apple.py tests/test_apple_*.py tests/test_social_console.py` 在临时数据库及回环 HTTPS 上做隔离测试。
