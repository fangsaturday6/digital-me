"""逐条授权，用临时账号和模拟连接器，不能向真实联系人发送。"""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from core import rules, settings, sort, store
from tests.helpers import add_msg
from tests.test_people import NOW, Conn, say
from tests.test_web import call, server  # noqa: F401


def item(text, allow=False, key=""):
    return {"text": text, "allow": allow, "id": key}


def put(cfg, items):
    return rules.save_items(cfg, items, rules.snapshot(cfg).hash)


@pytest.fixture
def configured(cfg, con):
    from core import people
    settings.update(cfg, todos=False)
    people.path(cfg).write_text(json.dumps({"at": NOW, "tried": NOW, "people": [
        {"name": "张三", "no": "E1", "qw": "zs", "depts": ["销售"]}]}))
    assert put(cfg, [item("问放假，查通知再回复", True), item("问放假但未公布，拟好等我确认")])["ok"]
    return rules.snapshot(cfg).items


@pytest.mark.parametrize("mode", ["on", "off", "shadow"])
def test_upgrade_is_read_only_and_restore_never_enables(cfg, mode):
    text = "多行规则\n含有例外\n\n也保留空行"
    rules.path(cfg).write_text(text)
    settings.update(cfg, auto=mode)
    old = rules.snapshot(cfg)
    assert len(old.items) == 1 and old.items[0]["text"] == text
    assert old.items[0]["allow"] is (mode == "on")
    assert rules.path(cfg).read_text() == text
    assert put(cfg, [*old.items, item("新规则")])["ok"]
    assert rules.snapshot(cfg).items[0] == old.items[0]
    assert rules.restore(cfg, rules.versions(cfg)[0]["id"], rules.snapshot(cfg).hash)["ok"]
    assert not rules.snapshot(cfg).items[0]["allow"]
    assert rules.load(cfg) == text


@pytest.mark.parametrize("bad", [None, {}, [None], [item(" ")], [item("x", 1)], [item("x", True, "alien")],
                                  [item("x"*20001)], [item("a"), item("a")], [item("a\n<!-- me-rule:fake -->")]])
def test_invalid_items(cfg, bad):
    assert not put(cfg, bad)["ok"]
    assert not rules.path(cfg).exists()


def test_guest_and_disabled(cfg):
    cfg.guest = True
    assert not put(cfg, [item("一", True)])["ok"]
    assert put(cfg, [item("一")])["ok"]
    settings.update(cfg, verified={"bff": "yes", "was": "yes"})
    assert put(cfg, [item("二", True)])["ok"]
    settings.update(cfg, disabled=True)
    assert not put(cfg, [item("三", True)])["ok"]


def test_edit_race(cfg):
    base = rules.snapshot(cfg).hash
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda t: rules.save_items(cfg, [item(t)], base), ["甲", "乙"]))
    assert sum(r["ok"] for r in results) == 1


def test_switches_api(server, cfg):  # noqa: F811
    base, _ = server
    def get():
        return call(base, "/api/rules")[1]
    initial = get()
    body = {"base": initial["hash"], "items": [item("问日期", True), item("只办事")]}
    assert call(base, "/api/rules", body)[1]["ok"]
    assert not call(base, "/api/rules", body)[1]["ok"]
    d = get()
    assert [r["allow"] for r in d["items"]] == [True, False]
    assert not call(base, "/api/rules", {"text": "覆盖"})[1]["ok"]
    assert not call(base, "/api/rules/restore", {"id": "../x", "base": d["hash"]})[1]["ok"]
    assert call(base, "/api/rules", {"items": [], "base": d["hash"]})[1]["ok"]
    empty = get()
    assert empty["items"] == []
    assert call(base, "/api/rules/restore", {"id": empty["versions"][0]["id"], "base": empty["hash"]})[1]["ok"]
    assert [r["allow"] for r in get()["items"]] == [False, False]


@pytest.mark.parametrize("key", ["off", "missing", "fragment", "enabled"])
def test_authority_and_log_by_id(cfg, configured, con, key):
    first, second = configured
    ref = {"off": second["id"], "missing": "no-such-rule", "fragment": "问放假", "enabled": first["id"]}[key]
    add_msg(con, t=1900)
    conn, _, _ = say(cfg, con, rule=ref)
    assert bool(conn.out) is (key == "enabled")
    a, b = rules.to_json(cfg, con)["items"]
    assert bool(a["logs"]) is (key == "enabled")
    assert bool(b["logs"]) is (key == "off")
    if key == "off":
        assert b["logs"][0]["status"] == "draft"
    assert not settings.load(cfg)["todos"]


def test_revoked_while_refreshing(cfg, configured, con):
    first, second = configured
    class Revoker(Conn):
        def refresh(self, *args):
            assert put(cfg, [{**first, "allow": False}, {**second, "allow": True}])["ok"]
            return []
    add_msg(con, t=1900)
    conn, _, _ = say(cfg, con, Revoker(), rule=first["id"])
    assert not conn.out


def test_pause_clears_grants_and_prevents_stale_save(cfg, configured):
    base = rules.snapshot(cfg).hash
    assert settings.set_auto(cfg, "off", "限流")["ok"]
    assert not rules.save_items(cfg, configured, base)["ok"]
    assert not any(r["allow"] for r in rules.snapshot(cfg).items)
    assert put(cfg, [{**configured[0], "allow": False}, {**configured[1], "allow": True}])["ok"]
    assert [r["allow"] for r in rules.snapshot(cfg).items] == [False, True]


def test_no_reply_and_task_logged_separately(cfg, configured, con):
    settings.update(cfg, todos=True)
    add_msg(con, t=1900)
    s = sort.Sorter(cfg, {"wecom": Conn()})
    msg = con.execute("select * from messages").fetchone()
    x = s.context(con, sort.part_of(msg["conv"]), [{"msg": msg["key"]}], NOW)
    h = sort.handlers(s, x, lambda: store.connect(cfg.db_path))
    h["no_reply"][0]({"rule": configured[0]["id"], "why": "不用回"})
    h["new_task"][0]({"rule": configured[1]["id"], "title": "更新表格", "action": "填入日报", "msgs": [1]})
    a, b = rules.to_json(cfg, con)["items"]
    assert [r["status"] for r in a["logs"]] == ["ignored"]
    assert [r["status"] for r in b["logs"]] == ["new_task"]


def test_intervening_revocation_invalidates_inflight_reply(cfg, configured, con):
    initial = rules.snapshot(cfg)
    assert put(cfg, [{**r, "allow": False} for r in configured])["ok"]
    assert put(cfg, configured)["ok"]
    assert initial.hash != rules.snapshot(cfg).hash


def test_auto_task_can_work_but_not_silently_reply(cfg, configured, con):
    from core import outbox, talk, tools
    from tests.helpers import add_card
    settings.update(cfg, todos=True)
    add_card(cfg, "grant", "开权限", level=1)
    add_msg(con, t=1900)
    msg = con.execute("select * from messages").fetchone()
    s = sort.Sorter(cfg, {"wecom": Conn()}, wake=lambda: None)
    x = s.context(con, sort.part_of(msg["conv"]), [{"msg": msg["key"]}], NOW)
    h = sort.handlers(s, x, lambda: store.connect(cfg.db_path))
    h["new_task"][0]({"title": "开权限", "action": "开权限", "msgs": [1], "card": "grant",
                      "start": True, "rule": configured[1]["id"]})
    tid = x.created[0]
    assert talk.latest(con, tid)["status"] == "running"
    mgr = talk.Manager(cfg, s.conns)
    spec = {"item_id": tid, "say_here": True}
    assert mgr._decide(spec, tools.name("send"), {})[0] == "ask"
    assert mgr._decide(spec, tools.name("send"), {"to": "张三"})[0] == "ask"
    assert mgr._decide(spec, tools.name("send"), {"to": "李四"})[0] == "allow"
    assert mgr._decide(spec, tools.name("submit"), {})[0] == "allow"
    outbox.queue(con, tid, {"text": "已开通"}, {"error": "暂时失败"}, NOW)
    con.commit()
    outbox.Dispatcher(cfg, s.conns, notify_fn=lambda *a, **k: None).tick(NOW + 100)
    assert not s.conns["wecom"].out
    assert "规则" in con.execute("select error from outbox where kind='reply'").fetchone()[0]


def test_correction_stays_with_the_archived_message(cfg, configured, con):
    add_msg(con, t=1900)
    say(cfg, con, rule=configured[0]["id"])
    add_msg(con, t=1950)
    say(cfg, con, rule=configured[1]["id"])
    old, new = rules.to_json(cfg, con)["items"]
    assert old["logs"][0]["item_id"] != new["logs"][0]["item_id"]
    assert store.get_item(con, old["logs"][0]["item_id"])["archived"] == 1


def test_recheck_after_claim(cfg, configured, con, monkeypatch):
    from core import actions
    send = actions.send
    def before_send(*args, **kw):
        assert put(cfg, [configured[1]])["ok"]
        return send(*args, **kw)
    monkeypatch.setattr(actions, "send", before_send)
    add_msg(con, t=1900)
    conn, _, _ = say(cfg, con, rule=configured[0]["id"])
    assert not conn.out
    assert con.execute("select status from items where kind='reply'").fetchone()[0] == "open"


def test_offline_changes_do_not_inherit_grants(cfg, configured):
    raw = rules.path(cfg).read_text()
    rules.path(cfg).write_text(raw.replace("问放假", "问工资"))
    assert not any(r["allow"] for r in rules.snapshot(cfg).items)


def test_task_grant_survives_other_rules_but_not_reactivation(cfg, configured, con):
    from core import rule_records
    add_msg(con, t=1900)
    msg = con.execute("select * from messages").fetchone()
    s = sort.Sorter(cfg, {"wecom": Conn()})
    x = s.context(con, sort.part_of(msg["conv"]), [{"msg": msg["key"]}], NOW)
    con.execute("insert into items(id,kind,conv) values('t','todo',?)", (x.conv,))
    rule_records.bind_task(con, "t", x, configured[0]["id"])
    con.commit()
    assert not rule_records.reply_hold(con, cfg, "t", "")
    assert put(cfg, [configured[0], {**configured[1], "allow": True}])["ok"]
    assert not rule_records.reply_hold(con, cfg, "t", "张三")
    assert put(cfg, [{**r, "allow": False} for r in configured])["ok"]
    assert put(cfg, configured)["ok"]
    assert rule_records.reply_hold(con, cfg, "t", "")


def test_old_logs_are_not_all_assigned_to_latest_archive(cfg, configured, con):
    add_msg(con, t=1900)
    say(cfg, con, rule=configured[0]["id"])
    rid = con.execute("select item_id from auto_log").fetchone()[0]
    con.execute("insert into auto_log(item_id,status,ext_id,at) values(?,'sent','old',1)", (rid,))
    con.commit()
    add_msg(con, t=1950)
    say(cfg, con, rule=configured[1]["id"])
    old = con.execute("select item_id from auto_log where ext_id='old'").fetchone()[0]
    recent = con.execute("select item_id from auto_log where ext_id='x1'").fetchone()[0]
    assert recent != old and recent != rid
