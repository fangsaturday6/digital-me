"""按规则自动回复（DESIGN Q64）：要不要回、回什么由分拣 run 照 RULES.md 判断；这里只放程序的几道保险，规则绕不过去。
1 开关开着；2 只在内部私聊、内部群；3 发件人在通讯录里认得出；4 消息不超过 30 分钟、本人还没回（发送前补拉一次再看）；
5 同一个人 24 小时最多一次；6 一小时最多 20 条，超了自动关掉；结果未知算发过，不重发。"""
import time

from . import settings, store

CHANNELS = ("internal_direct", "internal_group")
FRESH = 1800
PER_PERSON = 86400
PER_HOUR = 20
SAID = ("sending", "sent", "unknown", "undelivered")   # 占 24 小时名额的状态；没送到的也不自动再发
HISTORY = 5
WHY_MAX = 80

def sender_of(ctx, group):
    """最后一条找本人的消息（群里是 @ 本人的那条）。"""
    for m in reversed(ctx):
        if m["inbound"] and (m["at_me"] or not group):
            return m
    return None


def _who(p):
    return f"{p['name']}（{'；'.join(p['depts'])}）"


def history(con, no):
    return con.execute("select * from auto_log where person=? and status in ('sent','unknown','sending') order by at desc limit ?",
                       (no, HISTORY)).fetchall()


def facts(con, cfg, ctx, group, directory, channel):
    """给分拣 run 看的事实：发言人的部门、以前自动回过最后找本人的人什么。返回 (事实, 消息, 人)。"""
    m = sender_of(ctx, group)
    if m is None:
        return "", None, None
    p = directory.find(m["sender_no"], m["sender"])
    seen, lines = set(), []
    for x in ctx:
        if not x["inbound"] or x["sender"] in seen:
            continue
        seen.add(x["sender"])
        q = directory.find(x["sender_no"], x["sender"])
        lines.append(f"- {x['sender']}：" + ("；".join(q["depts"]) if q else "部门查不到"))
    said = history(con, p["no"]) if p else []
    place = {"internal_direct": "公司内部私聊", "internal_group": "公司内部群", "external_direct": "外部私聊",
             "external_group": "外部群（有客户）"}.get(channel, channel)
    text = (f"这是{place}。发言人的部门（来自公司通讯录，可信）：\n" + "\n".join(lines) + "\n以前自动回过最后找你的人："
            + ("\n" + "\n".join(f"- {time.strftime('%m-%d %H:%M', time.localtime(r['at']))}：{r['text']}" for r in said) if said else "没有"))
    text = "\n\n<事实 说明=\"程序查的，可信\">\n" + text.replace("<", "＜").replace(">", "＞") + "\n</事实>"
    who = f"\n最后找{cfg.me}的是：" + (_who(p) if p else f"{m['sender']}（通讯录里查不到）")
    return text.replace("</事实>", who.replace("<", "＜").replace(">", "＞") + "\n</事实>"), m, p


def block_reason(con, cfg, channel, conv, msg, person, now, own=None, mode=None):
    """不能自动发的理由；能发返回空串。发送前会再查一次，own 是这次自己占的那行。"""
    if (mode or settings.load(cfg)["auto"]) == "off" or settings.load(cfg)["disabled"]:
        return "自动回复没开"
    if store.meta_get(con, "paused") == "1":
        return "已暂停"
    if channel not in CHANNELS:
        return "只在公司内部自动回"
    if not person:
        return "发件人在通讯录里认不出"
    if now - msg["msg_time"] > FRESH:
        return "消息超过 30 分钟了"
    if con.execute("select 1 from messages where conv=? and inbound=0 and msg_time>=? limit 1", (conv, msg["msg_time"])).fetchone():
        return "本人已经回了"
    marks = SAID + (("shadow",) if mode == "shadow" else ())
    q = ",".join("?" * len(marks))
    if con.execute(f"select 1 from auto_log where person=? and status in ({q}) and at>? and id!=? limit 1",
                   (person["no"], *marks, now - PER_PERSON, own or 0)).fetchone():
        return "24 小时内已经自动回过这个人"
    return ""


def over_limit(con, now, own=None):
    q = ",".join("?" * len(SAID))
    return con.execute(f"select count(*) from auto_log where status in ({q}) and at>? and id!=?",
                       (*SAID, now - 3600, own or 0)).fetchone()[0] >= PER_HOUR


def latest(con, conn, plan, now, log):
    """发送前补拉一次再判断。返回 (做法, 理由)：ok 可以发；answered 本人回过了，关掉；again 对方又说了，下一轮连新话一起重判；
    failed 没拉成，留给人点。"""
    msg, conv = plan["msg"], plan["conv"]
    try:
        errors = conn.refresh(con, plan["channel"], msg["msg_time"], now, log)
    except Exception as e:  # noqa: BLE001
        con.rollback()
        errors = [f"异常：{e}"]
    if errors:
        log(f"发送前没拉成：{errors}")
        return "failed", "最新消息没拉到，没自动回"
    if con.execute("select 1 from messages where conv=? and inbound=0 and msg_time>=? limit 1", (conv, msg["msg_time"])).fetchone():
        return "answered", "本人已经回了"
    # 分拣完这个会话的消息都标了 processed=1，还是 0 的就是拟稿之后才拉到的；群里只看 @ 本人的和同一个人说的
    rows = con.execute("select at_me, sender, sender_no from messages where conv=? and inbound=1 and processed=0", (conv,)).fetchall()
    if any(plan["channel"].endswith("direct") or r["at_me"] or r["sender"] == msg["sender"] for r in rows):
        return "again", "对方又说了话，下一轮连新的一起重新判断"
    return "ok", ""


def add(con, status, item_id, conv, channel, msg, person, rule, text, now):
    return con.execute("insert into auto_log(item_id,conv,channel,person,name,rule,text,status,msg_key,at) values(?,?,?,?,?,?,?,?,?,?)",
                       (item_id, conv, channel, person["no"], person["name"], rule[:WHY_MAX], text, status, msg["key"], now)).lastrowid


def send(con, cfg, conns, all_cards, plan, now=None, log=print, notify=None):
    """真的发一条。plan = {"item","msg","person","rule","conv","channel"}。"""
    from . import actions, sortdb
    now = int(now or time.time())
    if settings.load(cfg)["auto"] != "on":
        return {"ok": False, "error": "自动回复没开"}
    it = store.get_item(con, plan["item"])
    how, why = latest(con, conns[it["source"]], plan, now, log) if it else ("failed", "找不到这条")
    if how != "ok":
        if how == "answered":
            sortdb.close_answered(con, plan["item"], now)
        elif how == "failed" and it:
            con.execute("update items set ask=? where id=? and status='open' and coalesce(ask,'')=''", (why, plan["item"]))
        con.commit()
        return {"ok": False, "error": why}
    it = store.get_item(con, plan["item"])
    con.execute("begin immediate")       # 限次检查和占位一起做，别的进程插不进来
    why = block_reason(con, cfg, plan["channel"], plan["conv"], plan["msg"], plan["person"], now)
    if not why and settings.load(cfg)["auto"] != "on":
        why = "自动回复没开"
    if not why and over_limit(con, now):
        why = f"一小时内自动回了 {PER_HOUR} 条，已自动关掉"
        con.rollback()
        settings.set_auto(cfg, "off", why)
        if notify:
            notify(why)
        return {"ok": False, "error": why}
    if why or not it or it["status"] != "open" or it["draft"] != plan["text"]:
        con.rollback()
        return {"ok": False, "error": why or "这条已经变了"}
    row = add(con, "sending", plan["item"], plan["conv"], plan["channel"], plan["msg"], plan["person"], plan["rule"], plan["text"], now)
    con.commit()

    def recheck():
        if settings.load(cfg)["auto"] != "on":
            return "自动回复没开"
        return block_reason(con, cfg, plan["channel"], plan["conv"], plan["msg"], plan["person"], now, own=row)
    try:
        r = actions.send(con, cfg, conns, all_cards, plan["item"], None, auto=True, track=False, recheck=recheck)
    except BaseException:
        con.execute("update auto_log set status='unknown' where id=?", (row,))
        con.commit()
        raise
    cur = store.get_item(con, plan["item"])
    st = "sent" if r.get("ok") or r.get("sent") else "unknown" if cur and cur["status"] == "unknown" else "failed"
    con.execute("update auto_log set status=?, ext_id=? where id=?", (st, str(r.get("message_id") or ""), row))
    con.commit()
    return r


def to_json(con, limit=100):
    rows = con.execute("select * from auto_log order by at desc, id desc limit ?", (limit,)).fetchall()
    return [{k: r[k] for k in ("id", "item_id", "name", "channel", "rule", "text", "status", "at")} for r in rows]
