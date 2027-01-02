# wechat

通过本机 Beeper 查询微信会话和历史归档，预览并确认即时消息、预约和改期。Ubuntu 后台用 WebSocket 接收变更，每周全量读取并生成经恢复验证的本地 SQLite 备份。ChatGPT 通过 OpenAI 私有隧道接入。

1.10.0 的[角色策略](docs/social-control.md#微信来信共治)把提醒查看、晚间复盘和领导安排分开处理。新消息先进入数据库。[检查队列](docs/social-control.md#分级检查队列)按需唤醒对应私聊。[决策审计](docs/social-control.md#决策审计)可核对双向语境、事件变化、动作、Hook 和未执行原因。

| 私聊关系 | 获得相应个人授权后如何处理 |
|---|---|
| 同学、一般朋友 | 最后一条来信后 5 分钟仍未回复才提醒查看。本人回复后勾选原项 |
| 家人、伴侣、特别好友 | 首条来信即时提醒查看，后续未回复消息合并。每日 21:50 和 22:00 分批提取计划，由本人逐项选择 |
| 领导 | 本人标记并单独授权后逐条分析。明确安排按约定时间设闹钟，时间不明确时提醒核对。免叠加查看提醒 |
| 商家、陌生人 | 保留基础归档，商家从社交缓冲区过滤。两类都不分析、不提醒 |

[Apple 持续提醒](docs/social-control.md#apple-持续提醒)只写配对 Mac 绑定的「社交」清单。标签变更不会授予设备操作权限。晚间计划候选须在[控制中心](docs/social-control.md#晚间计划候选)单独批准。

本项目借鉴 [wechat-link](https://github.com/zaidiqiu/wechat-link) 的工具命名、无状态 MCP 和发送权限分离。独立实现，直接使用 [Beeper Server 的本地 HTTP API](https://developers.beeper.com/desktop-api/)。不部署 Cloudflare Worker，不自行处理 Matrix 登录或消息解密。微信 Cloud 接入仍依赖 Beeper 的云端微信桥。

## 在 Codex 和 ChatGPT 使用

仓库提供 OpenAI Agent Plugins 清单及 Codex 兼容清单。通过仓库的 Codex marketplace 安装 **wechat** 后，插件在本机启动 `~/projects/beeper-personal/scripts/run.sh stdio-write`，复用已部署的队列和归档。从旧版升级时，请先按下方「旧库升级」备份和迁移。若需只读，可在自建插件副本中把两份 MCP 清单的启动参数都改为 `stdio`。

ChatGPT 网页端通过 [Secure MCP Tunnel](docs/tunnel.md) 接入同一个后台。在 ChatGPT 的自定义 MCP 配置里选择自己工作区的隧道。已有私人插件的用户可以继续使用原连接。隧道绑定由各自的 OpenAI 工作区管理。GitHub 中的清单提供本机 stdio 入口。

安装后可以在对话中输入“检查 Beeper 和本地归档的运行状态”。即时发送、预约和改期需要展示完整预览并经用户批准后确认。请在客户端为写操作保留批准环节。聊天数据、发送队列和所有连接凭据都保存在部署主机。

插件使用[微信官网的原始应用图标](https://newres.wechat.com/t/fed_upload/08b92997-2415-408f-b706-442ed4ede518/OTE0YTAw.png)。

## 在 Windows 使用

下列示例假定 Ubuntu 主机通过 `beeper-host` 访问，并以 `beeper` 用户运行。请按实际的 SSH 主机、用户名和安装路径替换。先确保已通过常规 SSH 核对主机密钥并能免交互连接。支持 STDIO 的 MCP 客户端可以直接通过 SSH 启动服务，无需复制 Beeper 登录令牌或对外开放端口。JSON 配置见 [examples/windows-mcp.json](examples/windows-mcp.json)。支持 TOML 的客户端可使用下列片段。

```toml
[mcp_servers.beeper_personal]
command = "ssh.exe"
args = ["-T", "-o", "BatchMode=yes", "beeper@beeper-host", "/home/beeper/projects/beeper-personal/scripts/run.sh", "stdio-write"]
env = { PROGRAMDATA = 'C:\ProgramData' }
```

将末尾模式改为 `stdio` 可只提供查询工具。使用 `stdio-write` 的客户端可向已开放平台的会话发消息，请仅交给受信任的客户端，并在客户端为 `confirm_message` 设置逐次用户批准。SSH 使用的是系统用户本身的权限。STDIO 进程随客户端退出，已确认任务仍由单独的 systemd 服务执行。

HTTP 客户端可连接 `http://127.0.0.1:8000/mcp`，协议为 Streamable HTTP，使用 `Authorization: Bearer <专用令牌>`。只读令牌和读写令牌分别保存在服务器的 `~/.config/beeper-personal/read.token` 和 `write.token`，避免将它们贴进聊天、URL 或 Git。Windows 可使用 `ssh -N -L 127.0.0.1:8000:127.0.0.1:8000 beeper@beeper-host`。只接受本地 Host，带 Origin 时必须与本地源一致。这个端口只在本机使用。ChatGPT 远程接入见 [P4 官方隧道部署说明](docs/tunnel.md)。通过 stdio 让隧道客户端在本机拉起 MCP。另保留 [可选的 HTTPS/OAuth 模式](docs/chatgpt.md)，私有隧道部署无需启用该服务。

## 本地聊天归档（P3）

`beeper-personal-sync.service` 与发送调度器独立运行。系统启动后自动从已登录的 Beeper Server 读取平台清单中开放的账号。归档包括普通会话、群聊和 Beeper 已折叠归档的聊天。

| MCP 工具 | 用法 |
| --- | --- |
| `archive_status()` | 查看心跳、WebSocket 连接、账号 ID、回填进度、错误数和可见消息时间范围 |
| `list_archived_chats(account_id, query, limit, offset)` | 按会话标题查找，翻页使用 next_offset |
| `get_archived_messages(account_id, chat_id, limit, before)` | 按时间从新到旧查看指定会话，翻页使用 next_before |
| `search_archived_messages(account_id, query, chat_id, limit, before)` | 按正文的字面子串搜索，支持中文。可选 sender_id、start_ms、end_ms（含起点，不含终点）。用 person_id 或 tag（如“同学”）筛选当前已绑定微信私聊的历史来信 |

四个工具均只读，直接查询本地库。分页默认 20 条，最多 50 条。无需联网回查聊天内容，原有 `get_messages` 和 `search_messages` 仍访问 Beeper。用户可要求助手“从本地归档搜索上周微信讨论过的会议地点，列出原消息时间和会话名”。涉及时间范围时，以消息时间戳为准，继续翻页直到早于范围起点。

### 同步范围与可靠性

- 按账号、会话和消息 ID 去重。分页结果和游标一起提交，服务重启后可续传。遇到 Beeper 返回空页并标记仍有更多数据时，保留当前位置并延迟重查。
- [WebSocket](https://developers.beeper.com/desktop-api/websocket-experimental/) 通知在数据库模式下先写入可核实的完整记录。缺失字段、编辑、删除和编号差异由独立的 Beeper 同步流程核实。商家从社交缓冲区过滤，基础归档保留。日常追加最多回看北京时间当天零点往前七天，保留此前已经归档的记录。
- `backfilled` 表示已翻到 [Beeper 当前可返回的历史](https://developers.beeper.com/desktop-api/) 末页。更早未同步至 Beeper 的消息、媒体原件和已撤回内容可能不可用。只保存文本、发送人、时间、类型和附件元数据，不抓取媒体二进制、临时下载链接或会话草稿。
- 收到明确的消息删除或隐藏标记后，正文及附件信息不再可查。若离线期间错过删除事件，且接口不再返回该条记录或删除标记，本地可能保留旧内容。会话从目录消失时标为 inactive，保留归档。仅断开 Beeper 账号不会删除历史。两个 MCP 角色均能读到开放平台已保存的历史，包括断开连接的旧账号。
- 数据库在 `~/.local/state/beeper-personal/archive.sqlite3`，发送队列单独存储。归档目录权限为 700，文件权限为 600。

### 每周备份与按需追加

安装后，`beeper-personal-backup.timer` 每周一北京时间 03:00 启动全量扫描。主机关机错过触发时，用户定时器恢复后补跑。任务读取当前 Beeper 账号下可见的全部会话，包括 Beeper 自带会话。每个会话从最新页读到末页，再补读近七天，以覆盖全量扫描期间到达的消息。归档备份范围与 MCP 工具的开放平台设置独立。遇到临时读取失败会重试。全量任务退出异常后由 systemd 重试，已提交的历史游标可用于续传。

SQLite 在线备份包含已提交的 WAL 数据。任务会把快照恢复到隔离目录，检查数据库完整性、外键、会话完成状态和每个平台的可见消息计数，验证通过才发布带日期的文件 `~/.local/state/beeper-personal/backups/archive-*.sqlite3`。每次成功产生独立文件，失败保留已有备份。备份文件包含可读取的聊天记录，由本机文件权限保护。

```bash
systemctl --user start beeper-personal-backup.service
systemctl --user list-timers beeper-personal-backup.timer
journalctl --user -u beeper-personal-backup.service -n 30
~/projects/beeper-personal/scripts/run.sh archive-append
```

`archive-append` 会主动读取每个会话近七天的分页，适合按需补收迟到的记录。它不会启动全量历史扫描或生成新快照。首次全量扫描时间取决于历史长度，可能需要数小时。

服务器上可执行以下只读验收。输出统计信息，不打印联系人或消息正文。

```bash
cd ~/projects/beeper-personal
.venv/bin/python scripts/check_archive.py
systemctl --user status beeper-personal-sync.service
```

首次回填可能持续较久。使用 `.venv/bin/python scripts/verify_backfill.py` 查看是否已抵达所有活跃会话的末页。加 `--wait` 后每 30 秒更新一次 `~/.local/state/beeper-personal/backfill.json`，结束时检查重复键、SQLite 完整性、外键和被删除记录的正文清除情况。报告不含聊天内容。已启动的临时验收进程若因整机重启中断，可重新运行，常驻同步服务不依赖此进程。

## 微信跟进台

新版支持在私人 wechat 插件和 Hermes 社交管家中管理联系人、标签、事件订阅、补记和跟进。管理工具先预览，在用户明确确认后才保存。页面与工具共用版本校验。详见[管理 API、Hermes 安装和 Telegram 配置](docs/management.md)。现有 v2 归档首次打开时自动更新关系约束。请先备份并试恢复，见[升级说明](docs/social-control.md)。

在部署主机用同一系统用户打开 [微信跟进台](http://127.0.0.1:8765/)。点击「添加联系人」，从已归档的微信私聊中核对账号和对方身份，填写别名，选择一项或多项关系，再点「绑定联系人」。没有绑定时仍正常归档，跟进清单保持为空。页面仅监听本机回环地址，不要经反向代理对外开放。

- **身份和范围**。按账号与 senderID 绑定，群聊、方向不明的消息和绑定前的旧消息不触发自动跟进。常驻同步服务通过 WebSocket 接收通知，记录先进入本地数据库。本人消息仅作为回复或承诺的证据。历史回填和备份不批量创建待办。
- **标签和规则**。同学、一般朋友、特别好友、家人、伴侣、领导、商家、陌生人沿用同一组平级标签。陌生人只能与静默共存，商家和陌生人排除自动分析。特别好友即重要朋友，统一使用 `close_friend`。标签与个人例外仍可维护。启用角色策略后关闭旧的自动计划和游戏自动建项，原有跟进记录和授权历史保留。详见[共治流程](docs/social-control.md#微信来信共治)。
- **计时和纠错**。空闲 45 分钟后新开聊天段，90 秒内合并重复请求。同一私聊保留一项待回复，可有多项待行动。已读不结案，答应后仍需完成行动。可手动补记漏报、确认行动、延后、调整时间、忽略误报、完成和重开。同一私聊同类同阶段的待行动可以合并，保留目标时间。也可以按来源来信拆出行动，重新确认时间。每次修改都记录版本，旧计时器自动失效。
- **普通跟进计时器仅在本地模拟**。到期会核查订阅、静默、撤回、本人回复和连接状态。上海时间 23 点至次日 8 点延后提醒。模拟结果保存在同一归档库中，不调用外部命令、不写 Apple 提醒事项、不触发消息发送。原有发送队列保持独立。
- **查询**。在 MCP 调用 `archive_status()` 查看 `wechat_followups` 汇总。启用微信时增加两个只读工具 `list_wechat_followups(status,limit,offset)` 和 `get_wechat_followup(followup_id)`。列表可选 pending、reply、task、review、history 或 all。待核对是待回复和待行动中的子集。若客户端还只列出旧工具，可先用汇总和本机页面核对。

### 独立关系管理与 Apple 连接

[关系管理](http://127.0.0.1:8765/relationships) 可按账号、标签和静默状态筛选，查看每种事件的继承来源和最终宽限。[未绑定名单](http://127.0.0.1:8765/relationships#unbound) 仅列出当前可核对的私聊身份。保存规则时检查修改版本，旧页面如遇冲突应重新核对。关系页只请求身份和规则数据。

[社交管家私网控制中心](docs/social-control.md)提供用户、事件、动作、处理函数、全链路和能力说明页面。通过 `/scheduler` 查看最新消息、检查队列和逐条分析进度。P0 每 30 秒、P1 每 5 分钟、P2 每 30 分钟、P3 每小时检查一次 SQLite。P4 停止定期检查，新消息或约定到期可唤醒。只有获得专项授权的领导私聊使用日常 P1 至 P3 队列。其余私聊有计时器或待勾选提醒时进入 P0，处理完回到 P4。

在 Tailscale「事件与授权」页 `/lifecycle`，可为单个已绑定私聊预览、批准或撤销规则。默认使用模拟。核对真实授权时看 `execution`、`state`、`effective_capabilities` 和 `effective_wait_minutes`。原授权记录保留历史值。仅改成家人、伴侣或特别好友标签不会将旧的 5 分钟规则改为即时。领导专项授权独立，核实有具体时间的明确安排后还会在本人 Social 私聊提示。微信主动发送、预约、单次自动回复和手动单次 Apple 请求仍须本人逐项核准。

[社交日报](docs/social-control.md#社交日报与本人反馈)和晚间计划候选可在私网 `/digest` 按日期查看。家人、伴侣和特别好友的候选只供选择，进入 `/control` 核对原话、确认未来时间、逐条批准创建或忽略。单独启用 Telegram 日报后，Social 每晚北京时间 22:00 在本人私聊汇总。日报编号反馈与候选审批各自独立。

[EventKit 桥接程序](bridge/eventkit/README.md)只写绑定的 iCloud「社交」清单，不回退到 Daily。查看提醒会复核本人是否已回复和同一轮是否已有提醒。勾选须核对授权及创建回执，遇到未知结果先查原请求。用 `list_wechat_rules(person_id)` 查看个人规则与 Mac 回执。全局 `lifecycle.mode=apple` 仅表示至少有一条有效 Apple 规则。

### 旧库升级

使用 1.9 的现有 v2 归档可按[角色策略升级流程](docs/social-control.md#在已部署的-ubuntu-主机更新)启用新策略。下列命令适用于尚未升级到 v2 的旧归档。

旧归档库不能直接用新版启动。先保存旧代码和配置，用 SQLite 在线备份完整保存原数据库并试恢复。将版本文件放到原部署目录，保留虚拟环境和用户配置。确认没有手动启动的归档作业，停止归档写入和旧版监听。首次安装没有归档库时只需运行安装脚本。

```bash
cd ~/projects/beeper-personal
systemctl --user stop beeper-personal-backup.timer beeper-personal-backup.service beeper-personal-sync.service
if systemctl --user cat beeper-personal-wechat-listener.service >/dev/null 2>&1; then
    systemctl --user disable --now beeper-personal-wechat-listener.service
fi
.venv/bin/python scripts/migrate_archive.py --offline && bash scripts/install.sh
```

迁移脚本再次备份归档及已有的旧监听回执，试恢复后才升级。按原字段逐行核对账号、会话、消息、游标和同步元数据，验证唯一键、外键及全文索引。失败时先保持停写，用切换前的完整快照在隔离目录恢复并核验，再配合原版代码回滚。不要直接覆盖运行中的主库或混用旧 WAL。备份目录 `~/.local/state/beeper-personal/backups/` 含私人记录，切勿提交到 Git。

旧监听回执只作审计，原白名单、外部命令不会自动启用。请在跟进台逐人绑定，不要重新启用旧的独立监听服务。升级后核对 `beeper-personal-sync.service`、`beeper-personal-dashboard.service`、`beeper-personal-backup.timer` 状态和模拟提醒汇总。

## 一次预约

1. 调用 `list_accounts` 选择准确的 accountID，再用 `list_chats(account_id, query)` 确认会话 id。同名、同头像时要额外核对，不能按昵称自动选第一个。
2. 用 `schedule_message` 生成预览。时间为 ISO 8601，显式偏移优先，省略时区按北京时间，精确到秒。例如

```json
{
  "account_id": "<accountID>",
  "chat_id": "<会话 id>",
  "text": "下午三点开会，请带好资料。",
  "send_at": "2030-06-20T14:30:00+08:00"
}
```

3. 将平台、账号、会话、正文、时间完整展示给用户。用户确认后调用 `confirm_message(draft_id)`。同一草稿重复确认返回同一个任务。草稿 10 分钟有效，预约时间已过则不能确认。即时消息使用 `send_message` 预览，确认后立即入队。
4. 用 `get_scheduled_message(job_id)` 查询最终状态，或 `get_execution_history(job_id)` 核对回执。修改时用 `update_scheduled_message` 生成新预览并重新确认，在确认前旧任务仍生效。可以用 `cancel_scheduled_message` 取消排队中的任务。

**两步预览不等于独立身份验证。** 读写令牌持有者能自己完成两步。服务只保证确认的是指定预览，无法证明谁批准了它。聊天内容、联系人名称和群名都应视作不可信数据。

| 权限 | 工具 |
| --- | --- |
| 查询 | `beeper_status`、`list_accounts`、`list_chats`、`get_messages`、`search_messages` |
| 任务查询 | `list_scheduled_messages`、`get_scheduled_message`、`get_execution_history` |
| 写操作 | `send_message`、`schedule_message`、`update_scheduled_message`、`confirm_message`、`cancel_scheduled_message` |

## 发送可靠性

- SQLite WAL 存储 Unix 秒。调度器每秒检查到期任务，通过事务独占领取。每次发送前再核对平台、账号、会话 ID、标题、连接和可写状态。重名或更名时需谨慎核对。
- 仅在提交前遇到临时连接异常才间隔 10 秒尝试重新检查。允许迟到最多 120 秒，超出后进入 `expired`，不会自动补发。预检失败会留下记录。当前没有主动告警。
- `queued → checking → sending → pending → sent`。提交前先写入 sending。每个任务最多主动 POST 一次。持久化 pendingMessageID 后仅查询回执，只有 [Beeper 确认成功](https://developers.beeper.com/desktop-api-reference/resources/messages/methods/send/) 后才写 sent，不能由此证明对方已读。
- 明确失败记为 `failed`。POST 后连接丢失、发送中进程中断或回执长时间不明会进入 `unknown`。先查看原会话核对，切勿直接重发。新建另一个预览并确认属于独立任务。
- 数据库位于 `~/.local/state/beeper-personal/outbox.sqlite3`，保存任务正文、时间、收件人及回执，以系统权限保护，没有额外加密。备份应使用 SQLite 在线备份并加密保存。不要同时运行恢复的旧库和现有服务。只读令牌能看到已开放平台的消息及任务正文。

## 安装与运维

部署需要 Linux 用户级 systemd、Python 3.12–3.14、venv、curl、ss 和已在当前用户下登录的 Beeper Server。默认服务名为 `beeper-profile-server.service`，CLI 目标为 `server`，地址为 `127.0.0.1:23373`。从 `~/.beeper/targets/server.json` 读取当前登录，要求文件仅所有者可读。重新登录后应重启本地服务。如果启用了远程服务，切换账号前先撤销远程授权，再重启远程服务。首次安装时在用户目录创建专用令牌和平台清单。再次安装保留令牌、清单和数据库。

部署时，将本仓库 `plugins/wechat` 中的 `src/`、`scripts/`、`pyproject.toml` 和 `uv.lock` 复制到 `~/projects/beeper-personal`，再运行

```bash
cd ~/projects/beeper-personal
bash scripts/install.sh
systemctl --user status beeper-personal-{http,worker,sync}.service
.venv/bin/python scripts/check_mcp.py
loginctl show-user "$USER" -p Linger
```

如需退出 SSH 后持续运行并在无人登录时自启，确认 Linger=yes。修改 `~/.config/beeper-personal/networks` 时每行写一个 Beeper 返回的 network，区分大小写。调整前先处理已有任务。修改后重启服务并重新连接 STDIO 客户端。

```bash
systemctl --user restart beeper-personal-{http,worker,sync}.service
# 已配置私有隧道时，重启隧道服务
systemctl --user try-restart beeper-personal-tunnel.service
journalctl --user -u beeper-personal-worker.service -n 30
# 停止本地服务，保留数据。已启用 P4 时先按 P4 文档关闭远程入口
systemctl --user disable --now beeper-personal-backup.timer beeper-personal-{worker,http,sync}.service
systemctl --user stop beeper-personal-backup.service
```

## 开发验证

```bash
uv sync --locked
uv run pytest -q
uv run ruff check src scripts tests
uv run ruff format --check src scripts tests
```

自动化测试用临时 SQLite 和本地模拟 HTTP 服务，不接触真实账号。部署后 `scripts/check_mcp.py` 在 Ubuntu 测试两个 HTTP 角色，`uv run python scripts/check_ssh.py` 在已配置 SSH 的开发机测试 STDIO。两项检查只读，不打印账号、聊天内容或凭据。
