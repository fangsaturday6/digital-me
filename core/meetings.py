"""会议对话：列表、整场原话、标哪个是我、重新找待办、从原话里直接立一件事。网页和 Agent 都走这里。"""
import hashlib
import json
import time
from pathlib import Path

from . import settings, store
from .mask import mask

BEFORE, AFTER = 12, 8      # 一件事的原话前后各带几句
TEXT_MAX = 500


def start_of(mid, rows=()):
    """开始时间：编号就是开始时刻；不是就用第一句。"""
    try:
        return int(time.mktime(time.strptime(mid, "%Y-%m-%d_%H%M%S")))
    except ValueError:
        return rows[0]["msg_time"] if rows else 0


def rows_of(con, mid):
    return con.execute("select * from messages where conv=? and source='meetings' order by msg_time, rowid", (f"m:{mid}",)).fetchall()


def title_of(cfg, title, mid, t):
    return mask(title or "", cfg.mask_extra) or time.strftime("%m-%d %H:%M 的会", time.localtime(t))


def list_json(con, cfg):
    out = []
    todos = dict(con.execute("select conv, count(*) from items where source='meetings' and kind='todo' and status='open' group by conv").fetchall())
    for r in con.execute("select conv, max(room_id) title, min(msg_time) a, max(msg_time) b, count(*) n, min(processed) done, "
                         "max(case when inbound=0 then sender_no end) me from messages where source='meetings' group by conv order by a desc"):
        mid = r["conv"][2:]
        t = start_of(mid) or r["a"]
        out.append({"id": mid, "title": title_of(cfg, r["title"], mid, t), "start": t, "minutes": max(1, round((r["b"] - t) / 60)),
                    "lines": r["n"], "finding": not r["done"], "me": r["me"] or "", "todos": todos.get(r["conv"], 0)})
    return out


def msgs_json(con, cfg, mid):
    """整场对话；没有这场返回 None。hit：已经有事从这句看出来。
    有整理稿时 polished 为真，每句多一个 clean：整理后的文字，空串是整理时去掉了的口头禅。"""
    rows = rows_of(con, mid)
    if not rows:
        return None
    hits = set()
    for it in con.execute("select msg_keys from items where conv=? and status in ('open','done') "
                          "union all select msg_keys from item_parts where conv=?", (f"m:{mid}", f"m:{mid}")):
        hits.update(_keys(it["msg_keys"]))
    from .connectors.meetings import polished      # 它要用这个模块，放在顶上会绕圈
    folder = cfg.extra.get("meetings", {}).get("dir")
    clean = polished(Path(folder).expanduser(), mid, [(r["msg_time"], r["sender_no"], r["content"]) for r in rows]) if folder else None
    speakers = {}
    for r in rows:
        speakers[r["sender_no"]] = speakers.get(r["sender_no"], 0) + 1
    return {"polished": clean is not None,
            "speakers": [{"name": s, "lines": n} for s, n in sorted(speakers.items(), key=lambda x: -x[1])],
            "msgs": [{"key": r["key"], "who": "我" if not r["inbound"] else r["sender"], "mine": not r["inbound"],
                      "time": time.strftime("%H:%M:%S", time.localtime(r["msg_time"])), "t": r["msg_time"],
                      "text": mask(r["content"], cfg.mask_extra), "hit": r["key"] in hits,
                      **({"clean": mask(clean[i], cfg.mask_extra)} if clean is not None else {})} for i, r in enumerate(rows)]}


def set_me(con, cfg, mid, speaker):
    """标哪个说话人是本人（空串 = 没标），然后重新找一遍待办。"""
    rows = rows_of(con, mid)
    if not rows:
        return {"ok": False, "error": "找不到这场会"}
    if not isinstance(speaker, str) or (speaker and speaker not in {r["sender_no"] for r in rows}):
        return {"ok": False, "error": "这场会里没有这个人"}
    store.meta_set(con, f"meeting:me:{mid}", speaker)
    con.execute("update messages set inbound=case when sender_no=? then 0 else 1 end, "
                "sender=case when sender_no=? then ? else sender_no end where conv=? and source='meetings'",
                (speaker, speaker, cfg.me, f"m:{mid}"))
    con.commit()
    return find(con, cfg, mid) if settings.load(cfg)["todos"] else {"ok": True}


def find(con, cfg, mid):
    """（重新）从整场对话里找待办：下一轮分拣时做。"""
    if not settings.load(cfg)["todos"]:
        return {"ok": False, "error": settings.TODOS_OFF}
    n = con.execute("update messages set processed=0 where conv=? and source='meetings'", (f"m:{mid}",)).rowcount
    # 上一遍的分拣事件（long:m:<编号>:<时间>）还在表里，按同样的键再写会被去重吞掉：看完了的清掉，正在看的留着
    pre = f"long:m:{mid}:"
    con.execute("delete from events where substr(key, 1, ?)=? and status in ('done','failed')", (len(pre), pre))
    store.long_reset(con, f"m:{mid}")
    con.commit()
    return {"ok": True} if n else {"ok": False, "error": "找不到这场会"}


def add_todo(con, cfg, mid, text, keys):
    """本人从这场会里直接立一件事。"""
    if not settings.load(cfg)["todos"]:
        return {"ok": False, "error": settings.TODOS_OFF}
    rows = rows_of(con, mid)
    if not rows:
        return {"ok": False, "error": "找不到这场会"}
    text = " ".join(text.split()) if isinstance(text, str) else ""
    if not 1 <= len(text) <= TEXT_MAX:
        return {"ok": False, "error": f"写清要办什么，1 到 {TEXT_MAX} 个字"}
    have = [r["key"] for r in rows]
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys) or not set(keys) <= set(have):
        return {"ok": False, "error": "选的原话不在这场会里"}
    keys = [k for k in have if k in set(keys)]
    now = int(time.time())
    title = title_of(cfg, rows[0]["room_id"], mid, start_of(mid, rows))
    tid = "t-" + hashlib.sha1(f"m:{mid}|{text}|{time.time_ns()}".encode()).hexdigest()[:10]
    con.execute("""insert into items(id,kind,source,conv,channel,title,place,action,ask,status,created_at,updated_at,last_msg_time,msg_keys)
                   values(?,'todo','meetings',?,'meeting',?,?,?,'','open',?,?,?,?)""",
                (tid, f"m:{mid}", text[:30], f"来自 会议：{title.replace(' · ', ' ')} · 会议", text, now, now, rows[-1]["msg_time"], json.dumps(keys)))
    con.commit()
    return {"ok": True, "id": tid}


def _keys(s):
    try:
        v = json.loads(s or "[]")
    except ValueError:
        return []
    return [k for k in v if isinstance(k, str)] if isinstance(v, list) else []


def around(con, item):
    """一件会议待办的原话，前后各带几句；没引到原话就给最后几句。"""
    rows = rows_of(con, item["conv"][2:])
    keys = set(_keys(item["msg_keys"]))
    for m in con.execute("select msg_keys from item_parts where item_id=?", (item["id"],)):
        keys.update(_keys(m["msg_keys"]))
    want = {j for i, r in enumerate(rows) if r["key"] in keys for j in range(i - BEFORE, i + AFTER + 1)}
    got = [r for i, r in enumerate(rows) if i in want]
    return got or rows[-(BEFORE + AFTER):]


def full_text(con, cfg, item):
    """整场对话的纯文字（打过码），给办这件事的时候查。"""
    return "\n".join(f"[{time.strftime('%H:%M:%S', time.localtime(r['msg_time']))}] "
                     f"{r['sender']}{'（我）' if not r['inbound'] else ''}：{mask(r['content'], cfg.mask_extra)}"
                     for r in rows_of(con, item["conv"][2:]))
