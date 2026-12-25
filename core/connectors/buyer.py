"""采购数字人：只读它本机接口的两个 GET。它在等本人回答的问题、等本人确认的草稿直接变成待办，不经过模型。
本人去采购数字人自己的页面里处理；那边处理完，这边的待办下一轮自动关掉。"""
import json

from .. import feedback, store
from ..http import http_text
from ..mask import mask
from .base import Connector

DEFAULT_URL = "http://127.0.0.1:8790"
PLACE = "来自 采购数字人"
DOWN = "采购数字人没开"
BAD_SHAPE = "采购数字人返回的内容看不懂"


class Buyer(Connector):
    name = "buyer"
    replies = False
    distill = False     # 采购数字人的问题和草稿不是本人的一类活，不拿去建技能
    actions = ()

    def __init__(self, cfg, http=None):
        self.cfg = cfg
        self.url = (cfg.extra.get("buyer", {}).get("url") or DEFAULT_URL).rstrip("/")
        self.http = http or http_text

    def _get(self, path):
        return json.loads(self.http("GET", self.url + path, {"Accept": "application/json"}, None, 10))

    def _todo(self, con, iid, title, action, hint, conv, now, refresh=False):
        con.execute(f"""insert into items(id,kind,source,conv,channel,hint,title,place,action,ask,status,
                          created_at,updated_at,last_msg_time)
            values(?,'todo',?,?,?,?,?,?,?,'','open',?,?,?)
            on conflict(id) do {"update set title=excluded.title, action=excluded.action, updated_at=excluded.updated_at where items.status='open' and items.title<>excluded.title" if refresh else "nothing"}""",
                    (iid, self.name, conv, "buyer", hint, title, PLACE, action, now, now, now))

    def _reopen(self, con, iid, title, action, now):
        """本连接器自己关掉的（最近一条反馈是 bypassed），又出现在列表里就重开；本人办完、驳回的不动。
        但只要它从列表里消失过（buyer:gone 标记），再出现就是新的一件事：不管谁关的都重开，并清掉标记。"""
        gone = f"buyer:gone:{iid}"
        if store.meta_get(con, gone) is not None:
            con.execute("update items set status='open', ai_done=0, closed_why='', title=?, action=?, updated_at=? where id=? "
                        "and status in ('done','dropped','answered')", (title, action, now, iid))
            con.execute("delete from meta where k=?", (gone,))
            return
        last = con.execute("select outcome from feedback where item_id=? order by id desc limit 1", (iid,)).fetchone()
        if last and last["outcome"] == "bypassed":
            con.execute("update items set status='open', ai_done=0, closed_why='', title=?, action=?, updated_at=? where id=? and status='done'",
                        (title, action, now, iid))

    def pull(self, con, now, log):
        try:
            asks, pending = self._get("/api/asks"), self._get("/api/pending")
        except Exception as e:  # noqa: BLE001  拿不到就什么都不关，免得误关
            log(f"采购数字人：没连上（{type(e).__name__}）")
            store.meta_set(con, "buyer:down", "1")
            con.commit()
            return [DOWN]
        tickets = pending.get("tickets") if isinstance(pending, dict) else None
        if not isinstance(asks, list) or not isinstance(tickets, list):
            log("采购数字人：返回的结构不对")
            return [BAD_SHAPE]
        store.meta_set(con, "buyer:down", "0")
        mx = self.cfg.mask_extra
        seen = set()
        for a in asks:
            if not isinstance(a, dict) or a.get("id") is None or (a.get("status") or "open") != "open":
                continue
            q = mask(" ".join(str(a.get("question") or "").split()), mx)
            iid = f"b-ask-{a['id']}"
            seen.add(iid)
            title = "采购数字人在问：" + q[:30]
            self._reopen(con, iid, title, q, now)
            self._todo(con, iid, title, q, "回答采购数字人", f"b:{a.get('ticket_id') or ''}", now)
        for t in tickets:
            if not isinstance(t, dict) or t.get("ticket_id") is None:
                continue
            n = sum(int(t.get(k) or 0) for k in ("supplier", "sales"))
            if n <= 0:
                continue
            iid = f"b-pending-{t['ticket_id']}"
            seen.add(iid)
            title, action = f"采购数字人有 {n} 条话等你确认", f"去采购数字人里确认任务单 {t['ticket_id']} 拟好的话"
            self._reopen(con, iid, title, action, now)
            self._todo(con, iid, title, action, "确认采购数字人的草稿", f"b:{t['ticket_id']}", now, refresh=True)
        for it in con.execute("select id from items where source=? and id like 'b-%'", (self.name,)).fetchall():
            if it["id"] not in seen and store.meta_get(con, f"buyer:gone:{it['id']}") is None:
                store.meta_set(con, f"buyer:gone:{it['id']}", "1")   # 从列表里消失过；再出现就是新的事，要重开
        closed = 0
        for it in con.execute("select * from items where source=? and status='open' and id like 'b-%'",
                              (self.name,)).fetchall():
            if it["id"] not in seen:
                r = con.execute("select status from runs where item_id=? order by id desc limit 1",
                                (it["id"],)).fetchone()
                if r and r["status"] == "running":   # 它正在办（答完问题就会消失）：这轮不关，下一轮再看
                    continue
                # 按状态条件更新：读完之后本人可能已经在别处驳回了
                if con.execute("update items set status='done', updated_at=? where id=? and status='open'",
                               (now, it["id"])).rowcount == 1:
                    feedback.record(con, store.get_item(con, it["id"]), "bypassed", now=now)
                    closed += 1
        con.commit()
        log(f"采购数字人：问题 {len([s for s in seen if s.startswith('b-ask-')])} 个，"
            f"待确认 {len([s for s in seen if s.startswith('b-pending-')])} 单，关掉 {closed} 条")
        return []

    def explain(self, errors):
        if BAD_SHAPE in errors:
            return "采购数字人返回的内容看不懂，先不动它的待办"
        return ""    # 没开不算拉取异常：页面状态栏旁用灰字提示（/api/state 的 buyer_down）

    def relevant(self, row):
        return False

    def label(self, conv, channel, rows):
        return "采购数字人", "采购数字人"
