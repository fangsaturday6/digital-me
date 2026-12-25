"""事件收件箱、定时器、在等谁回复（常驻化第 1 阶段，见 docs/ALWAYS-ON.md 第 3、4 节）。

- 事件：一切要智能体处理的事都先写成一行（按 key 去重），由 serve 里的 worker 按分区取走、打包成一次 run。
  分区 = task:<事情id>，同一分区同一时间只有一个 run。
- 定时器：智能体自己设的跟进；到点写成 timer 事件。
- 在等谁：智能体发消息时说要等回复，就登记一条；这个人之后在任何渠道发来的话，拉取时直接归到那件事，
  不再被分拣成新事情（这就是钱明远那次断掉的地方）。
连接由调用方给，写操作由调用方 commit。"""
import json
import re
import time

from .connectors.mail import mailbox_prefix

MAX_TRIES = 3
MAX_TIMERS = 3   # 每件事最多几个活着的跟进
AWAIT_DAYS = 7   # 等一个人回复最多等几天，过了就不再拦他的消息
THREAD_DAYS = 30   # 邮件按主题认回复：原邮件最多是多少天前的
REPLY_PREFIX = re.compile(r"^\s*(?:(?:回复|答复|回覆|re|aw|sv)\s*[:：]\s*)+", re.I)


def part_of(item_id):
    return f"task:{item_id}"


def item_of(part):
    return part[5:] if part.startswith("task:") else ""


def put(con, key, part, kind, now=None, **body):
    """写一个事件；同一个 key 只写一次。返回写没写进去。"""
    return bool(con.execute(
        "insert or ignore into events(key,part,kind,body,at) values(?,?,?,?,?)",
        (key, part, kind, json.dumps(body, ensure_ascii=False), int(now or time.time()))).rowcount)


def ready_parts(con):
    """有待办事件的分区，按最早的事件排。"""
    return [r[0] for r in con.execute(
        "select part from events where status='pending' group by part order by min(id)")]


def has_pending(con, part):
    return bool(con.execute("select 1 from events where part=? and status='pending' limit 1", (part,)).fetchone())


def take(con, part):
    """取走一个分区的全部待办事件，标成正在处理。"""
    rows = con.execute("select * from events where part=? and status='pending' order by id", (part,)).fetchall()
    if rows:
        con.execute(f"update events set status='running' where id in ({','.join('?' * len(rows))})",
                    [r["id"] for r in rows])
    return [{"id": r["id"], "kind": r["kind"], "at": r["at"], **json.loads(r["body"] or "{}")} for r in rows]


def done(con, ids, now=None):
    if ids:
        con.execute(f"update events set status='done', done_at=? where id in ({','.join('?' * len(ids))})",
                    [int(now or time.time()), *ids])


def retry(con, ids):
    """没处理成：退回待办，满 3 次就算失败。"""
    for i in ids:
        con.execute("update events set tries=tries+1, status=case when tries+1>=? then 'failed' else 'pending' end "
                    "where id=?", (MAX_TRIES, i))


def release(con, ids):
    """不是这批消息的错（比如 Claude 登录失效）：原样退回待办，不算重试次数。"""
    if ids:
        con.execute(f"update events set status='pending' where id in ({','.join('?' * len(ids))})", list(ids))


def drop_pending(con, part, now=None):
    """本人叫停：这件事还没处理的事件都不要了。"""
    con.execute("update events set status='done', done_at=? where part=? and status in ('pending','running')",
                (int(now or time.time()), part))


def recover(con):
    """服务重启：正在处理的事件退回待办（算一次重试）。"""
    ids = [r[0] for r in con.execute("select id from events where status='running'")]
    retry(con, ids)
    return len(ids)


# ---------- 定时器 ----------
def add_timer(con, item_id, due, what, by="agent", now=None):
    n = con.execute("select count(*) from timers where item_id=? and status='open' and by='agent'", (item_id,)).fetchone()[0]
    if by == "agent" and n >= MAX_TIMERS:
        return {"ok": False, "error": f"这件事已经有 {MAX_TIMERS} 个跟进了，先取消一个"}
    tid = con.execute("insert into timers(item_id,due,what,by,at) values(?,?,?,?,?)",
                      (item_id, int(due), str(what)[:300], by, int(now or time.time()))).lastrowid
    return {"ok": True, "id": tid}


def cancel_timer(con, item_id, timer_id):
    n = con.execute("update timers set status='cancelled' where id=? and item_id=? and status='open'",
                    (int(timer_id), item_id)).rowcount
    return {"ok": True} if n else {"ok": False, "error": "没有这个跟进，或者已经到点了"}


def open_timers(con, item_id):
    return [dict(r) for r in con.execute(
        "select id, due, what from timers where item_id=? and status='open' order by due", (item_id,))]


def fire_timers(con, now=None):
    """到点的跟进写成事件。返回写了几个。"""
    now = int(now or time.time())
    n = 0
    for t in con.execute("select * from timers where status='open' and due<=? order by due", (now,)).fetchall():
        if not con.execute("update timers set status='fired' where id=? and status='open'", (t["id"],)).rowcount:
            continue
        waiting = [r["person"] for r in con.execute(
            "select person from awaits where timer_id=? and status='open'", (t["id"],))]
        n += put(con, f"timer:{t['id']}", part_of(t["item_id"]), "timer", now, what=t["what"], waiting=waiting)
    return n


# ---------- 在等谁回复 ----------
def add_await(con, item_id, person, addr="", channel="", timer_id=0, now=None):
    return con.execute("insert into awaits(item_id,person,addr,channel,timer_id,at) values(?,?,?,?,?,?)",
                       (item_id, str(person), str(addr or "").lower(), channel, int(timer_id or 0),
                        int(now or time.time()))).lastrowid


def close_item(con, item_id, now=None):
    """事情关了：不再等谁、也不再跟进。"""
    now = int(now or time.time())
    con.execute("update awaits set status='dropped', done_at=? where item_id=? and status='open'", (now, item_id))
    con.execute("update timers set status='cancelled' where item_id=? and status='open' and by='agent'", (item_id,))


def subject_of(content):
    """邮件正文第一行「主题：…」去掉「回复：/Re:」之后的样子；不是邮件返回空。"""
    m = re.match(r"主题：(.*)", content or "")
    return REPLY_PREFIX.sub("", m.group(1)).strip() if m else ""


def people_of(m):
    """一封邮件里的人：发件人 + 收件人 + 抄送（姓名，邮件里也认地址）。"""
    out = {str(m["sender"] or ""), str(m["sender_no"] or "").lower()}
    for line in (m["content"] or "").splitlines()[:4]:
        hit = re.match(r"(收件人|抄送)：(.*)", line)
        if hit:
            out |= {x.strip() for x in re.split(r"[、,，;；]", re.sub(r"等 \d+ 人$", "", hit.group(2)))}
    return out - {""}


def route_replies(con, now=None, me=""):
    """拉取后、分拣前：属于正在办的事的回复，直接归到那件事，不再分拣成新事情。返回归了几条。

    两种认法（docs/ALWAYS-ON.md 3.4）：
    1. 在等这个人（awaits）：公司渠道之间仍然互通，个人 Outlook 只在同一账号里匹配。
    2. 同一封邮件的回复：主题去掉「回复：/Re:」后对得上、收发人有重合，归到原邮件所在的、有办理对话的那件事
       （回复没带回复链时会落到新的邮件会话里，钱明远那封就是这样）。
    归过去的消息标成已处理。事情已经关了的，那条等待作废，消息照常分拣。"""
    now = int(now or time.time())
    live = []
    for w in con.execute("select a.*, i.status as item_status, i.conv from awaits a left join items i on i.id=a.item_id "
                         "where a.status='open'").fetchall():
        if w["item_status"] == "open" and w["at"] > now - AWAIT_DAYS * 86400:
            live.append(w)
        else:
            con.execute("update awaits set status='dropped', done_at=? where id=?", (now, w["id"]))
    threads = _mail_threads(con, now)
    if not live and not threads:
        return 0
    n = 0
    for m in con.execute("select * from messages where processed=0 and inbound=1 order by msg_time").fetchall():
        sender, addr = str(m["sender"] or ""), str(m["sender_no"] or "").lower()
        scope = mailbox_prefix(m["conv"])
        hits = {}
        for w in live:
            if mailbox_prefix(w["conv"]) != scope:
                continue
            if m["msg_time"] >= w["at"] - 60 and ((sender and sender == w["person"]) or (w["addr"] and addr == w["addr"])):
                if not m["channel"].endswith("group") or m["at_me"] or w["channel"] == m["channel"]:
                    hits.setdefault(w["item_id"], (w["person"], "await"))
        subj = subject_of(m["content"]) if m["source"] == "mail" else ""
        if subj:
            mine = people_of(m) - {me}
            for item_id, orig_people, orig_time in threads.get((scope, subj), []):
                if orig_time <= m["msg_time"] and mine & orig_people:
                    hits.setdefault(item_id, (sender, "thread"))
        if not hits:
            continue
        for item_id, (person, via) in hits.items():
            n += put(con, f"reply:{m['key']}:{item_id}", part_of(item_id), "reply", now,
                     msg=m["key"], person=person, via=via, also=len(hits) > 1)
        con.execute("update messages set processed=1 where key=?", (m["key"],))
    return n


def _mail_threads(con, now):
    """按邮箱和主题索引正在办的邮件。手动并入的其他邮箱邮件不能自动唤醒主事项。"""
    out = {}
    rows = con.execute(
        "select i.id as item_id, i.conv as item_conv, m.* from items i join messages m on m.conv=i.conv or m.conv in "
        "(select conv from item_parts c where c.item_id=i.id) or m.conv in "   # 转给它的回复所在的邮件会话也算
        "(select r.conv from events e join messages r on r.key=json_extract(e.body,'$.msg') "
        "where e.part='task:'||i.id and e.kind='reply' and not exists(select 1 from meta where k='not-mine:'||r.key||':'||i.id)) "
        "where i.kind='todo' and i.status='open' and exists(select 1 from talks t where t.item_id=i.id) "
        "and m.source='mail' and m.msg_time>?", (now - THREAD_DAYS * 86400,)).fetchall()
    for r in rows:
        subj = subject_of(r["content"])
        scope = mailbox_prefix(r["conv"])
        if subj and scope == mailbox_prefix(r["item_conv"]):
            out.setdefault((scope, subj), []).append((r["item_id"], people_of(r), r["msg_time"]))
    return out


def not_mine(con, item_id, msg_key):
    """智能体看了说这条不是回这件事的：退回去，下一轮照常分拣。
    同一条同时交给了几件事时，等每件都退回（或处理失败）了才退；有一件收下了（跑完没退）就算它的。"""
    if not con.execute("select 1 from events where key=? and part=?", (f"reply:{msg_key}:{item_id}", part_of(item_id))).fetchone():
        return {"ok": False, "error": "这条消息不是转给这件事的"}
    con.execute("insert into meta(k,v) values(?,?) on conflict(k) do nothing", (f"not-mine:{msg_key}:{item_id}", "1"))
    for e in con.execute("select key, status from events where key like ? and part!=?",
                         (f"reply:{msg_key}:%", part_of(item_id))).fetchall():
        other = e["key"][len(f"reply:{msg_key}:"):]
        if e["status"] != "failed" and not con.execute("select 1 from meta where k=?", (f"not-mine:{msg_key}:{other}",)).fetchone():
            return {"ok": True}      # 别的事还在等它，或者已经收下了
    _resort(con, msg_key)
    return {"ok": True}


def _resort(con, msg_key):
    """退回分拣。分拣看过、是它转过来的（msg: 事件已经有了），按原键再写会被去重吞掉：另写一个「再看一次」的事件，只这一次。"""
    m = con.execute("select conv from messages where key=?", (msg_key,)).fetchone()
    if m and con.execute("select 1 from events where key=?", (f"msg:{msg_key}",)).fetchone():
        put(con, f"msg:{msg_key}:again", f"new:{m['conv']}", "msg", msg=msg_key)
        return
    con.execute("update messages set processed=0 where key=?", (msg_key,))


# ---------- 技能设成「让它自己做」：能办的事自己开办 ----------
def start_item(con, item_id, note, now=None, *, context=""):
    """替本人点「去办」：开一个办理对话、写一个 go 事件，serve 里的办理循环接着跑。已经开办过的不动。返回开没开。"""
    now = int(now or time.time())
    if con.execute("select 1 from talks where item_id=?", (item_id,)).fetchone():
        return False
    tid = con.execute("insert into talks(item_id,status,created_at,updated_at) values(?,'running',?,?)",
                      (item_id, now, now)).lastrowid
    con.execute("insert into talk_events(talk_id,kind,body,at) values(?,?,?,?)",
                (tid, "user", json.dumps({"text": note}, ensure_ascii=False), now))
    put(con, f"auto-go:{item_id}", part_of(item_id), "go", now, text=context)
    return True
