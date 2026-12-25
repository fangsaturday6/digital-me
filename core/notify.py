"""提醒本人：me 工作台开着就交给它发（点通知能跳到那件事），没开才用 osascript 弹系统通知；
企微提醒要 [notify] wecom = true 并配了本人工号才发。同一个 key 只提醒一次。

先安静（docs/ALWAYS-ON.md 第 8 节）：只推两种——要本人点头的（kind="ask"）和出错了（kind="error"）；
其余（kind="info"）只记进发件箱，在页面的日报里看，不弹、不发企微。
节奏：急事（urgent）随时推；其余同一件事 1 小时只推一次，
[notify] quiet = "22-8" 这段时间里先攒进发件箱，过了由 serve 的发件箱线程按账号各推一条（flush）。
每条推送记一行发件箱（kind=notify、status=sent），本人点开通知时记下 opened_at，日报里算「推了多少、多久点开、多少没点开」。"""
import json
import subprocess
import time

from . import oslib, store
from .connectors.mail import mailbox_prefix
from .mask import mask

MAX_LEN = 120
ALIVE = 30        # 工作台每 5 秒来问一次状态；这么久没来就当它没开
SEEN_EVERY = 10   # 「来过」的时间戳最多这么久写一次库
KEEP = 600        # 待发提醒只留 10 分钟：工作台刚开时不补发更早的
TOLD_KEEP = 3 * 86400   # 告诉过本人的留 3 天，给智能体看
SAME_ITEM = 3600        # 同一件事多久只推一次
PUSH = ("ask", "error")   # 只推这两种
EXPIRE = 86400          # 推出去一天没点开，算过期


def seen(con, now=None):
    """工作台来问状态时记一笔：它开着，并且能发系统通知。"""
    now = int(now or time.time())
    if now - int(store.meta_get(con, "client:seen", 0) or 0) >= SEEN_EVERY:
        store.meta_set(con, "client:seen", now)
        con.commit()


def client_on(con, now=None):
    return int(now or time.time()) - int(store.meta_get(con, "client:seen", 0) or 0) <= ALIVE


def pending(con, now=None):
    """交给工作台发的提醒，旧的在前。工作台自己记着发到了哪个 id。"""
    since = int(now or time.time()) - KEEP
    return [{"id": r["id"], "title": r["title"], "body": r["body"], "item_id": r["item_id"]} for r in con.execute(
        "select id, title, body, item_id from notices where at>=? order by id", (since,))]


def _queue(con, title, body, item, now):
    con.execute("delete from notices where at<?", (now - KEEP,))
    con.execute("insert into notices(title, body, item_id, at) values(?,?,?,?)", (title, body, item, now))
    con.commit()


def _clip(cfg, s):
    return " ".join(mask(str(s or ""), cfg.mask_extra).split())[:MAX_LEN]


def _osa(s):
    return s.replace("\\", "\\\\").replace('"', '\\"')


def quiet(cfg, now=None):
    """现在是不是夜里（[notify] quiet = "22-8"：22 点到第二天 8 点）。没配就不分白天夜里。"""
    spec = str(cfg.extra.get("notify", {}).get("quiet") or "").strip()
    try:
        a, b = (int(x) % 24 for x in spec.split("-"))
    except ValueError:
        return False
    h = time.localtime(now or time.time()).tm_hour
    return (a <= h < b) if a < b else (h >= a or h < b) if a > b else False


def _scope(con, item, conv, log):
    """没有事项的分拣提醒也要按来源隔离。混合来源只在本机看，不自动带给任一邮箱的模型。"""
    scopes = {mailbox_prefix(conv)} if conv else set()
    if item and con is not None:
        try:
            scopes.update(mailbox_prefix(c) for c in store.convs_of(con, item))
        except Exception as e:  # noqa: BLE001  无法核对时不能发企微
            log(f"提醒来源核对失败：{type(e).__name__}")
            return "o:mixed:"
    if len(scopes) > 1 or (item and not scopes):
        return "o:mixed:"
    return next(iter(scopes), "m:")


def _row(con, item, status, t, b, now, kind, scope):
    return con.execute("insert into outbox(item_id,kind,channel,to_name,text,status,at,args) values(?,?,?,?,?,?,?,?)",
                       (item or "", "notify", "", "", b, status, now,
                        json.dumps({"title": t, "kind": kind, "scope": scope}, ensure_ascii=False))).lastrowid


def _told(con, t, b, item, now, scope):
    con.execute("delete from told where at<?", (now - TOLD_KEEP,))
    con.execute("insert into told(title, body, item_id, at, scope) values(?,?,?,?,?)", (t, b, item or "", now, scope))


def send(cfg, title, body, key=None, con=None, runner=subprocess.run, conns=None, log=print, item=None,
         urgent=False, now=None, kind="info", *, conv=None):
    """返回是否交出去了（推出去、夜里攒下、只进日报都算）。所有异常只记日志，不往外抛。
    item 是这条提醒说的那件事的 id，点通知时跳过去；urgent：急事，不管夜里、不管刚推过；
    kind：ask（要本人点头）/ error（出错了）才推，info 只进页面的日报。"""
    now = int(now or time.time())
    mk = f"notify:{key}" if key else None
    if mk and con is not None and store.meta_get(con, mk) is not None:
        return False
    t, b = _clip(cfg, title), _clip(cfg, body)
    scope = _scope(con, item, conv, log)
    if kind not in PUSH:   # 先安静：不推，记下来进日报
        if con is None:
            return False
        try:
            _row(con, item, "quiet", t, b, now, kind, scope)
            _told(con, t, b, item, now, scope)
            if mk:
                store.meta_set(con, mk, now)
            con.commit()
            return True
        except Exception as e:  # noqa: BLE001
            log(f"提醒记账出错：{type(e).__name__}")
            return False
    if con is not None and not urgent:
        try:
            if quiet(cfg, now):   # 夜里：先攒着，过了夜里并成一条推
                _row(con, item, "held", t, b, now, kind, scope)
                if mk:
                    store.meta_set(con, mk, now)
                con.commit()
                return True
            if item and con.execute("select 1 from told where item_id=? and at>?", (item, now - SAME_ITEM)).fetchone():
                log(f"同一件事 1 小时内推过了，这条只在页面上：{t}")
                return False
        except Exception as e:  # noqa: BLE001
            log(f"提醒节奏没算成：{type(e).__name__}")
    sent = False
    try:
        if con is not None and client_on(con, now):
            _queue(con, t, b, item, now)
            sent = True
    except Exception as e:  # noqa: BLE001
        log(f"提醒没交给工作台：{type(e).__name__}")
    if not sent and cfg.guest and con is not None:   # 借住的人：系统弹窗会弹到电脑主人屏幕上，只交给他自己的工作台
        _queue(con, t, b, item, now)
        sent = True
    try:
        res = sent or oslib.toast(f"me · {t}", b, runner) if oslib.WIN else sent or runner(["osascript", "-e", f'display notification "{_osa(b)}" with title "me · {_osa(t)}"'],
                     check=False, timeout=10, capture_output=True)
        sent = sent or getattr(res, "returncode", 1) == 0     # 返回码不是 0 不算发出，不记去重，下一轮还能再发
        if not sent:
            log("系统通知没发出去：返回非 0")
    except Exception as e:  # noqa: BLE001
        log(f"系统通知没发出去：{type(e).__name__}")
    n = cfg.extra.get("notify", {})
    w = (conns or {}).get("wecom")
    if scope == "m:" and n.get("wecom") is True and n.get("wecom_to_employee_no") and w is not None:
        try:
            sent = bool(w.notify_self(f"me · {t}：{b}")) or sent
        except Exception as e:  # noqa: BLE001
            log(f"企微提醒没发出去：{type(e).__name__}")
    if sent and con is not None:
        try:
            _told(con, t, b, item, now, scope)
            _row(con, item, "sent", t, b, now, kind, scope)
            if mk:
                store.meta_set(con, mk, now)
            con.commit()
        except Exception as e:  # noqa: BLE001
            log(f"提醒记账出错：{type(e).__name__}")
    return sent


def flush(cfg, con, conns=None, log=print, runner=subprocess.run, now=None):
    """按账号分别汇总夜间提醒。保留入队时的来源，即使原事项已经被删除或合并。"""
    now = int(now or time.time())
    if quiet(cfg, now):
        return 0
    rows = con.execute("select id, item_id, text, args from outbox where kind='notify' and status='held' order by id").fetchall()
    groups = {}
    for row in rows:
        args = json.loads(row["args"] or "{}")
        scope = args.get("scope") or _scope(con, row["item_id"], None, log)
        groups.setdefault(scope, []).append((row, args.get("title", "")))
    count = 0
    for scope, group in groups.items():
        lines = [f"{title}：{row['text']}" for row, title in group]
        items = {row["item_id"] for row, _ in group}
        if send(cfg, f"夜里攒了 {len(group)} 条", "；".join(lines), con=con, runner=runner, conns=conns, log=log,
                item=next(iter(items)) if len(items) == 1 else None, urgent=True, now=now, kind="ask", conv=scope):
            con.executemany("update outbox set status='merged' where id=?", [(r["id"],) for r, _ in group])
            con.commit()
            count += 1
    return count


def opened(con, item, now=None):
    """本人点开了这件事的通知：记下点开时间（一天内推的、还没点开过的）。返回记了几条。"""
    now = int(now or time.time())
    n = con.execute("update outbox set opened_at=? where kind='notify' and status='sent' and item_id=? and opened_at=0 "
                    "and at>=?", (now, item or "", now - EXPIRE)).rowcount
    con.commit()
    return n


def stats(con, now=None, days=7):
    """近几天的推送：(推了几条, 点开几条, 点开中位要几分钟, 没点开过期几条)。"""
    now = int(now or time.time())
    rows = con.execute("select at, opened_at from outbox where kind='notify' and status='sent' and at>=?",
                       (now - days * 86400,)).fetchall()
    waits = sorted(r["opened_at"] - r["at"] for r in rows if r["opened_at"])
    mid = round(waits[len(waits) // 2] / 60) if waits else 0
    expired = sum(1 for r in rows if not r["opened_at"] and r["at"] < now - EXPIRE)
    return len(rows), len(waits), mid, expired


def quiet_since(con, since):
    """没推、只进日报的提醒。"""
    return [(json.loads(r["args"] or "{}").get("title", ""), r["text"], r["item_id"]) for r in con.execute(
        "select item_id, text, args from outbox where kind='notify' and status='quiet' and at>=? order by id", (since,))]


def told_block(con, now=None, n=20, *, conv=None):
    """最近告诉过本人的（常驻化第 4 阶段）：给分拣和办理看，免得同一件事反复提醒。没有就空串。"""
    since = int(now or time.time()) - TOLD_KEEP
    scope = mailbox_prefix(conv) if conv is not None else None
    rows = con.execute("select title, body, item_id, at from told where at>=? and (? is null or scope=?) "
                       "order by id desc limit ?", (since, scope, scope, n)).fetchall()
    return "\n".join(f"- {time.strftime('%m-%d %H:%M', time.localtime(r['at']))} {r['title']}：{r['body']}"
                     + (f"（事情 {r['item_id']}）" if r["item_id"] else "") for r in rows[::-1])
