"""真实企微连接器、事件队列、分拣和发件记录，模拟模型与 HTTP 边界。"""
import json
import time
from dataclasses import replace
from unittest.mock import patch

import pytest

from core import people, rules, settings, sort, store, talk
from core.connectors.wecom import Wecom
from tests.test_wecom import SENT, FakeHttp, archive_payload

USER = "wm" + "A" * 30
ROOM = "wr" + "R" * 30
DIRECT = "p:external_direct:saturday"
GROUP = "g:" + ROOM


@pytest.fixture
def active(cfg, con):
    rules.save(cfg, "问我是谁，回复我是爱丽丝")
    settings.update(cfg, auto="on")
    people.path(cfg).write_text(json.dumps({"at": int(time.time()), "people": [
        {"name": "saturday", "no": "E1", "qw": "staff", "depts": ["销售部"]}]}))
    return replace(cfg, wecom={**cfg.wecom, "external_auto_reply": True,
                               "ops": {**cfg.wecom["ops"], "60": "external_direct", "62": "external_group"}})


def client(cfg, refresh=()):
    http = FakeHttp(lambda m, url, body: archive_payload(list(refresh)) if "id" in body else SENT)
    return Wecom(cfg, http=http, staff=lambda _: pytest.fail("外部联系人不能按员工工号发送"))


def receive(w, con, group=False, **changes):
    base = ({"from": USER, "room_id": ROOM, "room_name": "测试群", "content": "@爱丽丝 你是谁"}
            if group else {"from": "saturday", "from_openid": USER, "to": "爱丽丝", "content": "你是谁"})
    rec = {**base, "msg_time": int(time.time()) - 5, "msg_type": "text", **changes}
    w.remember_rooms(con, [rec])
    store.insert_message(con, w.to_message(62 if group else 60, rec))
    count = sort.enqueue(con, w.cfg, {"wecom": w})
    con.commit()
    return count


def process(w, con, conv=DIRECT, ask=""):
    seen, logs = [], []
    s = sort.Sorter(w.cfg, {"wecom": w}, log=logs.append, notify_fn=lambda *a, **k: True)
    def decide(prompt, system, schema, **kwargs):
        seen.append(prompt)
        return {"reply": True, "rule": rules.snapshot(w.cfg).items[0]["id"], "text": "我是爱丽丝", "ask": ask}
    with patch("core.sort.engine.ask", return_value=decide), patch("core.sort.engine.client", side_effect=AssertionError("不依赖模型自行调用发信工具")):
        s.run(sort.part_of(conv))
    assert con.execute("select status from events order by id desc limit 1").fetchone()[0] == "done", logs
    return seen[0]


def sent(w):
    return [c["body"] for c in w.http.calls if c["url"].endswith("/messages/text")]


@pytest.mark.parametrize("group", [False, True])
def test_external_rule_routes_to_archive_id(active, con, group):
    w = client(active)
    conv = GROUP if group else DIRECT
    assert receive(w, con, group) == 1
    prompt = process(w, con, conv)
    target = {"chat_id": ROOM, "recipient_type": "group"} if group else {"external_userid": USER, "recipient_type": "person"}
    assert sent(w) == [{"use_key_owner": True, **target, "text_content": "我是爱丽丝"}]
    assert "能自动发" in prompt and "销售部" not in prompt
    assert w.http.calls[0]["body"]["id"] == (62 if group else 60)
    it = store.get_item(con, sort.rid_of(conv))
    assert (it["status"], it["auto"]) == ("sent", 1)
    assert not talk.say_here(con, {"wecom": w}, it)
    assert con.execute("select status from auto_log").fetchone()[0] == "sent"
    assert receive(w, con, not group, msg_time=int(time.time()) - 1) == 1
    assert "24 小时内" in process(w, con, DIRECT if group else GROUP)
    assert len(sent(w)) == 1


@pytest.mark.parametrize("content", ["你是谁", "这是一条引用/回复消息：\n@爱丽丝 你是谁\n------\n路过"])
def test_external_group_needs_real_mention(active, con, content):
    assert receive(client(active), con, True, content=content) == 0


@pytest.mark.parametrize("mode", ["off", "shadow", "ask", "disabled", "answered", "ambiguous", "missing", "invalid"])
def test_external_guards(active, con, mode):
    if mode in ("shadow", "off"):
        settings.update(active, auto=mode)
    if mode == "disabled":
        active = replace(active, wecom={**active.wecom, "external_auto_reply": False})
    refresh = {"answered": {"from": active.me, "to": "saturday", "content": "回过了"},
               "ambiguous": {"from": "saturday", "from_openid": "wo" + "B" * 30, "content": "另一个人"}}
    recs = [{**refresh[mode], "msg_type": "text", "msg_time": int(time.time()) - 1}] if mode in refresh else []
    w = client(active, recs)
    assert receive(w, con, from_openid={"missing": None, "invalid": "staff"}.get(mode, USER)) == 1
    if mode in ("disabled", "off"):
        from tests.test_sort import ZMC, fake_client
        s = sort.Sorter(active, {"wecom": w}, log=lambda *a: None)
        script = [(sort.PREFIX + "reply", {"rule": "问我是谁", "text": "我是爱丽丝"})]
        s.client_cls = fake_client(script, [], lambda: {ZMC: s.handlers[DIRECT]})
        s.run(sort.part_of(DIRECT))
    else:
        process(w, con, ask="需要确认" if mode == "ask" else "")
    assert not sent(w)
    assert [r[0] for r in con.execute("select status from auto_log")] == (["shadow"] if mode == "shadow" else [])
    it = store.get_item(con, sort.rid_of(DIRECT))
    assert it["status"] == ("answered" if mode == "answered" else "open")
    if mode in ("ambiguous", "missing", "invalid"):
        assert not w.act("send_text", con, dict(it, to_name="saturday"), "不会发")["ok"]
        assert not sent(w)


@pytest.mark.parametrize("content", ["@爱丽丝姐 你是谁", "hi@爱丽丝.com", "@爱丽丝2 你是谁"])
def test_mention_must_not_be_a_substring(active, con, content):
    assert receive(client(active), con, True, content=content) == 0


@pytest.mark.parametrize("content", ["@爱丽丝，谁呀", "@爱丽丝\u2005你是谁", "请问@爱丽丝？"])
def test_external_mention_punctuation(active, con, content):
    assert receive(client(active), con, True, content=content) == 1


def test_external_isolates_unrelated_data_and_refreshes_to_send_time(active, con):
    w = client(active)
    assert receive(w, con) == 1
    s = sort.Sorter(active, {"wecom": w}, notify_fn=lambda *a, **k: True)
    msg = con.execute("select * from messages").fetchone()
    x = s.context(con, sort.part_of(DIRECT), [{"msg": msg["key"]}], msg["msg_time"])
    extra, msg, person = sort.auto_facts(con, active, x, x.now, print)
    con.execute("insert into items(id,kind,status,title,updated_at) values('private','todo','open','内部专用事项',?)", (x.now,))
    con.commit()
    prompt = sort.build_prompt(con, active, x, active.data_dir, extra=extra)
    hs = sort.handlers(s, x, lambda: store.connect(active.db_path), msg, person)
    assert "内部专用事项" not in prompt and "你是谁" in prompt
    assert set(hs) == {"reply", "no_reply"}
    assert hs["reply"][0]({"text": "没有规则依据"})["is_error"]
    assert not sent(w)
    before = int(time.time())
    hs["reply"][0]({"rule": x.rules.items[0]["id"], "text": "我是爱丽丝"})
    assert w.http.calls[0]["body"]["args"]["msg_time_end"] >= before


def test_external_group_same_name_routes_by_room_id(active, con):
    w = client(active)
    w.remember_rooms(con, [{"room_id": "wr" + "X"*30, "room_name": "测试群"}])
    assert receive(w, con, True, **{"from": "staff"}) == 1
    assert "销售部" in process(w, con, GROUP)
    assert sent(w)[0]["chat_id"] == ROOM


def test_external_group_unknown_member(active, con):
    w = client(active)
    assert receive(w, con, True, **{"from": "other_account"}) == 1
    process(w, con, GROUP)
    assert sent(w)[0]["chat_id"] == ROOM

@pytest.mark.parametrize("decision", [
    {"reply": "false", "text": "不应发", "rule": "问我是谁", "ask": ""},
    {"reply": True, "text": "不应发", "rule": "不存在的规则", "ask": ""},
    {"reply": True, "text": "不应发", "rule": "问我是谁"},
    {"reply": True, "text": "", "rule": "问我是谁", "ask": ""},
    {"reply": True, "text": "不应发", "rule": "问我是谁", "ask": "", "to": "someone"},
])
def test_external_decision_requires_explicit_match(active, con, decision):
    w = client(active)
    assert receive(w, con) == 1
    s = sort.Sorter(active, {"wecom": w}, log=lambda *a: None, notify_fn=lambda *a, **k: True)
    with patch("core.sort.engine.ask", return_value=lambda *a, **k: decision), patch("core.sort.engine.client", side_effect=AssertionError):
        s.run(sort.part_of(DIRECT))
    assert not sent(w) and not con.execute("select 1 from auto_log").fetchone()
    assert con.execute("select status from events").fetchone()[0] == "pending"

@pytest.mark.parametrize("mode", ["no_match", "no_rules", "off"])
def test_unmatched_external_message_keeps_regular_triage_without_auto_send(active, con, mode):
    from tests.test_sort import ZMC, fake_client
    if mode == "no_rules":
        rules.save(active, "")
    if mode == "off":
        settings.update(active, auto="off")
    w = client(active)
    assert receive(w, con, content="请帮我查下订单") == 1
    s = sort.Sorter(active, {"wecom": w}, log=lambda *a: None, notify_fn=lambda *a, **k: True)
    script = [(sort.PREFIX + "new_task", {"title": "查订单", "action": "查询订单", "msgs": [1]}),
              (sort.PREFIX + "reply", {"text": "我确认一下", "rule": "问我是谁"})]
    s.client_cls = fake_client(script, [], lambda: {ZMC: s.handlers[DIRECT]})
    with patch("core.sort.engine.ask") as ask:
        ask.return_value.return_value = {"reply": False, "text": "", "rule": "", "ask": ""}
        s.run(sort.part_of(DIRECT))
        assert ask.return_value.call_count == int(mode == "no_match")
    assert con.execute("select count(*) from items where kind='todo'").fetchone()[0] == 1
    assert store.get_item(con, sort.rid_of(DIRECT))["status"] == "open"
    assert not sent(w) and not con.execute("select 1 from auto_log").fetchone()


def test_external_disabled_rule_uses_regular_triage(active, con):
    from tests.test_sort import ZMC, fake_client
    rows = [{"text": "问放假时间时自动回复", "allow": True}, {"text": "问身份时只拟稿", "allow": False}]
    assert rules.save_items(active, rows, rules.snapshot(active).hash)["ok"]
    disabled = rules.snapshot(active).items[1]["id"]
    w = client(active)
    assert receive(w, con) == 1
    s = sort.Sorter(active, {"wecom": w}, log=lambda *a: None)
    script = [(sort.PREFIX + "reply", {"rule": disabled, "text": "等我确认"})]
    s.client_cls = fake_client(script, [], lambda: {ZMC: s.handlers[DIRECT]})
    with patch("core.sort.engine.ask") as ask:
        ask.return_value.return_value = {"reply": True, "rule": disabled, "text": "不能发", "ask": ""}
        s.run(sort.part_of(DIRECT))
    assert not sent(w)
    assert store.get_item(con, sort.rid_of(DIRECT))["draft"] == "等我确认"
    assert rules.to_json(active, con)["items"][1]["logs"][0]["status"] == "draft"
