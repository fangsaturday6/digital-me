"""审批邮件从入库、分拣到开办事件。只用临时邮箱消息，不执行办理。"""
import json

import pytest

from core import perms, settings, sort, store, talk
from core.connectors.mail import Mail, key_of
from tests.helpers import add_card
from tests.test_mail import ME, eml
from tests.test_sort import call, ctx, db

WAIT = "等钱明远明确批准这次新功能权限申请后再开办。上次的同意只针对轮岗。"
TO = f"钱明远 <qian@corp.test>, 爱丽丝 <{ME}>"


def thread(cfg, con, *, wait=WAIT, body="同意。\n\n钱明远    业务部\n------------------\n示例有限公司", sender="qian@corp.test", parent="<po@x>"):
    cfg.extra["mail"] = {"address": ME, "settings_file": str(cfg.data_dir / "fake.json")}
    add_card(cfg, "grant", "开权限", level=1)
    mail = Mail(cfg)

    def receive(msg, at):
        row = mail.to_message(con, msg, at, False, ME)
        store.insert_message(con, row)
        con.commit()
        s, x = ctx(cfg, con, row["conv"], now=at, conns={"mail": mail})
        return sort.handlers(s, x, db(cfg)), x

    hs, x = receive(eml(to=TO, subject="轮岗申请", body="申请轮岗", mid="<old@x>"), 1000)
    call(hs, "new_task", title="轮岗", action="开角色", card="grant", msgs=[1], ask="钱明远还没批")
    other = x.created[0]
    hs, x = receive(eml(to=TO, subject="新功能权限申请", body="申请 PO 复核权限", mid="<po@x>",
                        References="<old@x>"), 1100)
    call(hs, "new_task", title="PO复核", action="增开菜单", card="grant", msgs=[2], ask=wait)
    target = x.created[0]
    hs, x = receive(eml(frm=sender, subject="回复: 新功能权限申请", body=body, mid="<reply@x>",
                        References=f"<old@x> {parent}"), 1200)
    assert len(x.rows) == 3
    return hs, target, other


@pytest.mark.parametrize("wait,opts", [(WAIT, {"start": True}), ("等待钱明远审批", {}), ("钱明远还没批", {}), ("还没批，先别办（等钱明远批）", {})])
def test_mail_approval_starts_only_referenced_task_once(cfg, con, wait, opts):
    hs, target, other = thread(cfg, con, wait=wait)
    args = dict(task=target, msgs=[3], why="本次审批人同意", ask="", **opts)
    result, bad = call(hs, "attach", **args)
    assert not bad and "已经开办" in result
    item = store.get_item(con, target)
    assert item["ask"] == ""
    assert json.loads(item["msg_keys"]) == [key_of("<po@x>"), key_of("<reply@x>")]
    assert talk.latest(con, target)["status"] == "running"
    call(hs, "attach", **args)
    assert [r[0] for r in con.execute("select part from events")] == ["task:" + target]
    assert store.get_item(con, other)["ask"] == "钱明远还没批"
    assert talk.latest(con, other) is None


@pytest.mark.parametrize("variant", [
    {"sender": "钱明远 <other@corp.test>"}, {"parent": "<old@x>"},
    {"body": "不同意。"}, {"body": "同意。\n但暂时不要开通，等第二次审批"}, {"body": "我再看看\n-----原始邮件-----\n同意。"},
    {"body": "同意后还要等我复核。"}, {"wait": "等本人确认范围"}, {"wait": "等钱明远和财务两边批准"},
    {"wait": "等钱明远批准，还要本人确认范围"}, {"wait": "钱明远还没批，另需核实账号"},
])
def test_mail_does_not_clear_unrelated_or_unverified_wait(cfg, con, variant):
    hs, target, _ = thread(cfg, con, **variant)
    call(hs, "attach", task=target, msgs=[3], why="同意", ask="", start=True)
    assert store.get_item(con, target)["ask"] == variant.get("wait", WAIT)
    assert not talk.latest(con, target)


@pytest.mark.parametrize("block", ["no-grant", "go-off", "explicit-false", "missing-ask", "old-message"])
def test_approval_respects_other_gates(cfg, con, block):
    hs, target, _ = thread(cfg, con)
    if block == "no-grant":
        perms.set_start(cfg, "grant", False)
    if block == "go-off":
        settings.update(cfg, go=False)
    opts = {} if block == "missing-ask" else {"ask": ""}
    call(hs, "attach", task=target, msgs=[2 if block == "old-message" else 3], why="同意",
         start=block != "explicit-false", **opts)
    assert store.get_item(con, target)["ask"] == (WAIT if block in {"missing-ask", "old-message"} else "")
    assert not talk.latest(con, target)


def test_wecom_cannot_clear_mail_wait_by_text_alone(cfg, con):
    from tests.helpers import add_msg
    from tests.test_sort import ZMC

    _, target, _ = thread(cfg, con)
    add_msg(con, conv=ZMC, sender="钱明远", content="同意", t=1300)
    s, x = ctx(cfg, con)
    call(sort.handlers(s, x, db(cfg)), "attach", task=target, msgs=[1], ask="", start=True, why="同意")
    assert store.get_item(con, target)["ask"] == WAIT
    assert not talk.latest(con, target)


def test_incoming_approval_runs_through_sorter_and_worker_queue(cfg, con):
    from tests.test_sort import ZMC, fake_client

    _, target, other = thread(cfg, con)
    conv = store.get_item(con, target)["conv"]
    con.execute("update messages set processed=1 where msg_time<1200")
    conns = {"mail": Mail(cfg)}
    assert sort.enqueue(con, cfg, conns, 1300) == 1
    con.commit()
    seen = []
    sorter = sort.Sorter(cfg, conns)
    script = [(sort.PREFIX + "attach", {"task": target, "msgs": [3], "why": "回复本单", "ask": "", "start": True})]
    sorter.client_cls = fake_client(script, seen, lambda: {ZMC: sorter.handlers[conv]})
    sorter.run(sort.part_of(conv))
    assert "回复第 2 封邮件" in seen[1]
    assert con.execute("select status from events where kind='msg'").fetchone()[0] == "done"
    assert talk.Manager(cfg).tick(spawn=False) == [talk.latest(con, target)["id"]]
    assert not talk.latest(con, other)


def pull_reply(cfg, con, body="同意。", sender="qian@corp.test"):
    from core import mail_settings, pipeline
    from tests.test_mail import conn_with

    assert mail_settings.save(cfg, {"password": "unused"})["ok"]
    con.execute("delete from messages where key=?", (key_of("<reply@x>"),))
    con.execute("update messages set processed=1")
    con.commit()
    msg = eml(frm=sender, subject="回复: 新功能权限申请", body=body, mid="<reply@x>", References="<old@x> <po@x>")
    mail = conn_with(cfg, [(5, 1200, msg)])
    logs = []
    for now in (1300, 1400):
        pipeline.run_pull(cfg, {"mail": mail}, {}, None, log=logs.append, now=now)
    return logs


def test_pull_starts_matching_task_without_model_even_if_other_thread_running(cfg, con):
    _, target, other = thread(cfg, con)
    con.execute("insert into talks(item_id,status,created_at,updated_at) values(?,'idle',1,1)", (other,))
    logs = pull_reply(cfg, con)
    assert any(target in line for line in logs), logs
    assert [tuple(r) for r in con.execute("select kind,part from events")] == [("go", "task:" + target)]
    assert store.get_item(con, target)["ask"] == ""
    assert json.loads(store.get_item(con, target)["msg_keys"]) == [key_of("<po@x>"), key_of("<reply@x>")]
    assert store.get_item(con, other)["ask"] == "钱明远还没批"
    assert talk.Manager(cfg).tick(spawn=False) == [talk.latest(con, target)["id"]]


@pytest.mark.parametrize("mode", ["go-off", "revoked", "sender", "denied", "ambiguous", "closed", "archived"])
def test_pull_does_not_guess_or_bypass_gates(cfg, con, mode):
    _, target, other = thread(cfg, con)
    if mode == "go-off":
        settings.update(cfg, go=False)
    if mode == "revoked":
        perms.set_start(cfg, "grant", False)
    if mode == "ambiguous":
        store.update_item(con, other, msg_keys=store.get_item(con, target)["msg_keys"])
    if mode == "closed":
        store.update_item(con, target, status="done")
    if mode == "archived":
        store.update_item(con, target, archived=1)
    pull_reply(cfg, con, body="不同意。" if mode == "denied" else "同意。",
               sender="钱明远 <other@corp.test>" if mode == "sender" else "qian@corp.test")
    assert store.get_item(con, target)["ask"] == WAIT
    assert con.execute("select count(*) from events where kind='msg'").fetchone()[0] == 1
    assert not con.execute("select 1 from talks").fetchone()


@pytest.mark.parametrize("mode", ["closed", "archived", "ambiguous", "foreign", "later", "old-event"])
def test_sorter_cannot_override_rejected_approval(cfg, con, mode):
    hs, target, other = thread(cfg, con)
    if mode == "closed":
        store.update_item(con, target, status="done")
    elif mode == "archived":
        store.update_item(con, target, archived=1)
    elif mode == "ambiguous":
        store.update_item(con, other, msg_keys=store.get_item(con, target)["msg_keys"])
    elif mode == "foreign":
        cfg.extra["mail"] = {"address": "alice@different.test", "settings_file": str(cfg.data_dir / "fake.json")}
    elif mode == "later":
        msg = eml(frm="qian@corp.test", body="先别办", mid="<stop@x>", References="<po@x>")
        store.insert_message(con, Mail(cfg).to_message(con, msg, 1250, False, ME))
    elif mode == "old-event":
        from core import inbox
        inbox.put(con, "auto-go:" + target, "task:" + target, "go", 900)
        con.execute("update events set status='done'")
    con.commit()
    call(hs, "attach", task=target, msgs=[3], why="同意", ask="", start=True)
    assert store.get_item(con, target)["ask"] == WAIT
    assert not talk.latest(con, target)
