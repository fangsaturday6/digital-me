"""反馈记账（DESIGN Q5/Q9）。某个技能最近 10 次全部原样采纳 → 可以提议本人放权（本人点了才算）。
被纠正不再自动降级（常驻化第 3 阶段）：纠正只记账，留给整理记忆时学；放不放权由本人在技能页上改。"""
import time

from . import store

WINDOW = 10
COUNTED = ("adopted", "edited", "rejected", "corrected")
BAD = ("edited", "rejected", "corrected")
REJECT_REASONS = ("不是我的事", "已经办了", "理解错了", "不用回")


def record(con, item, outcome, reason="", before="", after="", now=None):
    con.execute("insert into feedback(item_id,card,kind,outcome,reason,before,after,at) values(?,?,?,?,?,?,?,?)",
                (item["id"], item["card"] or "", item["kind"], outcome, reason or "", before or "", after or "",
                 int(now or time.time())))


def recent(con, card, n=WINDOW):
    rows = con.execute(f"select outcome from feedback where card=? and outcome in ({','.join('?' * len(COUNTED))}) "
                       "order by id desc limit ?", (card, *COUNTED, n))
    return [r["outcome"] for r in rows]


def upgrade_ready(con, card, started=False):
    """最近 10 次都原样采纳，并且都发生在上次"再看看"之后。started：已经放权了（权限规则里有 Start(技能)）。"""
    if started:
        return False
    rows = con.execute(f"select id, outcome from feedback where card=? and outcome in ({','.join('?' * len(COUNTED))}) "
                       "order by id desc limit ?", (card.name, *COUNTED, WINDOW)).fetchall()
    snooze = int(store.meta_get(con, f"upgrade_snooze:{card.name}", 0))
    return len(rows) == WINDOW and all(r["outcome"] == "adopted" and r["id"] > snooze for r in rows)


def last_counted_id(con, card_name):
    r = con.execute(f"select max(id) from feedback where card=? and outcome in ({','.join('?' * len(COUNTED))})",
                    (card_name, *COUNTED)).fetchone()
    return r[0] or 0


def apply(con, all_cards, item, outcome):
    """以前被纠正一次就把技能降回需确认（程序替本人收权）。现在不降：返回 False，纠正照样记在 feedback 里。"""
    return False


def stats(con, all_cards, cfg):
    from . import perms
    on = perms.load(cfg)["allow"]
    out = []
    for c in all_cards.values():
        auto = f"Start({c.name})" in on
        rs = recent(con, c.name)
        out.append({"name": c.name, "title": c.title, "auto": auto, "upgrade_ready": upgrade_ready(con, c, auto),
                    "recent": {k: rs.count(k) for k in COUNTED}})
    return out
