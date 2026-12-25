"""定时任务（DESIGN Q72）：每周哪几天、几点，到点自动开一件事去办，和本人点「去办」走同一条路、过同一道权限。

- 电脑关着错过了：开机后补最近的一次，更早的不补。
- 上次那件还没办完：接着那件办，不另开一件；它正在办着，这次就跳过，在列表里说明。
- 「去办」关着：不开办，也不算办过，打开后补最近一次。"""
import re
import time
from datetime import datetime, timedelta

from . import settings, store

SOURCE = "schedule"
MAX = 50
AT_RE = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
DAY_NAMES = "一二三四五六日"


def last_due(days, at, now):
    """最近一次该办的时间点（不晚于 now）。days：'1'..'7' 组成的串，1 是周一。"""
    t = datetime.fromtimestamp(now)
    h, m = map(int, at.split(":"))
    for back in range(8):
        d = (t - timedelta(days=back)).replace(hour=h, minute=m, second=0, microsecond=0)
        if d <= t and str(d.isoweekday()) in days:
            return int(d.timestamp())
    return 0


def next_due(days, at, now):
    t = datetime.fromtimestamp(now)
    h, m = map(int, at.split(":"))
    for ahead in range(8):
        d = (t + timedelta(days=ahead)).replace(hour=h, minute=m, second=0, microsecond=0)
        if d > t and str(d.isoweekday()) in days:
            return int(d.timestamp())
    return 0


def _check(body):
    title, what = " ".join(str(body.get("title") or "").split()), str(body.get("what") or "").strip()
    days, at = body.get("days"), body.get("at")
    days = "".join(sorted({str(d) for d in days})) if isinstance(days, (list, str)) else ""
    if not 1 <= len(title) <= 40:
        return "title", "写个名字，40 个字以内", None
    if not 1 <= len(what) <= 4000:
        return "what", "写清楚要做什么", None
    if not re.fullmatch(r"[1-7]{1,7}", days):
        return "days", "至少选一天", None
    if not isinstance(at, str) or not AT_RE.fullmatch(at):
        return "at", "时间写成 09:00 这样", None
    return "", "", {"title": title, "what": what, "days": days, "at": at}


def save(con, body, sid=None, now=None):
    now = int(now or time.time())
    field, err, d = _check(body)
    if err:
        return {"ok": False, "field": field, "error": err}
    if sid is None:
        if con.execute("select count(*) from schedules").fetchone()[0] >= MAX:
            return {"ok": False, "error": f"最多 {MAX} 个，先删掉几个"}
        sid = con.execute("insert into schedules(title,what,days,at,last_due,created_at) values(?,?,?,?,?,?)",
                          (d["title"], d["what"], d["days"], d["at"], now, now)).lastrowid
    else:
        old = con.execute("select * from schedules where id=?", (sid,)).fetchone()
        if not old:
            return {"ok": False, "error": "找不到这个任务"}
        moved = (old["days"], old["at"]) != (d["days"], d["at"])      # 改了时间：从现在算起，不补以前的
        con.execute("update schedules set title=?, what=?, days=?, at=?, last_due=? where id=?",
                    (d["title"], d["what"], d["days"], d["at"], now if moved else old["last_due"], sid))
    con.commit()
    return {"ok": True, "id": sid}


def switch(con, sid, on, now=None):
    n = con.execute("update schedules set enabled=?, last_due=?, note='' where id=?", (int(on), int(now or time.time()), sid)).rowcount
    con.commit()
    return {"ok": True} if n else {"ok": False, "error": "找不到这个任务"}


def delete(con, sid):
    n = con.execute("delete from schedules where id=?", (sid,)).rowcount
    con.commit()
    return {"ok": True} if n else {"ok": False, "error": "找不到这个任务"}


def to_json(con, cfg, now=None):
    now = int(now or time.time())
    out = []
    for r in con.execute("select * from schedules order by enabled desc, at, id"):
        it = store.get_item(con, r["item_id"]) if r["item_id"] else None
        out.append({"id": r["id"], "title": r["title"], "what": r["what"], "days": r["days"], "at": r["at"], "enabled": bool(r["enabled"]),
                    "next": next_due(r["days"], r["at"], now) if r["enabled"] else 0, "last": r["last_run"] or 0, "note": r["note"],
                    "item_id": it["id"] if it else "", "item_open": bool(it and it["status"] == "open")})
    return {"list": out, "blocked": settings.go_block(cfg)}


def run(con, r, start, now, late=False):
    """办一次。start(item_id, text)：talk.Manager.start。"""
    it = store.get_item(con, r["item_id"]) if r["item_id"] else None
    if it and it["status"] == "open":
        if con.execute("select 1 from talks where item_id=? and status='running'", (it["id"],)).fetchone():
            note = "上次的还在办，这次跳过了"
            con.execute("update schedules set note=? where id=?", (note, r["id"]))
            con.commit()
            return {"ok": False, "error": note, "id": it["id"]}
        iid, text = it["id"], f"又到了「{r['title']}」的时间，上次还没办完，连同这次一起办：{r['what']}"
    else:
        iid = f"t-s{r['id']}-{now}"
        con.execute("insert or ignore into items(id,kind,source,conv,channel,hint,title,place,action,ask,status,created_at,updated_at,last_msg_time) "
                    "values(?,'todo',?,?,?,?,?,'来自 定时任务',?,'','open',?,?,?)",
                    (iid, SOURCE, f"s:{r['id']}", SOURCE, r["title"], r["title"], r["what"], now, now, now))
        text = r["what"] + ("\n（原定的时间电脑没开，现在补办；和时间有关的按现在的情况判断）" if late else "")
    con.commit()
    got = start(iid, text)
    con.execute("update schedules set item_id=?, last_run=?, note=? where id=?", (iid, now, "" if got["ok"] else got["error"], r["id"]))
    con.commit()
    return {**got, "id": iid}


def run_now(con, sid, start, now=None):
    r = con.execute("select * from schedules where id=?", (sid,)).fetchone()
    return run(con, r, start, int(now or time.time())) if r else {"ok": False, "error": "找不到这个任务"}


def fire(con, cfg, start, now=None):
    """到点的开办。先记下这个时间点再开办：中途崩了宁可少办一次，也不重复办。返回开办的事项编号。"""
    now, out = int(now or time.time()), []
    rows = [r for r in con.execute("select * from schedules where enabled=1").fetchall() if last_due(r["days"], r["at"], now) > r["last_due"]]
    if not rows or settings.go_block(cfg):
        return out
    for r in rows:
        due = last_due(r["days"], r["at"], now)
        if not con.execute("update schedules set last_due=? where id=? and last_due=?", (due, r["id"], r["last_due"])).rowcount:
            continue
        con.commit()
        out.append(run(con, r, start, now, late=now - due > 600)["id"])
    return out
