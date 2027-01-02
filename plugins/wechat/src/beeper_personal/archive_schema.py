"""SQLite schema for a unified local archive and personal follow-ups."""

VERSION = 2
TRIAGE_GROUPS = {"merchant": "商家", "stranger": "陌生人"}

BASE = """
CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
CREATE TABLE accounts(
 account_id TEXT PRIMARY KEY, network TEXT NOT NULL, last_scan INTEGER, error TEXT);
CREATE TABLE chats(
 account_id TEXT NOT NULL REFERENCES accounts, id TEXT NOT NULL, title TEXT,kind TEXT,
 archived INTEGER DEFAULT 0,last_activity TEXT,active INTEGER DEFAULT 1,
 backfilled INTEGER DEFAULT 0,last_sync INTEGER,error TEXT,
 head TEXT, older TEXT, catchup TEXT, candidate TEXT, last_deep INTEGER DEFAULT 0,
 PRIMARY KEY(account_id,id));
CREATE INDEX chat_lookup ON chats(id);
CREATE TABLE cursors(
 account_id TEXT, chat_id TEXT, mode TEXT, cursor TEXT,
 PRIMARY KEY(account_id,chat_id,mode,cursor)) WITHOUT ROWID;
"""

MESSAGES = """
CREATE TABLE messages(
  msg_pk INTEGER PRIMARY KEY,
  account_id TEXT NOT NULL, chat_id TEXT NOT NULL, id TEXT NOT NULL,
  ts INTEGER NOT NULL, timestamp TEXT NOT NULL, sender_id TEXT, sender_name TEXT,
  is_sender INTEGER CHECK(is_sender IN (0,1)), -- NULL 表示方向未确认，不能触发或自动结案
  kind TEXT, text TEXT, attachments TEXT NOT NULL DEFAULT '[]', edited_at TEXT,
  deleted INTEGER NOT NULL DEFAULT 0 CHECK(deleted IN (0,1,2)), -- 正常、删除、隐藏
  UNIQUE(account_id,chat_id,id),
  FOREIGN KEY(account_id,chat_id) REFERENCES chats
);
"""

EXTENSIONS = """
CREATE INDEX chat_timeline ON messages(account_id,chat_id,ts DESC,id DESC);
CREATE INDEX account_timeline ON messages(account_id,ts DESC,id DESC,chat_id DESC);
CREATE INDEX sender_timeline ON messages(account_id,sender_id,ts DESC,id DESC,chat_id DESC)
  WHERE deleted=0;

-- 实时接入与断线补漏事务中登记。全量归档、旧数据导入不创建此任务。
-- 相同版本只处理一次。消息变化时复核旧事项，不能据此重新发送提醒。
CREATE TABLE message_work(
  msg_pk INTEGER NOT NULL REFERENCES messages, change_key TEXT NOT NULL,
  source TEXT NOT NULL CHECK(source IN ('live','catchup')),
  enqueued_ms INTEGER NOT NULL, lease_until_ms INTEGER,
  received_mode TEXT NOT NULL DEFAULT 'notify_only',
  state TEXT NOT NULL DEFAULT 'ready' CHECK(state IN ('ready','claimed','done','review')),
  PRIMARY KEY(msg_pk,change_key)
);
CREATE INDEX work_pending ON message_work(state,enqueued_ms);

-- UPSERT 保持 msg_pk 稳定。归档层撤回时清空正文和附件。搜索索引不另存正文。
-- 至少三个字符才用 trigram MATCH，短词先限人、会话和时间再用 instr 复核。
CREATE VIEW visible_text AS SELECT msg_pk,text FROM messages WHERE deleted=0 AND text IS NOT NULL;
CREATE VIRTUAL TABLE message_fts USING fts5(
  text, content='visible_text', content_rowid='msg_pk', tokenize='trigram'
);
CREATE TRIGGER fts_insert AFTER INSERT ON messages WHEN NEW.deleted=0 AND NEW.text IS NOT NULL BEGIN
  INSERT INTO message_fts(rowid,text) VALUES(NEW.msg_pk,NEW.text);
END;
CREATE TRIGGER fts_delete AFTER DELETE ON messages WHEN OLD.deleted=0 AND OLD.text IS NOT NULL BEGIN
  INSERT INTO message_fts(message_fts,rowid,text) VALUES('delete',OLD.msg_pk,OLD.text);
END;
CREATE TRIGGER fts_update AFTER UPDATE OF msg_pk,text,deleted ON messages
WHEN OLD.msg_pk<>NEW.msg_pk OR OLD.text IS NOT NEW.text OR OLD.deleted<>NEW.deleted BEGIN
  INSERT INTO message_fts(message_fts,rowid,text)
    SELECT 'delete',OLD.msg_pk,OLD.text WHERE OLD.deleted=0 AND OLD.text IS NOT NULL;
  INSERT INTO message_fts(rowid,text)
    SELECT NEW.msg_pk,NEW.text WHERE NEW.deleted=0 AND NEW.text IS NOT NULL;
END;

-- 2. 联系人、关系标签、事件与动作。标签和订阅均为多对多。
CREATE TABLE people(
  person_id TEXT PRIMARY KEY NOT NULL, alias TEXT NOT NULL,
  wait_ms INTEGER CHECK(wait_ms BETWEEN 60000 AND 604800000),
  muted INTEGER NOT NULL DEFAULT 0 CHECK(muted IN (0,1))
);
CREATE TABLE identities(
  account_id TEXT NOT NULL REFERENCES accounts, sender_id TEXT NOT NULL,
  person_id TEXT NOT NULL REFERENCES people, enabled_since_ms INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(account_id,sender_id)
);
CREATE INDEX identities_by_person ON identities(person_id,account_id);
CREATE TABLE tags(
  tag_id TEXT PRIMARY KEY NOT NULL, name TEXT NOT NULL UNIQUE,
  muted INTEGER NOT NULL DEFAULT 0 CHECK(muted IN (0,1))
);
CREATE TABLE person_tags(
  person_id TEXT NOT NULL REFERENCES people, tag_id TEXT NOT NULL REFERENCES tags,
  -- 兼容 V2 三列写入，触发器将此保留列限制为 0。
  is_primary INTEGER NOT NULL DEFAULT 0 CHECK(is_primary IN (0,1)),
  PRIMARY KEY(person_id,tag_id)
);
CREATE INDEX tag_members ON person_tags(tag_id,person_id);
CREATE TABLE event_defs(
  event_id TEXT PRIMARY KEY NOT NULL, matcher TEXT NOT NULL,
  rule_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(rule_json) AND json_type(rule_json)='object'),
  default_wait_ms INTEGER NOT NULL CHECK(default_wait_ms>=0)
);
CREATE TABLE actions(
  action_id TEXT PRIMARY KEY NOT NULL, handler TEXT NOT NULL, -- 只允许已注册的本地函数
  params_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(params_json) AND json_type(params_json)='object')
);
CREATE TABLE event_actions(
  event_id TEXT NOT NULL REFERENCES event_defs, action_id TEXT NOT NULL REFERENCES actions,
  PRIMARY KEY(event_id,action_id)
);
CREATE TABLE tag_subscriptions(
  tag_id TEXT NOT NULL REFERENCES tags, event_id TEXT NOT NULL REFERENCES event_defs,
  wait_ms INTEGER CHECK(wait_ms>=0), PRIMARY KEY(tag_id,event_id)
);
CREATE TABLE person_subscriptions(
  person_id TEXT NOT NULL REFERENCES people, event_id TEXT NOT NULL REFERENCES event_defs,
  enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
  wait_ms INTEGER CHECK(wait_ms>=0), PRIMARY KEY(person_id,event_id)
);
"""


def _tag_guard(operation):
    # A replacement of the only tag must not conflict with the row being replaced.
    skip_old = "AND rowid<>OLD.rowid" if operation == "UPDATE" else ""
    return f"""
CREATE TRIGGER guard_person_tag_{operation.lower()} BEFORE {operation} ON person_tags BEGIN
  SELECT RAISE(ABORT,'is_primary must be zero') WHERE NEW.is_primary IS NOT 0;
  SELECT RAISE(ABORT,'stranger conflicts with other relationships')
  WHERE NEW.tag_id<>'silent' AND EXISTS (
    SELECT 1 FROM person_tags
    WHERE person_id=NEW.person_id AND tag_id<>'silent' {skip_old}
      AND (tag_id='stranger')<>(NEW.tag_id='stranger')
  );
END;
"""


TAG_GUARDS = _tag_guard("INSERT") + _tag_guard("UPDATE")

RESOLVED_SUBSCRIPTIONS = """
-- 标签平级合并。个人可增订或禁用。等待依次取个人事件、个人通用、标签最短明确值、事件默认。
-- 本人设置的联系人静默或任一标签静默优先。外部提醒前重查此视图和当时的勿扰时段。
CREATE VIEW resolved_subscriptions AS
WITH by_tag AS (
  SELECT pt.person_id,s.event_id,min(s.wait_ms) AS wait_ms
  FROM person_tags pt JOIN tag_subscriptions s USING(tag_id) GROUP BY pt.person_id,s.event_id
), candidates AS (
  SELECT person_id,event_id FROM by_tag UNION SELECT person_id,event_id FROM person_subscriptions
)
SELECT c.person_id,c.event_id,coalesce(ps.wait_ms,p.wait_ms,b.wait_ms,e.default_wait_ms) AS wait_ms,
  (p.muted=1 OR EXISTS (
    SELECT 1 FROM person_tags pt JOIN tags t USING(tag_id)
    WHERE pt.person_id=c.person_id AND t.muted=1
  )) AS muted
FROM candidates c JOIN people p USING(person_id) JOIN event_defs e USING(event_id)
LEFT JOIN person_subscriptions ps USING(person_id,event_id) LEFT JOIN by_tag b USING(person_id,event_id)
WHERE coalesce(ps.enabled,1)=1;
"""

EXTENSIONS += TAG_GUARDS + RESOLVED_SUBSCRIPTIONS
EXTENSIONS += """
-- 静默仅阻止提醒，本地跟进与本人出站结案仍可继续。
CREATE VIEW effective_subscriptions AS
SELECT person_id,event_id,wait_ms FROM resolved_subscriptions WHERE muted=0;

-- 3. 一段聊天可对应多项任务。跨段仍未回复时沿用原事项，不重置首次未回复时间。
CREATE TABLE episodes(
  episode_id INTEGER PRIMARY KEY, account_id TEXT NOT NULL, chat_id TEXT NOT NULL,
  person_id TEXT NOT NULL REFERENCES people, started_ms INTEGER NOT NULL,
  last_ms INTEGER NOT NULL CHECK(last_ms>=started_ms), closed_ms INTEGER CHECK(closed_ms>=last_ms),
  FOREIGN KEY(account_id,chat_id) REFERENCES chats
);
CREATE UNIQUE INDEX open_episode ON episodes(account_id,chat_id,person_id) WHERE closed_ms IS NULL;
CREATE TABLE episode_messages(
  episode_id INTEGER NOT NULL REFERENCES episodes, msg_pk INTEGER NOT NULL REFERENCES messages,
  PRIMARY KEY(episode_id,msg_pk)
);
CREATE INDEX episodes_by_message ON episode_messages(msg_pk);
CREATE TABLE followups(
  followup_id INTEGER PRIMARY KEY, account_id TEXT NOT NULL, chat_id TEXT NOT NULL,
  -- 程序以原始消息三元键、事项类型及稳定的子项编号构造，重复识别沿用原键。
  origin_key TEXT NOT NULL UNIQUE,
  person_id TEXT NOT NULL REFERENCES people, event_id TEXT NOT NULL REFERENCES event_defs,
  kind TEXT NOT NULL CHECK(kind IN ('reply','task')),
  state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','done','dismissed')),
  opened_ms INTEGER NOT NULL, due_ms INTEGER, snooze_until_ms INTEGER,
  wake_ms INTEGER GENERATED ALWAYS AS
    (max(coalesce(due_ms,snooze_until_ms),coalesce(snooze_until_ms,due_ms))) VIRTUAL,
  revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
  stage TEXT NOT NULL DEFAULT 'active' CHECK(stage IN ('active','proposal','review')),
  FOREIGN KEY(account_id,chat_id) REFERENCES chats
);
-- 首版只为私聊自动开启 reply。task 要独立确认，回复不能自动完成 task。
CREATE UNIQUE INDEX one_pending_reply ON followups(account_id,chat_id,person_id)
  WHERE kind='reply' AND state='pending';
CREATE INDEX followup_board ON followups(state,wake_ms,person_id);
CREATE TABLE followup_messages(
  followup_id INTEGER NOT NULL REFERENCES followups, msg_pk INTEGER NOT NULL REFERENCES messages,
  role TEXT NOT NULL DEFAULT 'source' CHECK(role IN ('source','reply','evidence')),
  PRIMARY KEY(followup_id,msg_pk)
);
CREATE INDEX followups_by_message ON followup_messages(msg_pk);
-- 关联行按追加管理。跨会话引用应当被拒绝，身份、私聊范围由接入层复核。
CREATE TRIGGER check_episode_source BEFORE INSERT ON episode_messages
WHEN NOT EXISTS (
  SELECT 1 FROM episodes e JOIN messages m USING(account_id,chat_id)
  WHERE e.episode_id=NEW.episode_id AND m.msg_pk=NEW.msg_pk
) BEGIN SELECT RAISE(ABORT,'episode scope mismatch'); END;
CREATE TRIGGER check_item_source BEFORE INSERT ON followup_messages
WHEN NOT EXISTS (
  SELECT 1 FROM followups f JOIN messages m USING(account_id,chat_id)
  WHERE f.followup_id=NEW.followup_id AND m.msg_pk=NEW.msg_pk
) BEGIN SELECT RAISE(ABORT,'followup scope mismatch'); END;

-- 留存状态变更的原因码，不记录聊天正文。一次修订对应一条操作日志。
CREATE TABLE followup_history(
  followup_id INTEGER NOT NULL REFERENCES followups, revision INTEGER NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('pending','done','dismissed')),
  reason_code TEXT NOT NULL, changed_ms INTEGER NOT NULL,
  actor TEXT NOT NULL CHECK(actor IN ('user','engine','reminders')),
  PRIMARY KEY(followup_id,revision)
);

-- 4. 持久计时。事项变更须 revision 加一，旧任务失效。无到期时间的事项仅进入看板。
CREATE TABLE timer_jobs(
  followup_id INTEGER NOT NULL REFERENCES followups, revision INTEGER NOT NULL,
  run_at_ms INTEGER NOT NULL, lease_until_ms INTEGER,
  state TEXT NOT NULL DEFAULT 'ready' CHECK(state IN ('ready','claimed','done','cancelled')),
  PRIMARY KEY(followup_id,revision)
);
CREATE INDEX due_jobs ON timer_jobs(state,run_at_ms);
CREATE TRIGGER schedule_new AFTER INSERT ON followups
WHEN NEW.state='pending' AND NEW.stage='active' AND NEW.wake_ms IS NOT NULL BEGIN
  INSERT INTO timer_jobs(followup_id,revision,run_at_ms)
    VALUES(NEW.followup_id,NEW.revision,NEW.wake_ms);
END;
CREATE TRIGGER schedule_change AFTER UPDATE ON followups BEGIN
  SELECT CASE WHEN NEW.revision<>OLD.revision+1 THEN RAISE(ABORT,'increment revision') END;
  UPDATE timer_jobs SET state='cancelled' WHERE followup_id=OLD.followup_id AND state IN ('ready','claimed');
  INSERT INTO timer_jobs(followup_id,revision,run_at_ms)
    SELECT NEW.followup_id,NEW.revision,NEW.wake_ms WHERE NEW.state='pending' AND NEW.stage='active' AND NEW.wake_ms IS NOT NULL;
END;
-- 领取前还需比较 run_at_ms <= 当前时间。领取、写入业务事件和动作计划使用同一短事务。
CREATE VIEW eligible_timers AS
SELECT j.followup_id,j.revision,j.run_at_ms,f.person_id,f.event_id
FROM timer_jobs j JOIN followups f USING(followup_id,revision)
JOIN effective_subscriptions s USING(person_id,event_id)
WHERE j.state='ready' AND f.state='pending' AND f.stage='active';

-- 5. 事件与动作不复制消息内容。scope_key 必须稳定，可用 msg:42、episode:7、due:9:2。
-- 同一作用范围可命中多个事件，引用同一动作时只运行一次，保留全部命中来源。
CREATE TABLE business_events(
  scope_key TEXT NOT NULL, event_id TEXT NOT NULL REFERENCES event_defs,
  msg_pk INTEGER REFERENCES messages, episode_id INTEGER REFERENCES episodes,
  followup_id INTEGER REFERENCES followups, detected_ms INTEGER NOT NULL,
  CHECK(msg_pk IS NOT NULL OR episode_id IS NOT NULL OR followup_id IS NOT NULL),
  PRIMARY KEY(scope_key,event_id)
);
CREATE INDEX events_by_message ON business_events(msg_pk) WHERE msg_pk IS NOT NULL;
CREATE TABLE action_runs(
  scope_key TEXT NOT NULL, action_id TEXT NOT NULL REFERENCES actions,
  result TEXT NOT NULL DEFAULT 'simulated'
    CHECK(result IN ('simulated','ready','started','succeeded','failed','uncertain','cancelled')),
  updated_ms INTEGER NOT NULL, PRIMARY KEY(scope_key,action_id)
);
CREATE TABLE action_sources(
  scope_key TEXT NOT NULL, action_id TEXT NOT NULL, event_id TEXT NOT NULL,
  PRIMARY KEY(scope_key,action_id,event_id),
  FOREIGN KEY(scope_key,action_id) REFERENCES action_runs,
  FOREIGN KEY(scope_key,event_id) REFERENCES business_events
);
-- 每个事项只维护一条 Apple 提醒映射。回执不明时先对账，禁止直接重建。
CREATE TABLE reminder_links(
  followup_id INTEGER PRIMARY KEY REFERENCES followups, sync_key TEXT NOT NULL UNIQUE,
  -- CalDAV 使用 sync_key 作为稳定 UID，保存集合标识、资源路径与服务端版本。
  external_id TEXT UNIQUE, collection_key TEXT, resource_path TEXT, etag TEXT, synced_revision INTEGER,
  sync_state TEXT NOT NULL DEFAULT 'simulated'
    CHECK(sync_state IN ('simulated','queued','active','completed','uncertain','failed','cancelled')),
  updated_ms INTEGER NOT NULL, UNIQUE(collection_key,resource_path)
);
-- 6. 可删去的示例模板。无真实联系人、无发送权限，处理器名称只供设计参考。
INSERT INTO tags(tag_id,name,muted) VALUES
  ('leader','领导',0),('friend','一般朋友',0),('close_friend','特别好友',0),('classmate','同学',0),('family','家人',0),('partner','伴侣',0),
  ('merchant','商家',0),('stranger','陌生人',0),
  ('course_team','课程小组',0),('shared_plans','共同安排',0),('silent','静默',1);
INSERT INTO event_defs(event_id,matcher,default_wait_ms) VALUES
  ('reply_needed','direct_question',7200000),
  ('material_request','request_with_object',7200000),
  ('plan_confirm','invitation_or_change',7200000),
  ('check_in','explicit_check_in',3600000),
  ('errand_request','specific_errand',3600000),
  ('commitment','confirmed_obligation',0),
  ('reply_seen','linked_outbound',0),
  ('still_pending','timer_rechecked',0),
  ('phone_completed','linked_completion',0);
INSERT INTO tag_subscriptions(tag_id,event_id,wait_ms) VALUES
  ('classmate','reply_needed',7200000),('classmate','material_request',7200000),
  ('classmate','plan_confirm',7200000),('course_team','material_request',NULL),
  ('family','reply_needed',3600000),('family','check_in',3600000),
  ('family','errand_request',3600000),('family','plan_confirm',3600000),
  ('partner','reply_needed',3600000),('partner','plan_confirm',3600000),
  ('shared_plans','plan_confirm',NULL);
-- commitment 等是已有事项的内部状态转换，不能仅凭新来信创建承诺或触发外部写入。
INSERT INTO actions(action_id,handler,params_json) VALUES
  ('reply.open','open_reply','{}'),
  ('task.suggest_material','suggest_task','{"category":"material"}'),
  ('task.suggest_arrival','suggest_task','{"category":"arrival"}'),
  ('task.suggest_errand','suggest_task','{"category":"errand"}'),
  ('task.open','open_task','{}'),
  ('task.plan','open_plan','{}'),
  ('reply.close','close_reply','{}'),
  ('phone.ensure','ensure_reminder','{"mode":"simulate"}'),
  ('phone.accept','sync_completion','{}');
INSERT INTO event_actions VALUES
  ('reply_needed','reply.open'),('material_request','reply.open'),
  ('material_request','task.suggest_material'),('plan_confirm','reply.open'),
  ('plan_confirm','task.plan'),
  ('check_in','reply.open'),('check_in','task.suggest_arrival'),
  ('errand_request','reply.open'),('errand_request','task.suggest_errand'),
  ('commitment','task.open'),('reply_seen','reply.close'),
  ('still_pending','phone.ensure'),('phone_completed','phone.accept');

-- 导入旧监听器的触发回执。无法关联到归档的回执保留原标识，不能触发新业务。
CREATE TABLE legacy_hook_receipts(
  account_id TEXT NOT NULL, chat_id TEXT NOT NULL, message_id TEXT NOT NULL,
  sender_id TEXT NOT NULL, message_at TEXT NOT NULL, triggered_at TEXT NOT NULL, result TEXT NOT NULL,
  msg_pk INTEGER REFERENCES messages ON DELETE SET NULL,
  PRIMARY KEY(account_id,chat_id,message_id)
);
"""

SCHEMA = BASE + MESSAGES + EXTENSIONS
