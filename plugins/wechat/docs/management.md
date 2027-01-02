# 微信管理 API 与社交管家

[关系管理](http://127.0.0.1:8765/relationships)、[跟进台](http://127.0.0.1:8765/)、私人 wechat 插件和 Hermes social 共用同一份 SQLite 数据及变更校验。网页保留本机访问和请求来源检查。外部客户端只通过 MCP 操作，不能用会话 Cookie 调网页内部接口。管理接口不需要对外开放 8765 端口。

## 权限

| 入口 | 微信开启时的能力 |
|---|---|
| 本机 stdio 或 HTTP 只读凭据 | 18 个查询，含关系、模板、来源和跟进 |
| 私人插件读写隧道或 stdio-write | 18 个查询和 7 个写入，包括原有 5 个消息工具和两个本地管理工具 |
| Hermes social 的 stdio-social | 4 个微信归档、6 个关系与跟进查询、2 个管理工具。另有 socialops 的健康、手册、能力、共治记录、审批预览与回执共 6 个工具 |

stdio-social 从微信归档读取。通过 `list_wechat_rules(person_id)` 查询 `lifecycle.audit.recent`，区分实机处理与回放建议。完整语境只在本人私网[决策审计](social-control.md#决策审计)中按需查看。原有跟进计时器只在本机模拟。微信外发和手动单次 Apple 请求由独立的 socialops 提交预览，由本人在[私网控制中心](social-control.md)逐条核准。指定私聊的 Apple 持续规则经一次授权后按范围自动执行。查询和修改会进入所用客户端的上下文，指定联系人和时间范围可减少涉及的私人数据。Telegram 的对话经过 Telegram 及配置的模型服务。

## 查询

| 工具 | 参数及用途 |
|---|---|
| list_wechat_contacts | status 为 all、bound 或 unbound，支持 q、tag、limit、offset。已绑定返回 person_id，候选返回 msg_pk 和最后来信时间 |
| get_wechat_contact | person_id 查 rule_version、intake_mode、analysis_mode、analysis_progress、report_allowed、已配置和有效订阅及宽限来源 |
| list_wechat_rules | 查 inbox_policy、relation_tags、平级关系合并规则和事件动作，可选 person_id。指定 scheduler=true 时仅查调度，digest=true 仅查脱敏日报 |
| list_wechat_sources | person_id、q、limit、offset，从最近 100 条匹配私聊来信中分页选取补记来源 |
| list_wechat_followups | status 为 pending、reply、task、review、history 或 all，支持 limit、offset |
| get_wechat_followup | followup_id 查事项、revision、来源和变更历史 |

### 角色与实际权限

先调用 `list_wechat_rules()`，核对 `role_enabled=true` 和 `buffer_enabled=true`。未开启角色策略的旧实例可能仍返回 `close`。启用后按 `analysis_mode` 或 `analysis_progress.mode` 读取下表。关系标签是同一组平级集合，顺序不影响结果。详情见[来信共治](social-control.md#微信来信共治)。

| 模式 | 标签 | 生效条件和结果 |
|---|---|---|
| `review` | `classmate`、`friend` | 有效查看授权下，最后一条来信后 5 分钟仍未回复才建项，不调用 AI |
| `family` | `family`、`partner` | 有效即时授权下首条来信触发，晚间复盘 |
| `important` | `close_friend` | 特别好友与重要朋友共用一项，查看和晚间复盘规则与家人相同 |
| `leader` | `leader` | 只有另获该私聊的 `leader.create` 授权才逐条分析。不会同时创建查看提醒 |
| `filter`、`archive` | 商家、陌生人或没有适用身份 | 商家过滤社交缓冲区，其他仅归档，均不分析 |

查询领导私聊要看 `analysis_progress.leader_allowed` 或 `scheduler.personal.leader_allowed`。模拟授权也可开启分析。判断真实建项仍须核对该私聊生效的 Apple 权限。启用角色策略后，旧订阅可保留 `configured=true`，自动计划已关闭。不能从 `intake_mode`、订阅配置或模型结论推断真实授权。

默认每页 20 条，最多 50 条，next_offset 为空表示结束。绑定以微信账号和发送人 ID 为准。昵称和消息内容不具备操作授权。同名时先核对私聊、时间和身份。

指定 `person_id` 查询 `list_wechat_rules` 时，`lifecycle` 提供个人规则、回复计时、事件版本、动作与回执。`rules` 的 `capabilities`、`wait_minutes` 保留原批准值。实际执行看 `state`、`execution`、`effective_capabilities`、`effective_wait_minutes`、`requires_close_relation` 与有效期。`0` 表示首条来信即可核验，`5` 表示最后一条来信后等 5 分钟，领导的等待时间为空。原先批准过的 `game.create` 在角色策略下不生效。工具不能批准持续授权。本人通过 Tailscale 的 `/lifecycle` 预览、批准或撤销。

只有真实动作和 Mac 回执均匹配 `created` 或 `completed` 时才报告创建或勾选成功。全局 `automatic_writes` 只表示是否存在有效的真实授权。

查询[分级检查队列](social-control.md#分级检查队列)时，向 `list_wechat_rules` 传 `{"scheduler": true}` 获取调度汇总。可附加已核实的 `person_id` 查看指定联系人的检查安排。响应只有 `scheduler`，不附带个人资料、消息正文、授权或完整事件。查询不会触发补查。要核对真实操作权限，请另外调用普通规则查询。

调度对象的 `strategy=database`、`source=sqlite`。普通查询下的 `lifecycle.poll.queues` 和 `lifecycle.poll.personal` 兼容旧会话。指定联系人时从 `analysis_progress` 获取 `mode`、`analysis_state`、`latest_message_ms`、`last_analyzed_ms`、`last_analyzed_message_ms`。后三项分别是最新消息、上次逐条分析成功以及逐条分析覆盖到的最新消息时间。晚间复盘进度看日报的 `evening`。平时没有高频任务的非领导私聊处于 P4，排队间隔为空。商家和陌生人不进入检查队列。

### 日报与计划候选

向 `list_wechat_rules` 或 Hermes 的 `social_decisions` 传 `{"digest": true}` 查询[社交日报](social-control.md#社交日报与本人反馈)。可带 `day` 指定不晚于今天的北京时间日期 YYYY-MM-DD。不要合并联系人、消息编号或调度查询。结果仅含 `digest`。角色策略下，`digest.evening.plans` 可查候选的 `id`、`role`、`kind`、`state`、`due_ms` 和 `last_ms`，没有标题、姓名或原文。用 `social_capabilities.pages.digest` 获取本人私网入口。

日报事项编号、晚间候选 ID 和跟进事项编号各自独立。微信 MCP 和 socialops 均不能代批候选或代发日报反馈。本人从 `/digest` 打开 `/control`，核对原话后逐项预览、批准或忽略。网页内部接口及状态见[晚间计划候选](social-control.md#晚间计划候选)。

## 保存

1. 核对管理目标和当前版本。每个目标调用一次管理工具，保持 preview 为 true。服务在事务中执行真实校验，然后回滚。用户可看到前后变化、影响数量和日期时间。
2. 只有用户明确批准本次预览后才重复同一调用，保持业务参数完全一致，将 preview 改为 false 并传返回的 confirmation_token。该凭据不展示给用户，不记入操作说明。有效期十分钟。磁盘只存时间和校验摘要，权限为 0600。
3. 服务在写锁内重新校验目标、身份、版本和来源，消费本次凭据。过期、重复、参数或影响变化需重新预览。若结果不确定，先查询最新状态。通过网页直接保存也会更新版本。管理确认不能代替消息确认。

**manage_wechat_contact** 新绑定传 `msg_pk`、`alias` 和 `tags`。改已有联系人传 `person_id` 与最新 `rule_version`，省略字段沿用原值。`tags` 为全量平级集合，至少含 `classmate`、`friend`、`close_friend`、`family`、`partner`、`leader`、`merchant`、`stranger` 之一。可加 `course_team`、`shared_plans`、`silent`。`stranger` 只能与 `silent` 共存。`include`、`exclude` 为两组独立的全量数组，空数组清除相应设置。`muted` 为布尔值，`wait_minutes` 为 1 至 10080 的整数或 `default`，仅修改本地订阅宽限。更改标签不会批准新的 Apple 规则或开启领导专项分析。

1.4.0 起，旧客户端需刷新工具并改传完整 tags。示例 `{"tags":["classmate","partner"]}` 与调换顺序或重复传入 partner 的结果相同。预览前须读回完整标签，确认时仍使用预览的原始参数。查询个人资料时，relations 是身份集合，tags 包含全部标签。wait_source 为 tag_minimum 时采用所有命中标签里最短的明确时间。

**manage_wechat_followup** 支持 manual、done、dismiss、reopen、accept、snooze、reschedule、merge、split。manual 传 person_id、msg_pk、kind（reply 或 task）。其他操作传 followup_id 和 revision。merge 另传 other_id 和 other_revision，split 另传 msg_pk。reschedule 必传未来的 UTC 毫秒 due_ms，manual、accept、snooze 可选。向用户展示明确日期和时区。

## Hermes 更新

在已部署服务、已创建 social 身份且模型已登录的 Ubuntu 主机上，从 openai 分支的 plugins/wechat 执行。先审阅安装来源，固定到已验证的提交。独立子包和私人插件共用技能，Hermes 入口强制 stdio-social。工具白名单限于这 12 个业务接口。Hermes 可能另列 4 个标准资源和提示词查询，服务未发布资源或提示词。

```bash
revision=$(git rev-parse HEAD)
hermes -p social plugins install 'git@github.com:Jiusi-pys/agent-plugins.git#plugins/wechat/hermes/wechat' --ref "$revision" --force --enable
/usr/bin/python3 -IB hermes/configure_social.py
~/projects/beeper-personal/.venv/bin/python -B hermes/check_social.py
social plugins show wechat
```

安装前备份当前版本。配置器在 social/backups 内保留切换前的配置和切换时已安装的插件，校验插件清单并删除会覆盖该插件的旧同名 MCP 配置，更新工具白名单、角色与工作手册。保留现有历史和登录凭据，social 的默认模型设为 gpt-6-luna，推理强度设为 high。需要另行核对已有会话的生效模型。Hermes 1.1.2 的 mcp get 只查原生配置，插件入口用上面的脚本实测。热更新后在新一轮对话核对工具。恢复时先停用该身份的接入，核对快照内配置和插件版本，不要回退其他身份。更新技能后执行 `python3 hermes/export.py` 同步子包。

## Telegram 接入

本机入口为 `social-telegram` 或 `/usr/bin/python3 -IB ~/.hermes/profiles/social/scripts/setup_telegram.py`。[BotFather](https://t.me/BotFather) 的 /newbot 创建专属机器人。仅在本机隐藏输入框粘贴令牌。安装程序匹配本机其他四个身份共同允许的唯一 Telegram 用户，拒绝共享机器人、已有 Webhook、非唯一白名单和旧转发路由。只允许本人私聊，不设群聊或默认推送目标。按需报告与晚报分别由已授权的后台服务处理。更换令牌时也使用此入口。

验证时只调用 getMe 和 getWebhookInfo，然后单独刷新 social，核对网关连接及机器人锁。验证失败回滚。用户从自己的 Telegram 账号私聊 /start 后，可说“只查规则，告诉我有哪些标签与事件”。不应使用另一条 getUpdates 轮询抢收消息。发生泄露应在 BotFather 撤销旧令牌，再重新配置。凭据、锁、日志和配置备份均不得提交。

## 回归

```bash
.venv/bin/python -m pytest -q
/usr/bin/python3 -IB hermes/test_setup_telegram.py
/usr/bin/python3 -IB hermes/test_social_analyze.py
/usr/bin/python3 -IB hermes/test_social_report.py
.venv/bin/ruff check src tests scripts bridge hermes
```

自动化管理测试只操作合成数据库。Telegram 脚本测试在装有 Hermes 和系统 PyYAML 的主机运行，使用模拟网关、虚拟配置和假账号。
