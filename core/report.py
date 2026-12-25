"""每天早上的日报：昨天它自己办完的、等本人拍板的、等别人的事里过期和今天到期的、没推送的提醒、推送情况、拉取状态。
纯文本，最多 40 行。出好了写进发件箱（kind=digest），由发件箱线程交到页面（docs/ALWAYS-ON.md 第 8 节）。"""
import json
import time
from datetime import date, datetime, timedelta

from . import memory as memory_mod
from . import connectors, settings, store
from .mask import mask

MAX_LINES = 40
TOP_DONE = 5
SENT_MAX = 40
COMMIT_MAX = 8      # 过期、今天到期各最多列几条


def _day_start(now):
    d = datetime.fromtimestamp(now).date()
    return d, int(datetime(d.year, d.month, d.day).timestamp())


def _one(s, n=None):
    s = " ".join(str(s or "").split())
    return s[:n] if n else s


def _done_yesterday(con, m, start, off="1=1"):
    y0 = int(datetime.combine(datetime.fromtimestamp(start).date() - timedelta(days=1), datetime.min.time()).timestamp())
    rows = con.execute("select * from items where ((auto=1 and status='sent') "
                       "or (kind='todo' and status='done' and (ai_done=1 or auto=1))) "
                       "and updated_at>=? and updated_at<? and " + off + " order by updated_at", (y0, start)).fetchall()
    out = [f"## 昨天它自己办完了 {len(rows)} 件"]
    for r in rows[:TOP_DONE]:
        if r["kind"] == "todo":   # 让它去办、自动办完的待办：标题 + 结论第一行
            first = (r["closed_why"] or r["sent_text"] or "").split("\n")[0]
            out.append(f"- 办了{_one(m(r['title'] or ''), 20)}：{_one(m(first), SENT_MAX)}")
            continue
        who = r["to_name"] or r["title"] or "对方"
        out.append(f"- 回了{_one(m(who), 20)}：{_one(m(r['sent_text'] or r['draft'] or ''), SENT_MAX)}")
    return out


def _waiting(con, off="1=1", todos=True):
    n = {k: con.execute("select count(*) from items where kind=? and status='open' and coalesce(archived,0)=0 and " + off,
                        (k,)).fetchone()[0] for k in ("reply", "todo")}
    p = con.execute("select count(*) from proposals where status='open'").fetchone()[0]
    if not todos:
        return [f"## 等你拍板 {n['reply'] + p} 件", f"- 回复 {n['reply']} · 提议 {p}"]
    return [f"## 等你拍板 {n['reply'] + n['todo'] + p} 件", f"- 回复 {n['reply']} · 待办 {n['todo']} · 提议 {p}"]


def _commitments(cfg, today, m):
    try:
        mems = memory_mod.load_all(cfg).values()
    except Exception:  # noqa: BLE001  记忆读不了不拖垮日报
        return ["## 等别人", "- 记忆暂时读不了"]
    late, due_today = [], []
    for x in mems:
        if x.type != "commitment" or x.meta.get("status") != "open":
            continue
        try:
            due = date.fromisoformat(str(x.meta.get("due", "")).strip())
        except ValueError:
            continue
        if due < today:
            late.append((due, x))
        elif due == today:
            due_today.append((due, x))
    out = ["## 等别人"]
    if not late and not due_today:
        return out + ["- 没有过期或今天到期的"]
    for label, group in (("已过期", late), ("今天到期", due_today)):
        group.sort(key=lambda t: (t[0], t[1].name))
        for due, x in group[:COMMIT_MAX]:
            out.append(f"- {label}（{due.strftime('%m-%d')}）：{_one(m(x.description), 60)}")
        if len(group) > COMMIT_MAX:
            out.append(f"- {label}还有 {len(group) - COMMIT_MAX} 件没列出")
    return out


QUIET_MAX = 8


def _quiet(con, m, start):
    """昨天到现在没推、只进日报的提醒。"""
    from . import notify
    rows = notify.quiet_since(con, start - 86400)
    if not rows:
        return []
    return [f"## 没推送的提醒 {len(rows)} 条"] + [f"- {_one(m(t), 30)}：{_one(m(b), 80)}" for t, b, _ in rows[:QUIET_MAX]]


def _pushes(con, now):
    """近 7 天推送：推了几条、多久点开、没点开过期几条（先安静，看推得值不值）。"""
    from . import notify
    n, opened, mid, expired = notify.stats(con, now)
    if not n:
        return ["## 推送（近 7 天）：没推过"]
    return [f"## 推送（近 7 天）：推了 {n} 条，点开 {opened} 条" + (f"（一般 {mid} 分钟后点开）" if opened else "")
            + (f"，{expired} 条一天没点开" if expired else "")]


def build(con, cfg, now):
    def m(s):
        return mask(s or "", cfg.mask_extra)
    today, start = _day_start(now)
    err = store.meta_get(con, "last_error", "") or ""
    todos = settings.load(cfg)["todos"]
    lines = [f"# {today.strftime('%m-%d')} 日报", ""]
    for part in (_done_yesterday(con, m, start, connectors.off_sql(cfg)), _waiting(con, connectors.off_sql(cfg), todos),
                 *([_commitments(cfg, today, m)] if todos else []), _quiet(con, m, start), _pushes(con, now),
                 [f"## 拉取：{_one(m(err), 80) if err else '正常'}"]):
        lines += part + [""]
    lines = lines[:-1]
    if len(lines) > MAX_LINES:
        lines = lines[:MAX_LINES - 1] + ["……"]
    return "\n".join(lines)


def save(con, text, now):
    store.meta_set(con, "report:latest", text)
    store.meta_set(con, "report:at", int(now if now is not None else time.time()))
    con.commit()


def publish(con, cfg, now, conns=None, runner=None):
    """生成日报，写进发件箱（kind=digest），由发件箱线程交到页面。返回日报全文。"""
    text = build(con, cfg, now)
    con.execute("insert into outbox(item_id,kind,channel,to_name,text,status,at,next_at,args) values(?,?,?,?,?,?,?,?,?)",
                ("", "digest", "page", cfg.me, text, "retry", now, now,
                 json.dumps({"day": time.strftime("%Y-%m-%d", time.localtime(now))})))
    con.commit()
    return text


def deliver(con, cfg, row, now, conns=None, runner=None):
    """发件箱线程交日报：存到页面，记一笔「日报好了」（不推，进页面）。"""
    from . import notify
    save(con, row["text"], now)
    con.execute("update outbox set status='sent' where id=?", (row["id"],))
    kw = {"runner": runner} if runner is not None else {}
    notify.send(cfg, "日报好了", row["text"].split("\n", 1)[0].lstrip("# "),
                key=f"report:{json.loads(row['args'] or '{}').get('day', '')}", con=con, conns=conns, **kw)
    con.commit()
