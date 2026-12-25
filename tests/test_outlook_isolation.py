"""个人邮件参与分拣和手动办理，不接入公司的审批、等待或自动开办。"""
from dataclasses import replace

import pytest

from core import approval, inbox, sort, store, talk
from core.connectors import mail
from tests.helpers import add_card
from tests.test_sort import call, ctx, db, todo

PERSONAL = "o:0123456789abcdef:"
OTHER = "o:fedcba9876543210:"
WORK = "m:"


def receive(con, conv, key="in", processed=0, at=1000):
    store.insert_message(con, {
        "source": "mail", "channel": "mail", "key": key, "conv": conv,
        "room_id": "<ref@example.test> <reply@example.test>", "sender": "周明", "sender_no": "zhou@corp.test",
        "receiver": "爱丽丝", "content": f"主题：Re: 复核\n收件人：爱丽丝\n\n{key}",
        "msg_time": at, "msg_type": "text", "inbound": 1, "at_me": 1,
    }, processed=processed)
    con.commit()


@pytest.mark.parametrize("how", ["await", "thread"])
@pytest.mark.parametrize("origin,reply,expected", [
    (PERSONAL, WORK, 0), (WORK, PERSONAL, 0), (PERSONAL, OTHER, 0),
    (PERSONAL, PERSONAL, 1), (WORK, WORK, 1),
])
def test_routing_requires_same_account(con, how, origin, reply, expected):
    todo(con, conv=origin + "orig", channel="mail", source="mail")
    if how == "await":
        inbox.add_await(con, "t1", "周明", "zhou@corp.test", now=900)
    else:
        con.execute("insert into talks(item_id,status) values('t1','idle')")
        receive(con, origin + "orig", "prev", processed=1, at=900)
    receive(con, reply + "incoming")
    assert inbox.route_replies(con, 1100, "爱丽丝") == expected
    assert con.execute("select processed from messages where key='in'").fetchone()[0] == expected


def test_manually_merged_thread_cannot_wake_company_task(con):
    todo(con, conv=WORK + "orig", channel="mail", source="mail")
    con.execute("insert into talks(item_id,status) values('t1','idle')")
    con.execute("insert into item_parts(id,item_id,conv) values('part','t1',?)", (PERSONAL + "part",))
    receive(con, PERSONAL + "part", "prev", processed=1, at=900)
    receive(con, PERSONAL + "incoming")
    assert not inbox.route_replies(con, 1100, "爱丽丝")


@pytest.mark.parametrize("scope", [PERSONAL, WORK])
def test_sort_filters_existing_tasks_and_history(cfg, con, scope):
    for prefix in (PERSONAL, WORK, OTHER):
        todo(con, id="task-" + prefix, conv=prefix + "open", source="mail", channel="mail")
        todo(con, id="old-" + prefix, conv=prefix + "old", source="mail", channel="mail", status="done")
        receive(con, prefix + "incoming", key="msg-" + prefix)
    sorter, x = ctx(cfg, con, scope + "incoming", conns={"mail": mail.Mail(cfg)})
    assert x.task_ids == {"task-" + scope, "old-" + scope}
    prompt = sort.build_prompt(con, cfg, x, cfg.data_dir)
    handlers = sort.handlers(sorter, x, db(cfg))
    history, bad = call(handlers, "search_history")
    assert not bad and "msg-" + scope in history and "task-" + scope in prompt
    for prefix in {PERSONAL, WORK, OTHER} - {scope}:
        assert "task-" + prefix not in prompt and "old-" + prefix not in prompt
        assert "msg-" + prefix not in history
        assert call(handlers, "attach", task="task-" + prefix, msgs=[1], why="同意", start=True)[1]
        assert call(handlers, "close_task", task="task-" + prefix, msgs=[1], why="完成")[1]


def test_personal_mail_allows_draft_and_manual_start_only(cfg, con):
    cfg = replace(cfg, sources=["wecom", "mail"])
    add_card(cfg, "grant", level=1)
    receive(con, PERSONAL + "incoming")
    sorter, x = ctx(cfg, con, PERSONAL + "incoming", conns={"mail": mail.Mail(cfg)})
    handlers = sort.handlers(sorter, x, db(cfg))
    assert not call(handlers, "reply", text="请稍候")[1]
    assert store.get_item(con, sort.rid_of(x.conv))["status"] == "open"
    assert not call(handlers, "new_task", title="开权限", action="核实权限", card="grant", msgs=[1], start=True)[1]
    tid = x.created[0]
    assert not talk.latest(con, tid)
    sorter, x = ctx(cfg, con, PERSONAL + "incoming", conns={"mail": mail.Mail(cfg)})
    assert not call(sort.handlers(sorter, x, db(cfg)), "attach", task=tid, msgs=[1], start=True)[1]
    assert not talk.latest(con, tid)
    assert talk.Manager(cfg).start(tid)["ok"]
    assert talk.latest(con, tid)["status"] == "running"


def test_personal_parent_key_and_approval_guard(cfg, con, monkeypatch):
    receive(con, PERSONAL + "incoming")
    row = con.execute("select * from messages").fetchone()
    monkeypatch.setattr(approval.mail_settings, "load", lambda *_: pytest.fail("不应进入公司审批"))
    assert not approval.route(con, cfg, 1100)
    assert approval.parent_key(row) == mail.key_of("<ref@example.test>", PERSONAL)
    assert approval.parent_key({"room_id": row["room_id"]}) == mail.key_of("<ref@example.test>")
