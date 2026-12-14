from core import cards, feedback, proposals
from tests.helpers import add_card


def item(id_, card="a", kind="reply"):
    return {"id": id_, "card": card, "kind": kind}


def quiet(*_):
    pass


def test_ten_adopted_shows_always_button_until_started(cfg, con):
    """10 次原样采纳：这类活的卡片上多一个「以后这类直接办」（不再单独出提议）；点了（加上 Start 规则）就不再出。"""
    from core import perms, web
    add_card(cfg, "a")
    for i in range(10):
        feedback.record(con, item(f"i{i}"), "adopted")
    con.execute("insert into items(id,kind,source,conv,card,draft,to_name,status) values('r1','reply','wecom','c','a','x','张三','open')")
    con.commit()
    all_ = cards.load_all(cfg.cards_dir)
    got = {i["id"]: i for i in web.items_json(con, cfg, all_)}
    assert got["r1"]["always"] is True and proposals.list_open(con) == []
    perms.set_start(cfg, "a", True)
    assert {i["id"]: i for i in web.items_json(con, cfg, all_)}["r1"]["always"] is False


def put_unsorted(con, n, hint="开ERP权限", now=1000, prefix="t"):
    for k in range(n):
        con.execute("insert into items(id,kind,card,hint,title,action,status,created_at) values(?,?,?,?,?,?,?,?)",
                    (f"{prefix}{k}", "todo", "", hint, f"给张三{k}开菜单", "按申请单勾菜单 13812345678", "open", now))
    con.commit()


CARD = {"cards": [{"name": "ERP-Permission", "title": "ERP 开权限", "when": "有人要开菜单权限",
                   "how": "按申请单勾菜单", "rules": ["先确认角色名"], "item_ids": ["t0", "t1", "t2", "zzz"]}]}


def _two_edits(con, card="a", n=2):
    for k in range(n):
        feedback.record(con, item(f"{card}{k}", card=card), "edited", before="a", after="b")




def _c(**kw):
    return {**CARD["cards"][0], **kw}


