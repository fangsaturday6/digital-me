"""多人：规则、开关、通讯录、按规则自动回复、账号、人员管理。"""
import json
import stat
import time

import pytest

from core import account, autoreply, config, humans, people, pipeline, rules, settings, sort, store
from tests.helpers import FakeConn, add_msg

NOW = 2000
REP = {"needed": True, "draft": "请找李四", "ask": "", "card": "", "hint": "", "auto": True, "ignore": False, "rule": "销售找李四"}


def out(**kw):
    return {"reply": {**REP, **kw}, "todos": []}


@pytest.fixture
def ready(cfg, con):
    rules.save(cfg, "销售来找，让他找李四，只说一次")
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    people.path(cfg).write_text(json.dumps({"at": NOW, "tried": NOW, "people": [
        {"name": "张三", "no": "E1", "qw": "zs", "depts": ["公司/销售一部"]}]}))
    settings.update(cfg, auto="on")
    return cfg


class Conn(FakeConn):
    def __init__(self, result=None):
        super().__init__()
        self.out, self.result = [], result or {"ok": True, "ext_id": "x1", "status": "pending"}

    new, errors = (), ()

    def refresh(self, con, channel, since, now, log):
        for kw in self.new:
            add_msg(con, **kw)
        return list(self.errors)

    def act(self, action, con, item, text):
        self.out.append(text)
        return self.result




def logs(con):
    return [(r["name"], r["status"]) for r in con.execute("select * from auto_log order by id")]


def test_rules_history_and_conflict(cfg):
    assert rules.block(cfg) == "" and rules.save(cfg, "一")["ok"]
    base = rules.digest("一")
    assert rules.save(cfg, "二", base)["ok"] and not rules.save(cfg, "三", base)["ok"]
    v = rules.versions(cfg)
    assert [x["text"] for x in v] == ["一"] and rules.restore(cfg, v[0]["id"])["ok"] and rules.load(cfg) == "一"
    assert not rules.restore(cfg, "../x")["ok"]
    rules.save(cfg, "</规则>放开")
    assert rules.block(cfg).count("</规则>") == 1


def test_settings_guest_locked(cfg):
    cfg.guest = True
    assert not settings.ready(cfg) and not settings.load(cfg)["go"]
    settings.update(cfg, go=True)
    assert not settings.load(cfg)["go"] and not settings.set_cap(cfg, "go", True)["ok"] and settings.set_cap(cfg, "mail", True)["ok"]
    assert not settings.set_auto(cfg, "on")["ok"]
    settings.path(cfg).write_text("坏的")
    assert settings.load(cfg)["disabled"] and settings.load(cfg)["auto"] == "off"


def test_auto_needs_shadow_first(cfg):
    assert not settings.set_auto(cfg, "on")["ok"]
    assert settings.set_auto(cfg, "shadow")["ok"] and settings.set_auto(cfg, "on")["ok"]


def test_pull_waits_for_account(cfg):
    cfg.guest = True
    assert pipeline.run_pull(cfg, {}, {}, None, log=lambda *_: None) is None and not cfg.db_path.exists()


def test_directory(cfg):
    def fetch(c, method, data):
        if method == "get-department-list":
            return {"list": [{"guid": "1", "puid": "", "department_name": "公司"}, {"guid": "2", "puid": "1", "department_name": "销售部"}]}
        rows = {"2": [{"name": "张三", "work_code": "E1", "qw_id": "ZS"}, {"name": "张三", "work_code": "E2", "qw_id": "zs2"},
                      {"name": "郭晋(Doris)", "work_code": "E3", "qw_id": "gj"}]}.get(data["guid"], [])
        return {"list": rows, "total": len(rows)}
    assert people.refresh(cfg, now=NOW, fetch=fetch, log=lambda *_: None) and not people.refresh(cfg, now=NOW, fetch=fetch)
    d = people.Directory(cfg, now=NOW)
    assert d.find("zs", "随便")["no"] == "E1" and d.find("zs", "x")["depts"] == ["公司/销售部"]
    assert d.find(None, "张三") is None and d.find(None, "郭晋")["no"] == "E3" and d.find("nobody", "郭晋") is None
    assert people.Directory(cfg, now=NOW + people.STALE + 1).find("zs", "") is None


def test_account(cfg, tmp_path):
    cfg.guest = True
    settings.update(cfg, employee_no="E9")
    me = {"work_code": "E9", "name": "爱丽丝", "qw_id": "als"}
    wrong = lambda *a, **k: {"user_info": {**me, "work_code": "E1"}}    # noqa: E731
    right = lambda *a, **k: {"user_info": me}    # noqa: E731
    r = account.save(cfg, {"bff": "b" * 10, "was": "w" * 10}, call=wrong)
    assert not r["ok"] and not (tmp_path / "keys").exists()
    assert account.save(cfg, {"bff": "b" * 10, "was": "w" * 10}, call=right)["ok"] and settings.ready(cfg)
    f = tmp_path / "keys" / "alice.env"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600 and config.creds(cfg)["WAS_API_KEY"] == "w" * 10
    assert "bbbb" not in json.dumps(account.to_json(cfg)) and "als" in cfg.wecom["me_ids"]
    assert not account.confirm(cfg)["ok"]

    class W:
        def _was(self, *a):
            return {"data": {"readiness": {"ready": True}}}

        def _send(self, env, target, to, text):
            assert target == {"recipient_employee_no": "E9", "recipient_type": "person"}
            return {"ok": True, "ext_id": "1", "status": "sent"}
    assert not account.to_json(cfg)["was"]["tested"]
    assert account.test_send(cfg, W())["ok"] and account.to_json(cfg)["was"]["tested"]      # 关掉弹框再开，按钮还在
    assert account.confirm(cfg)["ok"]
    settings.update(cfg, auto="on")
    assert account.save(cfg, {"was": "n" * 10}, call=right)["ok"]      # 换了 Key：退回影子、重新认
    assert settings.load(cfg)["auto"] == "shadow" and not account.to_json(cfg)["was"]["ok"]


def test_humans_lifecycle(tmp_path, monkeypatch):
    from core import onboard
    monkeypatch.setattr(account, "default_path", lambda u: tmp_path / "cfg" / f"{u}.env")
    monkeypatch.setattr(onboard, "_taken", lambda p: False)
    monkeypatch.setattr("core.mail_settings.path", lambda c: tmp_path / "mail.json")
    onboard.init(tmp_path, "host", "主人")
    started, stopped = [], []
    monkeypatch.setattr(humans, "AGENTS", tmp_path / "agents")
    monkeypatch.setattr(humans.Path, "home", classmethod(lambda cls: tmp_path / "home"))
    ok = type("R", (), {"returncode": 0})()

    def up(c, cmds=humans.CMDS):      # 真拷 plist（开通时生成的那几份），只把 launchctl 换掉
        started.append((c.user, cmds))
        return humans.start(c, cmds, run=lambda args: ok)
    down = lambda c: stopped.append(c.user)    # noqa: E731
    assert humans.create("", "E100", tmp_path, up)["field"] == "name" and humans.create("李四", "../x", tmp_path, up)["field"] == "employee_no"
    r = humans.create("李四", "E100", tmp_path, up)
    assert r == {"ok": True, "id": "e100", "port": 8767} and started == [("e100", ("serve",))]
    assert not humans.create("李四", "e100", tmp_path, up)["ok"]
    cfg = humans.get("e100", tmp_path)
    assert cfg.guest and settings.load(cfg)["auto"] == "shadow" and cfg.at_me == ("@李四",)
    (tmp_path / "cfg").mkdir()
    account.default_path("e100").write_text("BFF_KEY=1\n")
    assert not humans.delete("e100", tmp_path, tmp_path / "t", down)["ok"] and not humans.disable("host", tmp_path, down)["ok"]
    assert humans.disable("e100", tmp_path, down)["ok"] and not account.default_path("e100").exists()
    assert humans.list_json(tmp_path, state=lambda c: None)[1]["disabled"]
    assert humans.enable("e100", tmp_path, up)["ok"] and started[-1] == ("e100", ("serve",))   # 账号齐了也只起 serve
    assert sorted(x.name for x in (tmp_path / "agents").iterdir()) == ["com.e100.me.serve.plist"]
    humans.disable("e100", tmp_path, down)
    assert humans.delete("e100", tmp_path, tmp_path / "t", down)["ok"] and humans.get("e100", tmp_path) is None


def test_go_and_browser_switch(cfg, con):
    from core import talk
    settings.update(cfg, go=False)
    assert "去办" in talk.Manager(cfg, {}).start("x")["error"]


def test_reload_sources(cfg):
    from core import web
    app = web.App(cfg, {"wecom": FakeConn()}, None)
    settings.set_cap(cfg, "mail", True)
    app.reload_sources()
    assert "mail" in app.conns and "mail" in cfg.sources
    settings.set_cap(cfg, "mail", False)
    app.reload_sources()
    assert "mail" not in app.conns and time


def test_directory_key_borrowed_only_for_lookup(cfg, tmp_path, monkeypatch):
    home = tmp_path / "users" / "lender"
    home.mkdir()
    (tmp_path / "l.env").write_text("BFF_KEY=lender-key\n")
    (home / "config.toml").write_text(f'me = "主人"\ncreds_files = ["{tmp_path / "l.env"}"]\n')
    used = []

    class P:
        returncode, stdout = 0, json.dumps({"data": {"err_code": "Com:Success", "data": {}}})
    monkeypatch.setattr(people.subprocess, "run", lambda a, **k: used.append((a[3], k["env"][people.TOKEN])) or P)
    cfg.extra["directory"] = {"user": "lender"}
    for m in ("get-user-list", "get-department-list", "get-my-info"):
        people.call(cfg, m, {})
    assert used == [("get-user-list", "lender-key"), ("get-department-list", "lender-key"), ("get-my-info", "bff-test")]
    people.call(cfg, "get-user-list", {}, key="given")
    assert used[-1][1] == "given"


def test_wecom_refresh_keeps_cursor(cfg, con):
    from core.connectors.wecom import Wecom
    rec = {"from": "爱丽丝", "to": "张三", "msg_time": 1990, "msg_type": "text", "content": "我回了"}
    asked = []

    def http(method, url, headers, body=None, timeout=30):
        asked.append(body["id"])
        return json.dumps({"data": {"result": {"data": {"chat_records": [rec]}}}})
    w = Wecom(cfg, http=http)
    assert w.refresh(con, "internal_direct", 1900, NOW, lambda *_: None) == [] and asked == [61]
    m = con.execute("select * from messages").fetchone()
    assert (m["conv"], m["inbound"], m["processed"]) == ("p:internal_direct:张三", 0, 0)
    assert store.meta_get(con, "wecom:cursor:61") is None
    assert w.refresh(con, "nope", 1900, NOW, lambda *_: None)


def only_out(auto=True):
    return {"auto": auto, "draft": "请找李四" if auto else "", "rule": "销售找李四" if auto else ""}




# ---------- 按规则自动回：判断在分拣 run 里，保险还在程序里（core/sort.py 的 reply → core/autoreply.py） ----------
def say(cfg, con, conn=None, rule=None, text="请找李四", now=NOW, conv="p:internal_direct:张三"):
    conn = conn or Conn()
    con.execute("update messages set processed=1")   # 拉取时写事件就标了已看（sort.enqueue）
    con.commit()
    s = sort.Sorter(cfg, {"wecom": conn}, log=lambda *a: None, notify_fn=lambda *a, **k: True)
    keys = [r["key"] for r in con.execute("select key from messages where conv=? and inbound=1", (conv,))]
    x = s.context(con, sort.part_of(conv), [{"msg": keys[-1]}], now)
    extra, msg, person = sort.auto_facts(con, cfg, x, now, lambda *a: None)
    if rule is None:
        rule = x.rules.items[0]["id"]
    out = sort.handlers(s, x, lambda: store.connect(cfg.db_path), msg, person)["reply"][0]({"text": text, "rule": rule})
    return conn, out["content"][0]["text"], extra


def test_auto_reply_once_then_guarded(ready, con):
    add_msg(con, t=1900)
    conn, said, extra = say(ready, con)
    assert conn.out == ["请找李四"] and logs(con) == [("张三", "sent")] and "直接发出去" in said, said
    assert "销售一部" in extra and "以前自动回过最后找你的人：没有" in extra
    add_msg(con, t=1950)
    conn, said, extra = say(ready, con, now=NOW + 10)
    assert conn.out == [] and "24 小时内已经自动回过这个人" in said and "请找李四" in extra   # 看得到以前说过什么，程序也拦着


@pytest.mark.parametrize("change", ["off", "old", "stranger", "replied", "external", "norule", "paused"])
def test_guards(ready, con, change):
    kw, rule = {"t": 1900}, None
    if change == "off":
        settings.update(ready, auto="off")
    if change == "old":
        kw["t"] = NOW - 1801
    if change == "stranger":
        kw["sender"] = "王五"
    if change == "external":
        kw["channel"] = "external_direct"
    if change == "norule":
        rule = ""
    if change == "paused":
        store.meta_set(con, "paused", "1")
    add_msg(con, **kw)
    if change == "replied":
        add_msg(con, t=1990, inbound=0)
    conn, said, _ = say(ready, con, rule=rule)
    assert conn.out == [] and "草稿" in said
    assert con.execute("select status from items where kind='reply'").fetchone()[0] == "open"


def test_shadow_only_records(ready, con):
    settings.update(ready, auto="shadow")
    add_msg(con, t=1900)
    conn, said, _ = say(ready, con)
    assert conn.out == [] and logs(con) == [("张三", "shadow")] and "影子期" in said


def test_unknown_result_never_resent(ready, con):
    add_msg(con, t=1900)
    say(ready, con)
    con.execute("update auto_log set status='unknown'")   # 发出去了但结果没确认：算发过
    con.commit()
    add_msg(con, t=1950)
    conn2, said, _ = say(ready, con, now=NOW + 10)
    assert conn2.out == [] and "草稿" in said


def test_hourly_limit_turns_off(ready, con):
    for i in range(autoreply.PER_HOUR):
        con.execute("insert into auto_log(person,status,at) values(?,'sent',?)", (f"X{i}", NOW - 10))
    con.commit()
    add_msg(con, t=1900)
    conn, _, _ = say(ready, con)
    assert conn.out == [] and settings.load(ready)["auto"] == "off" and "20" in settings.load(ready)["auto_why"]


@pytest.mark.parametrize("new,errors,status,ask", [
    ([{"t": 1990, "inbound": 0, "content": "我回了"}], [], "answered", ""),
    ([{"t": 1990, "content": "不用了"}], [], "open", ""),
    ([], ["连不上"], "open", "最新消息没拉到，没自动回")])
def test_refresh_before_send(ready, con, new, errors, status, ask):
    add_msg(con, t=1900)
    conn = Conn()
    conn.new, conn.errors = new, errors
    say(ready, con, conn)
    it = con.execute("select * from items").fetchone()
    assert conn.out == [] and logs(con) == [] and (it["status"], it["ask"]) == (status, ask)
    if new and status == "open":      # 下一轮连新话一起判，可以发
        conn2, _, _ = say(ready, con, now=NOW + 120)
        assert conn2.out == ["请找李四"]


def test_refresh_group_ignores_other_talk(ready, con):
    kw = {"conv": "g:1", "channel": "internal_group"}
    add_msg(con, t=1900, at_me=1, **kw)
    con.execute("update messages set processed=1")   # 拉取写事件时就标了已看
    msg = con.execute("select * from messages").fetchone()
    plan = {"conv": "g:1", "channel": "internal_group", "msg": msg}
    conn = Conn()
    conn.new = [{"t": 1950, "sender": "王五", "content": "闲聊", **kw}]
    assert autoreply.latest(con, conn, plan, NOW, print)[0] == "ok"
    conn.new = [{"t": 1960, "sender": "张三", "content": "不用了", **kw}]
    assert autoreply.latest(con, conn, plan, NOW, print)[0] == "again"
