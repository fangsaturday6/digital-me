"""一个人一个 SQLite 库：messages（所有来源的原始消息）、items（回复项/待办）、feedback（本人反馈）、meta。

连接不跨线程共享，每个线程/请求自己 connect；写操作由调用方 commit。
"""
import sqlite3
import time
from pathlib import Path

SCHEMA = """
create table if not exists messages(
  key text primary key not null, source text, channel text, conv text, room_id text, sender text, sender_no text,
  receiver text, msg_time int, msg_type text, content text, inbound int, at_me int, processed int default 0);
create index if not exists messages_conv on messages(conv, msg_time);
create index if not exists messages_pending on messages(processed, msg_time);
create table if not exists items(
  id text primary key, kind text, source text, conv text, channel text, card text default '', hint text default '',
  title text, place text, to_name text, draft text, action text, ask text, status text default 'open',
  auto int default 0, created_at int, updated_at int, last_msg_time int, sent_text text, ext_id text, send_status text,
  archived int default 0, orig_title text, orig_action text, card_by_me int default 0, link text default '');
create table if not exists feedback(
  id integer primary key autoincrement, item_id text, card text, kind text, outcome text,
  reason text default '', before text default '', after text default '', at int, distilled int default 0);
create index if not exists feedback_card on feedback(card, id);
create table if not exists proposals(
  id text primary key, kind text, card text default '', title text, body text default '{}',
  status text default 'open', created_at int, decided_at int);
create index if not exists proposals_open on proposals(status, kind, card);
create table if not exists runs(
  id integer primary key autoincrement, item_id text, card text, status text,
  plan text default '', approved text default '', auto int default 0,
  summary text default '', findings text default '', undo text default '', ask text default '',
  error text default '', calls text default '[]', created_at int, updated_at int, ended_at int);
create index if not exists runs_item on runs(item_id, id);
create index if not exists runs_status on runs(status, id);
create table if not exists talks(
  id integer primary key autoincrement, item_id text, status text, session text default '', error text default '',
  model text default '', created_at int, updated_at int);
create index if not exists talks_item on talks(item_id, id);
create table if not exists talk_events(
  id integer primary key autoincrement, talk_id int, kind text, body text default '{}', at int);
create index if not exists talk_events_talk on talk_events(talk_id, id);
create table if not exists talk_asks(
  id integer primary key autoincrement, talk_id int, tool text, input text default '{}', status text default 'open',
  reply text default '', at int, decided_at int);
create index if not exists talk_asks_talk on talk_asks(talk_id, status);
create table if not exists grants(
  id integer primary key autoincrement, kind text, kind_label text, act text, label text, at int,
  uses int default 0, used_at int, unique(kind, act));
create table if not exists auto_log(
  id integer primary key autoincrement, item_id text, conv text, channel text, person text, name text,
  rule text default '', text text default '', status text, msg_key text, ext_id text default '', at int,
  rule_id text default '');
create index if not exists auto_log_person on auto_log(person, at);
create table if not exists rule_events(
  id integer primary key autoincrement, rule_id text not null, status text not null, name text, text text,
  item_id text default '', at int not null);
create index if not exists rule_events_rule on rule_events(rule_id, at);
create table if not exists meta(k text primary key, v text);
create table if not exists notices(id integer primary key autoincrement, title text, body text, item_id text, at integer);
create table if not exists told(id integer primary key autoincrement, title text, body text, item_id text, at integer,
  scope text default 'm:');
create table if not exists events(
  id integer primary key autoincrement, key text unique, part text, kind text, body text default '{}',
  status text default 'pending', tries int default 0, at int, done_at int);
create index if not exists events_part on events(status, part, id);
create table if not exists schedules(
  id integer primary key autoincrement, title text, what text, days text, at text, enabled int default 1,
  last_due int default 0, last_run int default 0, item_id text default '', note text default '', created_at int);
create table if not exists timers(
  id integer primary key autoincrement, item_id text, due int, what text, by text default 'agent',
  status text default 'open', at int);
create index if not exists timers_due on timers(status, due);
create table if not exists awaits(
  id integer primary key autoincrement, item_id text, person text, addr text default '', channel text default '',
  timer_id int default 0, status text default 'open', at int, done_at int);
create index if not exists awaits_open on awaits(status, person);
create table if not exists item_parts(
  id text primary key, item_id text, kind text default 'todo', source text, conv text, channel text, card text default '',
  hint text default '', title text, place text, action text, msg_keys text default '[]', last_msg_time int,
  created_at int, people text default '');
create index if not exists item_parts_item on item_parts(item_id);
create table if not exists outbox(
  id integer primary key autoincrement, item_id text, kind text, channel text, to_name text, text text,
  status text, ext_id text default '', error text default '', at int,
  tries int default 0, next_at int default 0, args text default '', opened_at int default 0);
"""

MSG_COLS = ("key", "source", "channel", "conv", "room_id", "sender", "sender_no", "receiver",
            "msg_time", "msg_type", "content", "inbound", "at_me", "quoted", "addrs", "mail_files")


def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("pragma journal_mode=wal")
    con.execute("pragma busy_timeout=30000")
    con.execute("pragma synchronous=normal")
    con.executescript(SCHEMA)
    _migrate(con)
    return con


# 旧库缺的列：SCHEMA 是 create if not exists，已有的表不会自己长出新列
NEW_COLS = {"messages": {"quoted": "text default ''",   # 邮件回信里引用的往来（页面不显示，接不上原来那串时给模型看）
                         "mail_files": "text default ''",   # 主邮箱的附件清单（JSON）
                         "addrs": "text default ''"},   # 邮件的收件人、抄送地址（JSON），办理时给模型挑回给谁
            "items": {"orig_title": "text", "orig_action": "text", "card_by_me": "int default 0",
                      "link": "text default ''", "msg_keys": "text default '[]'", "merged_into": "text default ''",
                      "closed_why": "text default ''", "ai_done": "int default 0", "reopened_at": "int default 0", "mem": "text default '[]'",
                      "people": "text default ''"},   # 这件事里的人和各自身份（分拣时模型看出来的），办理时给智能体看
            "told": {"scope": "text default 'm:'"},  # 既有提醒来自工作渠道
            "runs": {"mem": "text default '[]'"},
            "auto_log": {"rule_id": "text default ''"},
            "feedback": {"distilled": "int default 0"},
            "talk_asks": {"remember": "text default ''", "fp": "text default ''", "used": "int default 0"},
            "talks": {"seen": "int default 0", "deferred": "text default ''", "home": "text default ''"},
            "outbox": {"tries": "int default 0", "next_at": "int default 0", "args": "text default ''",
                       "opened_at": "int default 0"}}


def _migrate(con):
    for table, cols in NEW_COLS.items():
        have = {r["name"] for r in con.execute(f"pragma table_info({table})")}
        for col, typ in cols.items():
            if col not in have:
                try:
                    con.execute(f"alter table {table} add column {col} {typ}")
                except sqlite3.OperationalError as e:   # 另一个进程刚好同时补了
                    if "duplicate column" not in str(e).lower():
                        raise
    con.execute("create index if not exists outbox_due on outbox(status, next_at)")   # 旧库补完列才能建
    con.execute("create index if not exists auto_log_rule on auto_log(rule_id, at)")
    if not meta_get(con, "migrated:ai_done"):
        # 旧版正常办完时，同一秒更新事项和对话并写下归档记录。对话清理后仍要保留归类。
        con.execute("""
            update items set ai_done=1
            where kind='todo' and status='done' and closed_why!='' and exists (
                select 1 from talks t join talk_events e on e.talk_id=t.id
                where t.id=(select max(id) from talks where item_id=items.id)
                  and t.status='idle' and t.updated_at=items.updated_at
                  and e.id=(select max(id) from talk_events where talk_id=t.id)
                  and e.kind='note' and json_valid(e.body)
                  and json_extract(e.body,'$.text') in ('办完了，归到「办完」','办完了，归到「已处理」')
            )""")
        meta_set(con, "migrated:ai_done", 1)
    # 「已合并」不再是事情的一种状态（docs/ALWAYS-ON.md 第 7 节）：并进来的那几段挪进 item_parts，事情表里只留真正的事
    if con.execute("select 1 from items where status='merged' limit 1").fetchone():
        con.execute("insert or ignore into item_parts(id,item_id,kind,source,conv,channel,card,hint,title,place,action,"
                    "msg_keys,last_msg_time,created_at,people) select id,merged_into,kind,source,conv,channel,card,hint,"
                    "title,place,action,coalesce(msg_keys,'[]'),last_msg_time,created_at,coalesce(people,'') "
                    "from items where status='merged'")
        con.execute("delete from items where status='merged'")
    con.commit()


def meta_get(con, k, default=None):
    r = con.execute("select v from meta where k=?", (k,)).fetchone()
    return r["v"] if r else default


def meta_set(con, k, v):
    con.execute("insert into meta(k,v) values(?,?) on conflict(k) do update set v=excluded.v", (k, str(v)))


def insert_message(con, m, processed=0):
    """按 key 去重。返回新增条数（0 或 1）。已存在但缺工号时补上工号。processed=1：只入库，不进分拣（回拉历史用）。"""
    if not m.get("key"):
        raise ValueError("消息缺少 key")
    cols = (*MSG_COLS, "processed")
    cur = con.execute(f"insert or ignore into messages({','.join(cols)}) values({','.join('?' * len(cols))})",
                      [*(m.get(c) for c in MSG_COLS), 1 if processed else 0])
    if not cur.rowcount and m.get("sender_no"):
        con.execute("update messages set sender_no=? where key=? and sender_no is null", (m["sender_no"], m["key"]))
    return cur.rowcount


def long_state(con, conv):
    """长会话看到第几段、这一遍的代号。"""
    n, _, gen = str(meta_get(con, f"long:{conv}", "") or "").partition("|")
    return (int(n) if n.isdigit() else 0), gen


def long_reset(con, conv):
    """从头再看一遍；正在看的那一遍作废。"""
    meta_set(con, f"long:{conv}", f"0|{time.time_ns()}")


def parts(con, item_id, other_than="", no_meetings=False):
    """并进这件事的那几段（来自哪个会话、哪几条消息、当时的说法），旧的在前。"""
    rows = con.execute("select * from item_parts where item_id=? order by created_at, id", (item_id,)).fetchall()
    return [r for r in rows if (not other_than or r["conv"] != other_than) and not (no_meetings and r["source"] == "meetings")]


def convs_of(con, item_id):
    """这件事牵涉的会话：自己的、并进来的、转给它的回复所在的（智能体 not_mine 退回的不算）。
    分拣或等回复转来的邮件不进 item_parts，不算上的话回信时按编号找不到那封（12-17 实测：领导回「同意」的那封就这样回不上）。"""
    it = con.execute("select conv from items where id=?", (item_id,)).fetchone()
    out = [it["conv"]] if it else []
    out += [r["conv"] for r in con.execute("select conv from item_parts where item_id=?", (item_id,))]
    out += [r["conv"] for r in con.execute(
        "select m.conv from events e join messages m on m.key=json_extract(e.body,'$.msg') "
        "where e.part=? and e.kind='reply' and not exists(select 1 from meta where k='not-mine:'||m.key||':'||?)",
        (f"task:{item_id}", item_id))]
    return list(dict.fromkeys(c for c in out if c))


def add_part(con, item_id, row, now=None):
    """一件事（或新看出来的一段）并进 item_id。row 带着 items 那几列。"""
    con.execute("insert or replace into item_parts(id,item_id,kind,source,conv,channel,card,hint,title,place,action,"
                "msg_keys,last_msg_time,created_at,people) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (row["id"], item_id, row["kind"] or "todo", row["source"], row["conv"], row["channel"], row["card"] or "",
                 row["hint"] or "", row["title"], row["place"], row["action"], row["msg_keys"] or "[]",
                 row["last_msg_time"], row["created_at"] or now or 0, row["people"] or ""))


def get_item(con, item_id):
    return con.execute("select * from items where id=?", (item_id,)).fetchone()


def get_run(con, run_id):
    return con.execute("select * from runs where id=?", (run_id,)).fetchone()


def update_item(con, item_id, **fields):
    """字段名只能来自代码，不能来自外部输入。"""
    sets = ", ".join(f"{k}=?" for k in fields)
    con.execute(f"update items set {sets} where id=?", (*fields.values(), item_id))
