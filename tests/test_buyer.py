import json

import pytest

from core.connectors import REGISTRY, build
from core.connectors.buyer import Buyer


class FakeHttp:
    def __init__(self):
        self.asks, self.pending, self.fail = [], {"total": 0, "tickets_n": 0, "tickets": []}, False
        self.calls = []

    def __call__(self, method, url, headers, body=None, timeout=30):
        self.calls.append((method, url))
        if self.fail:
            raise OSError("Connection refused")
        if url.endswith("/api/asks"):
            return json.dumps(self.asks)
        if url.endswith("/api/pending"):
            return json.dumps(self.pending)
        raise AssertionError(url)


@pytest.fixture
def http(cfg):
    cfg.extra["buyer"] = {"url": "http://buyer.test"}
    return FakeHttp()


def items(con):
    return {r["id"]: r for r in con.execute("select * from items")}


def test_three_rounds(cfg, con, http):
    b = Buyer(cfg, http=http)
    q = "供应商 A 报价 12.5 元，比目标价高 20%，要不要接受？还是继续压价到 11 元以内再说"
    http.asks = [{"id": 1, "ticket_id": 7, "question": q, "status": "open", "created_at": "2026-11-30 09:00:00"}]
    http.pending = {"total": 2, "tickets_n": 1, "tickets": [{"ticket_id": 7, "supplier": 1, "sales": 1}]}
    assert b.pull(con, 1000, lambda s: None) == []
    its = items(con)
    assert set(its) == {"b-ask-1", "b-pending-7"}
    a = its["b-ask-1"]
    assert (a["kind"], a["source"], a["status"]) == ("todo", "buyer", "open")
    assert a["title"] == "采购数字人在问：" + q[:30]
    assert a["action"] == q
    assert a["place"] == "来自 采购数字人" and a["hint"] == "回答采购数字人"
    assert its["b-pending-7"]["title"] == "采购数字人有 2 条话等你确认"
    assert its["b-pending-7"]["place"] == "来自 采购数字人"
    assert all(m == "GET" for m, _ in http.calls)
    assert {u for _, u in http.calls} == {"http://buyer.test/api/asks", "http://buyer.test/api/pending"}
    assert con.execute("select count(*) from messages").fetchone()[0] == 0

    # 第二轮：问题 1 被回答了，草稿还在
    http.asks = []
    assert b.pull(con, 2000, lambda s: None) == []
    its = items(con)
    assert its["b-ask-1"]["status"] == "done" and its["b-ask-1"]["updated_at"] == 2000
    assert its["b-pending-7"]["status"] == "open"
    fb = con.execute("select item_id, outcome from feedback").fetchall()
    assert [(r["item_id"], r["outcome"]) for r in fb] == [("b-ask-1", "bypassed")]

    # 第三轮：采购数字人没开，什么都不能关
    http.fail = True
    errs = b.pull(con, 3000, lambda s: None)
    assert errs == ["采购数字人没开"]
    assert b.explain(errs) == ""          # 没开不算拉取异常，页面另用灰字提示
    assert items(con)["b-pending-7"]["status"] == "open"
    assert con.execute("select count(*) from feedback").fetchone()[0] == 1


def test_pending_count_updates_and_closed_ask_not_reopened(cfg, con, http):
    b = Buyer(cfg, http=http)
    http.pending = {"total": 1, "tickets_n": 1, "tickets": [{"ticket_id": 7, "supplier": 1, "sales": 0}]}
    http.asks = [{"id": 2, "ticket_id": 7, "question": "要不要换供应商", "status": "open"},
                 {"id": 3, "ticket_id": 7, "question": "已经答过的", "status": "answered"}]
    b.pull(con, 1000, lambda s: None)
    assert set(items(con)) == {"b-ask-2", "b-pending-7"}
    con.execute("update items set status='done' where id='b-ask-2'")   # 本人在这边点了"我办完了"
    http.pending["tickets"][0]["sales"] = 2
    b.pull(con, 2000, lambda s: None)
    its = items(con)
    assert its["b-ask-2"]["status"] == "done"
    assert its["b-pending-7"]["title"] == "采购数字人有 3 条话等你确认"


def test_bad_payload_closes_nothing(cfg, con, http):
    b = Buyer(cfg, http=http)
    http.asks = [{"id": 1, "question": "q", "status": "open"}]
    b.pull(con, 1000, lambda s: None)
    http.asks = {"error": "boom"}                     # 不是列表：单独报"看不懂"
    assert b.pull(con, 2000, lambda s: None) == ["采购数字人返回的内容看不懂"]
    assert items(con)["b-ask-1"]["status"] == "open"


def test_masks_question(cfg, con, http):
    http.asks = [{"id": 5, "question": "销售手机 13812345678 打不通怎么办", "status": "open"}]
    Buyer(cfg, http=http).pull(con, 1000, lambda s: None)
    assert "13812345678" not in items(con)["b-ask-5"]["action"]


def test_attributes_and_registry(cfg, http):
    b = Buyer(cfg, http=http)
    assert b.name == "buyer" and b.replies is False
    assert b.relevant({"channel": "x", "at_me": 1}) is False
    assert b.explain([]) == ""
    assert REGISTRY["buyer"] is Buyer
    cfg.sources = ["buyer"]
    assert isinstance(build(cfg)["buyer"], Buyer)
    cfg.extra.pop("buyer")
    assert Buyer(cfg).url == "http://127.0.0.1:8790"     # 只读默认值，测试里不访问


class RaceCon:
    """代理连接：在"读出开着的待办"之后、更新之前，本人把它驳回了。"""
    def __init__(self, con, iid):
        self.con, self.iid = con, iid

    def execute(self, sql, *a):
        cur = self.con.execute(sql, *a)
        if not sql.lstrip().startswith("select * from items where source"):
            return cur
        real, con, iid = cur.fetchall, self.con, self.iid

        class Cur:
            def fetchall(_):
                rows = real()
                con.execute("update items set status='dropped' where id=?", (iid,))
                return rows
        return Cur()

    def __getattr__(self, k):
        return getattr(self.con, k)


def test_close_loses_race_to_user_reject(cfg, con, http):
    b = Buyer(cfg, http=http)
    http.asks = [{"id": 1, "question": "q", "status": "open"}]
    b.pull(con, 1000, lambda s: None)
    http.asks = []
    b.pull(RaceCon(con, "b-ask-1"), 2000, lambda s: None)
    assert items(con)["b-ask-1"]["status"] == "dropped"
    assert con.execute("select count(*) from feedback").fetchone()[0] == 0


def test_self_closed_reopens_with_new_title(cfg, con, http):
    b = Buyer(cfg, http=http)
    http.pending = {"tickets": [{"ticket_id": 7, "supplier": 1, "sales": 0}]}
    http.asks = [{"id": 1, "question": "第一问", "status": "open"}]
    b.pull(con, 1000, lambda s: None)
    http.asks, http.pending = [], {"tickets": []}
    b.pull(con, 2000, lambda s: None)
    assert {i["status"] for i in items(con).values()} == {"done"}
    http.asks = [{"id": 1, "question": "改过的问题", "status": "open"}]
    http.pending = {"tickets": [{"ticket_id": 7, "supplier": 2, "sales": 1}]}
    b.pull(con, 3000, lambda s: None)
    its = items(con)
    assert its["b-ask-1"]["status"] == "open" and its["b-ask-1"]["title"] == "采购数字人在问：改过的问题"
    assert its["b-ask-1"]["updated_at"] == 3000
    assert its["b-pending-7"]["status"] == "open" and its["b-pending-7"]["title"] == "采购数字人有 3 条话等你确认"


@pytest.mark.parametrize("outcome", ["adopted", "rejected", "edited"])
def test_user_handled_not_reopened(cfg, con, http, outcome):
    b = Buyer(cfg, http=http)
    http.pending = {"tickets": [{"ticket_id": 7, "supplier": 1, "sales": 0}]}
    http.asks = [{"id": 1, "question": "q", "status": "open"}]
    b.pull(con, 1000, lambda s: None)
    for iid in ("b-ask-1", "b-pending-7"):
        con.execute("update items set status=? where id=?", ("dropped" if outcome == "rejected" else "done", iid))
        con.execute("insert into feedback(item_id,card,kind,outcome,reason,before,after,at) values(?,?,?,?,?,?,?,?)",
                    (iid, "", "todo", "bypassed", "", "", "", 1500))      # 更早自己关过
        con.execute("insert into feedback(item_id,card,kind,outcome,reason,before,after,at) values(?,?,?,?,?,?,?,?)",
                    (iid, "", "todo", outcome, "", "", "", 1600))         # 最近一条是本人处理的
    http.pending["tickets"][0]["supplier"] = 5
    b.pull(con, 2000, lambda s: None)
    its = items(con)
    assert its["b-ask-1"]["status"] != "open" and its["b-pending-7"]["status"] != "open"
    assert its["b-pending-7"]["title"] == "采购数字人有 1 条话等你确认"


@pytest.mark.parametrize("bad", [{"error": "boom"}, "x"])
def test_bad_shape_separate_error(cfg, con, http, bad):
    b = Buyer(cfg, http=http)
    http.asks = [{"id": 1, "question": "q", "status": "open"}]
    http.pending = {"tickets": [{"ticket_id": 7, "supplier": 1, "sales": 0}]}
    b.pull(con, 1000, lambda s: None)
    for asks, pending in ((bad, http.pending), ([], bad), ([], {"tickets": "x"})):
        http.asks, http.pending = asks, pending
        errs = b.pull(con, 2000, lambda s: None)
        assert errs == ["采购数字人返回的内容看不懂"]
        assert b.explain(errs) == "采购数字人返回的内容看不懂，先不动它的待办"
        assert {i["status"] for i in items(con).values()} == {"open"}
    assert con.execute("select count(*) from feedback").fetchone()[0] == 0



def test_user_done_gone_then_back_reopens(cfg, con, http):
    from core import actions, store
    b = Buyer(cfg, http=http)
    http.pending = {"tickets": [{"ticket_id": 19, "supplier": 2, "sales": 0}]}
    b.pull(con, 1000, lambda s: None)
    assert actions.finish(con, {}, "b-pending-19", "done") == {"ok": True}
    http.pending = {"tickets": []}
    b.pull(con, 2000, lambda s: None)
    assert store.meta_get(con, "buyer:gone:b-pending-19") == "1"
    http.pending = {"tickets": [{"ticket_id": 19, "supplier": 3, "sales": 0}]}     # 同一单后来又有新草稿
    b.pull(con, 3000, lambda s: None)
    it = items(con)["b-pending-19"]
    assert it["status"] == "open" and it["title"] == "采购数字人有 3 条话等你确认"
    assert store.meta_get(con, "buyer:gone:b-pending-19") is None


def test_down_flag_in_meta(cfg, con, http):
    from core import store
    b = Buyer(cfg, http=http)
    http.fail = True
    assert b.pull(con, 1000, lambda s: None) == ["采购数字人没开"]
    assert store.meta_get(con, "buyer:down") == "1"
    http.fail = False
    assert b.pull(con, 2000, lambda s: None) == []
    assert store.meta_get(con, "buyer:down") == "0"


def test_buyer_not_distilled():
    from core import connectors
    from core.connectors.base import Connector
    assert Connector.distill is True and Buyer.distill is False
    assert set(connectors.NO_DISTILL_SOURCES) == {"memory", "buyer"}


def test_not_closed_while_run_running(cfg, con, http):
    st = "running"
    b = Buyer(cfg, http=http)
    http.asks = [{"id": 1, "ticket_id": 7, "question": "选哪家", "status": "open"}]
    b.pull(con, 1000, lambda s: None)
    con.execute("insert into runs(item_id,card,status,created_at,updated_at) values('b-ask-1','buyer-answer',?,1,1)",
                (st,))
    con.commit()
    http.asks = []
    b.pull(con, 2000, lambda s: None)
    assert items(con)["b-ask-1"]["status"] == "open"
    assert not con.execute("select 1 from feedback").fetchone()
    con.execute("update runs set status='done'")
    con.commit()
    b.pull(con, 3000, lambda s: None)
    assert items(con)["b-ask-1"]["status"] == "done"


def test_queued_run_does_not_block_close(cfg, con, http):
    b = Buyer(cfg, http=http)
    http.asks = [{"id": 1, "ticket_id": 7, "question": "选哪家", "status": "open"}]
    b.pull(con, 1000, lambda s: None)
    con.execute("insert into runs(item_id,card,status,created_at,updated_at) values('b-ask-1','buyer-answer','queued',1,1)")
    con.commit()
    http.asks = []
    b.pull(con, 2000, lambda s: None)
    assert items(con)["b-ask-1"]["status"] == "done"
