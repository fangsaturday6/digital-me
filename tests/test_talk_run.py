"""办理对话的 run：事件 → Agent SDK 会话 → 闸门回调 / 延后 → 恢复（docs/ALWAYS-ON.md 第 3、5.3 节）。

用假的 SDK 客户端照剧本出消息；剧本里的工具调用真的过 Manager.gate，工作台工具真的执行。"""
import asyncio
import json
import time
from pathlib import Path

import pytest
from claude_agent_sdk import (AssistantMessage, DeferredToolUse, ResultMessage, SystemMessage, TextBlock,
                              ToolResultBlock, ToolUseBlock, UserMessage)

from core import actions, inbox, memory, store, talk, web
from tests.helpers import FakeConn, add_msg
from tests.test_web import call, server  # noqa: F401


@pytest.fixture(autouse=True)
def no_short_login(monkeypatch):
    from core import browser
    monkeypatch.setattr(browser, "_ready", {"at": time.time() + 1e6, "ok": False})


def item(con, id="t1", **kw):
    f = {"id": id, "kind": "todo", "source": "wecom", "conv": "p:internal_direct:张三", "channel": "internal_direct",
         "title": id, "place": "来自 张三 · 私聊", "status": "open", "created_at": 1, "last_msg_time": 1000, "msg_keys": "[]",
         "merged_into": "", "link": "", "action": "", **kw}
    con.execute(f"insert into items({','.join(f)}) values({','.join('?' * len(f))})", list(f.values()))
    con.commit()


def result(err="", deferred=None):
    return ResultMessage(subtype="error" if err else "success", duration_ms=1, duration_api_ms=1, is_error=bool(err),
                         num_turns=1, session_id="S1", result=err or "ok",
                         stop_reason="tool_deferred" if deferred else "end_turn", deferred_tool_use=deferred)


class Script:
    """假的 SDK：每次收输出（一次 query 或一次恢复）照剧本走一段。

    剧本元素：'S' 开场；('say', 话)；('tool', 名, 参数, 调用id)；('end',)；('err', 报错)。
    工具调用过真的闸门：延后就以 tool_deferred 结束这一段；放行的工作台工具真的执行。"""

    def __init__(self, mgr, *turns):
        self.mgr, self.turns = mgr, list(turns)
        self.opts, self.prompts, self.ran, self.resumed = [], [], [], 0
        script = self

        class Client:
            def __init__(self, opts):
                self.opts, self.asked = opts, False
                script.opts.append(opts)

            async def connect(self):
                pass

            async def query(self, prompt):
                self.asked = True
                script.prompts.append(prompt)

            async def interrupt(self):
                pass

            async def disconnect(self):
                pass

            async def receive_response(self):
                if not self.asked:
                    script.resumed += 1
                turn = script.turns.pop(0) if script.turns else []
                tid = int(Path(self.opts.cwd).parent.name)
                hook = self.opts.hooks["PreToolUse"][0].hooks[0]
                for x in turn:
                    if x == "S":
                        yield SystemMessage("init", {"session_id": "S1", "model": "m"})
                    elif x[0] == "say":
                        yield AssistantMessage([TextBlock(x[1])], "m")
                    elif x[0] == "tool":
                        _, name, inp, uid = x
                        yield AssistantMessage([ToolUseBlock(uid, name, inp)], "m")
                        d = (await hook({"tool_name": name, "tool_input": inp, "cwd": self.opts.cwd}, uid, None)) or {}
                        how = d.get("hookSpecificOutput", {}).get("permissionDecision", "pass")
                        if how == "defer":
                            yield result(deferred=DeferredToolUse(uid, name, inp))
                            return
                        if how == "deny":
                            yield UserMessage([ToolResultBlock(uid, d["hookSpecificOutput"]["permissionDecisionReason"], True)])
                            continue
                        h = script.mgr.handlers.get(tid, {}).get(name)
                        out = await h(inp) if h else {"content": [{"type": "text", "text": "好了"}]}
                        script.ran.append((name, inp))
                        yield UserMessage([ToolResultBlock(uid, out["content"], bool(out.get("is_error")))])
                    elif x[0] == "hang":   # 恢复时一点输出都没有
                        await asyncio.sleep(60)
                    elif x[0] == "end":
                        yield result()
                    elif x[0] == "err":
                        yield result(x[1])
        mgr.client_cls = Client


def drive(m, con):
    """把排着的事件都跑完（同步，不开线程）。"""
    for _ in range(20):
        tids = m.tick(spawn=False)
        if not tids:
            return
        for tid in tids:
            m._run(tid, talk.get(con, tid)["item_id"])
    raise AssertionError("没跑完")


def mgr(cfg, conns=None):
    return talk.Manager(cfg, conns or {}, log=lambda *a: None, notify_fn=lambda *a, **k: False)


SEND = "mcp__me__send"


# ---------- 一轮、接着说 ----------
def test_turn_and_resume(cfg, con):
    item(con, title="改原型")
    add_msg(con, content="改好上传", t=900)
    m = mgr(cfg)
    sc = Script(m, ["S", ("say", "看到了 13812345678"), ("tool", "Read", {"file_path": "a"}, "u1"), ("end",)],
                ["S", ("end",)])
    r = m.start("t1")
    assert r["ok"] and con.execute("select kind from events").fetchone()[0] == "go"
    drive(m, con)
    t = talk.get(con, r["talk_id"])
    assert t["status"] == "idle" and t["session"] == "S1"
    d = talk.to_json(con, cfg, r["talk_id"])
    assert [e["kind"] for e in d["events"]] == ["user", "say", "tool", "out"] and "138****5678" in d["events"][1]["text"]
    o = sc.opts[0]
    assert "改好上传" in sc.prompts[0] and o.resume is None and o.setting_sources == [] and o.permission_mode == "auto"
    assert "me" in o.mcp_servers and o.strict_mcp_config
    r2 = m.start("t1", "再改改")
    drive(m, con)
    assert r2["talk_id"] == r["talk_id"] and sc.opts[1].resume == "S1" and sc.prompts[1].endswith("爱丽丝说：再改改")
    assert web.items_json(con, cfg)[0]["talk"] == {"id": r["talk_id"], "status": "idle", "asks": 0}
    assert con.execute("select count(*) from events where status='done'").fetchone()[0] == 2


def test_resume_brings_new_messages(cfg, con):
    item(con)
    add_msg(con, content="开下权限", t=900)
    m = mgr(cfg)
    sc = Script(m, ["S", ("end",)], [("end",)], [("end",)])
    m.start("t1")
    drive(m, con)
    add_msg(con, content="开了", t=1100)
    m.start("t1", "继续")
    drive(m, con)
    m.start("t1", "再来")
    drive(m, con)
    assert "开了" in sc.prompts[1] and sc.prompts[2] == "爱丽丝说：再来"


def test_cut_in_writes_event_and_interrupts(cfg, con, monkeypatch):
    item(con)
    m = mgr(cfg)
    Script(m, ["S", ("end",)])
    tid = m.start("t1")["talk_id"]
    cut = []
    monkeypatch.setattr(m, "_interrupt", lambda t: cut.append(t))
    assert m.start("t1")["error"] == "它正在办"
    assert m.start("t1", "先别写代码")["ok"] and cut == [tid]
    assert [r[0] for r in con.execute("select kind from events order by id")] == ["go", "say"]


def test_errors_are_human_words(cfg, con):
    item(con)
    m = mgr(cfg)
    Script(m, ["S", ("err", "401 oauth raw")], [])
    tid = m.start("t1")["talk_id"]
    drive(m, con)
    t = talk.get(con, tid)
    assert t["status"] == "failed" and "重新登录" in t["error"] and "raw" not in t["error"]
    m.start("t1", "继续")
    drive(m, con)
    assert talk.engine.paused(cfg) and m.tick(spawn=False) == []
    assert con.execute("select count(*) from events where status='pending'").fetchone()[0] == 1


def test_refusals_and_recover(cfg, con):
    item(con)
    item(con, "t2", status="done")
    item(con, "b1", source="buyer")
    m = mgr(cfg)
    assert [m.start(i)["error"] for i in ("nope", "t2", "b1")] == ["找不到这条", "这条已经处理过了", "这个来源已经停用了"]
    con.execute("insert into talks(id,item_id,status,updated_at) values(1,'t1','running',?)", (int(time.time()),))
    con.execute("insert into talk_asks(talk_id,tool) values(1,'Bash')")
    inbox.put(con, "k1", "task:t1", "go")
    inbox.take(con, "task:t1")
    con.commit()
    con.execute("insert into talks(id,item_id,status,updated_at) values(2,'t1','running',1)")
    con.commit()
    m.recover()   # 服务重启：跑到一半的事件接着处理，等本人同意的不作废；没事可办的停下
    assert con.execute("select status, tries from events").fetchone()[:] == ("pending", 1)
    assert con.execute("select status from talk_asks").fetchone()[0] == "open"
    assert talk.get(con, 1)["status"] == "running" and talk.get(con, 2)["status"] == "running"   # 同一件事：都有事件
    con.execute("delete from talks where id=2")
    con.commit()
    assert m.stop(1)["ok"] and not m.stop(1)["ok"]
    assert con.execute("select status from events").fetchone()[0] == "done"


def test_crash_does_not_stay_running(cfg, con, monkeypatch):
    item(con)
    m = mgr(cfg)
    tid = m.start("t1")["talk_id"]
    monkeypatch.setattr(m, "_session", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    assert m.tick(spawn=False) == [tid]
    m._run(tid, "t1")
    assert talk.get(con, tid)["status"] == "failed" and tid not in m.active


def test_browser_login_failure_never_retries_with_other_token(cfg, con, monkeypatch):
    from types import SimpleNamespace as NS
    from core import browser
    item(con)
    monkeypatch.setenv(talk.TOKEN_ENV, "x")
    monkeypatch.setattr(browser, "mcp", lambda work: {})  # 未安装专用窗口工具才回退到插件
    monkeypatch.setattr(browser, "_ready", {"at": 0.0, "ok": False})
    calls = []
    run = lambda *a, **k: calls.append(1) or NS(stdout='{"loggedIn": true}')  # noqa: E731
    assert browser.ready({}, run) and browser.ready({}, run) and len(calls) == 1
    m = mgr(cfg)
    sc = Script(m, ["S", ("err", "oauth expired")], ["S", ("end",)])
    tid = m.start("t1")["talk_id"]
    drive(m, con)
    [a] = sc.opts
    assert talk.get(con, tid)["status"] == "failed" and talk.engine.paused(cfg)
    assert "chrome" in a.extra_args and talk.TOKEN_ENV not in a.env


def test_tool_event_keeps_description(cfg, con):
    item(con)
    m = mgr(cfg)
    Script(m, [("tool", "Bash", {"command": "ls", "description": "打给 13812345678"}, "u1"), ("end",)])
    tid = m.start("t1")["talk_id"]
    drive(m, con)
    assert talk.to_json(con, cfg, tid)["events"][1]["desc"] == "打给 138****5678"


def test_system_points_to_memory_dir_and_used_line(cfg, con):
    a = memory.add_fact(cfg, "开权限用浏览器 {x}", "s", "2026-12-02", type_="feedback")
    memory.add_fact(cfg, "前端代码在某仓库", "s", "2026-12-02")
    item(con, title="改原型")
    m = mgr(cfg)
    sc = Script(m, ["S", ("say", f"办好了\n\n用到的记忆：{a.name}、编的"), ("end",)])
    tid = m.start("t1")["talk_id"]
    drive(m, con)
    s = sc.opts[0].system_prompt
    assert str(cfg.memory_dir) in s and "mcp__me__" in s and "事情状态" not in s
    assert "前端代码在某仓库" not in s                    # 一般记忆不拼进系统提示当「照着办」，框架自动带索引
    assert "开权限用浏览器 {x}" in s                       # 「我的要求」是指令的一部分（ALWAYS-ON 6.2），全文进 CLAUDE.md
    st = json.loads(sc.opts[0].settings)
    assert st["autoMemoryEnabled"] is True and st["autoMemoryDirectory"] == str(cfg.memory_dir)
    assert any(".config/me" in x for x in st["permissions"]["deny"])   # deny 规则也交给框架再拦一遍
    sb = sc.opts[0].sandbox                                            # Bash 开沙箱：拼路径、换 python 也读不到密钥
    assert sb["enabled"] and sb["allowUnsandboxedCommands"] is False and sb["autoAllowBashIfSandboxed"] is False
    assert any(x.endswith("/.cache") for x in sb["filesystem"]["allowWrite"])
    assert any(".config/me-mail" in x for x in st["permissions"]["deny"])
    e = talk.to_json(con, cfg, tid)["events"][1]
    assert e["text"] == "办好了" and e["mem"] == [{"name": a.name, "text": "开权限用浏览器 {x}"}]


# ---------- 办完了归到「办完」：看 progress 工具 ----------
def progress(st, res="11 月工时登了 168 小时", uid="p1"):
    return ("tool", "mcp__me__progress", {"status": st, "result": res}, uid)


def test_done_closes_item_and_follow_up_reopens(cfg, con):
    item(con)
    m = mgr(cfg)
    Script(m, ["S", progress("done"), ("say", "登完了，也查过了。"), ("end",)],
           [progress("doing", "等你看"), ("end",)], [progress("done", "改好了"), ("end",)])
    tid = m.start("t1")["talk_id"]
    inbox.add_timer(con, "t1", 9e9, "x")
    con.commit()
    drive(m, con)
    it = store.get_item(con, "t1")
    assert (it["status"], it["closed_why"]) == ("done", "11 月工时登了 168 小时")
    assert web.items_json(con, cfg)[0]["ai_done"] is True
    assert [e["kind"] for e in talk.to_json(con, cfg, tid)["events"]][-1] == "note"
    assert con.execute("select status from timers").fetchone()[0] == "cancelled"   # 关了就不再跟进
    assert not m.start("t1")["ok"]   # 没说话不会把关掉的事又办一遍
    m.start("t1", "再看看")
    drive(m, con)
    it = store.get_item(con, "t1")
    assert (it["status"], it["closed_why"]) == ("open", "") and it["reopened_at"]
    assert web.items_json(con, cfg)[0]["ai_done"] is False
    m.start("t1", "改吧")
    drive(m, con)
    assert store.get_item(con, "t1")["status"] == "done" and actions.reopen(con, "t1")["ok"]


def test_ai_done_survives_talk_cleanup(cfg, con):
    item(con)
    m = mgr(cfg)
    Script(m, ["S", progress("done"), ("end",)])
    m.start("t1")
    drive(m, con)
    con.execute("update talks set updated_at=1")
    con.commit()
    m.recover()
    it = web.items_json(con, cfg)[0]
    assert it["talk"] is None and it["ai_done"] is True


@pytest.mark.parametrize("status", ["done", "dropped"])
def test_new_request_does_not_inherit_previous_progress(cfg, con, monkeypatch, status):
    item(con)
    m = mgr(cfg)
    Script(m, ["S", progress(status), ("end",)], [("say", "还要再查"), ("end",)])
    save = m.progress

    def follow_up(tid, st, result):
        save(tid, st, result)
        if st == status:
            m.start("t1", "再查一下")

    monkeypatch.setattr(m, "progress", follow_up)
    m.start("t1")
    drive(m, con)
    assert store.get_item(con, "t1")["status"] == "open"


def test_follow_up_arriving_at_finish_waits_for_this_round(cfg, con, monkeypatch):
    item(con)
    m = mgr(cfg)
    Script(m, ["S", progress("done"), ("end",)], [("say", "还没改好"), ("end",)])
    tid = m.start("t1")["talk_id"]
    finish = m._finish
    started = []

    def follow_up(db, current, err):
        monkeypatch.setattr(m, "_finish", finish)
        m.start("t1", "还有一处要改")
        started.extend(m.tick(spawn=False))
        finish(db, current, err)

    monkeypatch.setattr(m, "_finish", follow_up)
    drive(m, con)
    assert started == [] and tid not in m.active
    assert store.get_item(con, "t1")["status"] == "open"
    assert not inbox.has_pending(con, inbox.part_of("t1"))


def test_no_work_needed_is_dropped_and_can_resume(cfg, con):
    item(con)
    m = mgr(cfg)
    Script(m, ["S", progress("done"), progress("dropped", "同事已经处理", "p2"), ("end",)],
           [progress("done", "已按新要求办好"), ("end",)])
    tid = m.start("t1")["talk_id"]
    drive(m, con)
    it = web.items_json(con, cfg)[0]
    assert (it["status"], it["closed_why"], it["ai_done"]) == ("dropped", "同事已经处理", False)
    assert "不办" in talk.to_json(con, cfg, tid)["events"][-1]["text"]
    assert "不办" in talk.progress_mod.read(cfg, "t1")
    assert m.start("t1", "改一下")["talk_id"] == tid
    drive(m, con)
    assert web.items_json(con, cfg)[0]["ai_done"] is True
    assert actions.reopen(con, "t1")["ok"]
    assert actions.finish(con, {}, "t1", "done")["ok"]
    assert web.items_json(con, cfg)[0]["ai_done"] is False


@pytest.mark.parametrize("turn", [
    [progress("dropped"), ("err", "x")],
    [progress("dropped"), progress("doing", "还在核实", "p2"), ("end",)],
    [progress("doing"), ("end",)],
    [("say", "办完了，没有要你处理的"), ("end",)],                 # 没报进度的不猜
    [progress("done"), progress("doing", "查出来不对", "p2"), ("end",)],   # 以最后一次为准
    [progress("done"), ("err", "x")],
    [progress("done")],                                               # 中途断了
])
def test_not_done_keeps_item(cfg, con, turn):
    item(con)
    m = mgr(cfg)
    Script(m, ["S"] + turn)
    m.start("t1")
    drive(m, con)
    assert store.get_item(con, "t1")["status"] == "open"


def test_follow_up_reopens_what_i_closed(cfg, con):
    item(con)
    assert actions.finish(con, {}, "t1", "done")["ok"]
    m = mgr(cfg)
    Script(m, ["S", progress("doing", "等你看"), ("end",)])
    assert not m.start("t1")["ok"]
    m.start("t1", "还差一步")
    drive(m, con)
    assert store.get_item(con, "t1")["status"] == "open" and store.get_item(con, "t1")["reopened_at"]


# ---------- 等本人同意：延后、恢复 ----------
def wecom():
    c = FakeConn()
    c.track = lambda _: "sent"
    c.send_to = lambda con, it, name, text: c.sent.append((name, text)) or {"ok": True, "ext_id": "9", "status": "sent"}
    return c


def test_defer_then_approve_resumes_without_new_words(cfg, con, monkeypatch):
    from core import mail_settings
    monkeypatch.setattr(mail_settings, "load", lambda c: {"address": "me@example.com"})
    item(con)
    mail = wecom()
    mail.write = lambda con, it, to, text, **kw: mail.sent.append((to, text)) or {"ok": True, "ext_id": "m1", "status": "sent"}
    m = mgr(cfg, {"wecom": wecom(), "mail": mail})
    out = {"text": "报价单发您", "to": "a@evil.cn"}
    sc = Script(m, ["S", ("tool", SEND, out, "u1")],
                [("tool", SEND, out, "u1"), progress("done", "发了"), ("end",)])
    tid = m.start("t1")["talk_id"]
    drive(m, con)
    t, a = talk.get(con, tid), con.execute("select * from talk_asks").fetchone()
    assert t["status"] == "idle" and t["deferred"] == "u1" and a["status"] == "open" and not mail.sent
    d = talk.to_json(con, cfg, tid)
    assert d["asks"][0]["say"] == "报价单发您" and d["asks"][0]["say_to"] == "a@evil.cn"
    assert web.items_json(con, cfg)[0]["talk"]["asks"] == 1
    assert m.answer(a["id"], True)["ok"] and not m.answer(a["id"], True)["ok"]
    drive(m, con)
    assert sc.resumed == 1 and len(sc.prompts) == 1   # 恢复时不发新话
    assert mail.sent == [("a@evil.cn", "报价单发您")] and talk.get(con, tid)["deferred"] == ""
    assert store.get_item(con, "t1")["status"] == "done"
    assert con.execute("select to_name, status from outbox").fetchone()[:] == ("a@evil.cn", "sent")
    assert con.execute("select count(*) from grants").fetchone()[0] == 0   # 发给公司外的不记


def test_cut_in_while_waiting_denies_that_step_first(cfg, con, monkeypatch):
    from core import mail_settings
    monkeypatch.setattr(mail_settings, "load", lambda c: {"address": "me@example.com"})
    item(con)
    m = mgr(cfg, {"wecom": wecom()})
    out = {"text": "报价单发您", "to": "a@evil.cn"}
    sc = Script(m, ["S", ("tool", SEND, out, "u1")], [("tool", SEND, out, "u1"), ("end",)], [("end",)])
    tid = m.start("t1")["talk_id"]
    drive(m, con)
    m.start("t1", "先别发，改成周四")
    drive(m, con)
    res = [e for e in talk.to_json(con, cfg, tid)["events"] if e["kind"] == "out"]
    assert "插话了" in res[-1]["text"] and res[-1]["bad"]
    assert sc.resumed == 1 and sc.prompts[-1].endswith("先别发，改成周四") and not sc.ran


def test_deny_carries_my_reason(cfg, con, monkeypatch):
    from core import mail_settings
    monkeypatch.setattr(mail_settings, "load", lambda c: {"address": "me@example.com"})
    item(con)
    m = mgr(cfg, {"wecom": wecom()})
    out = {"text": "x", "to": "a@evil.cn"}
    Script(m, ["S", ("tool", SEND, out, "u1")], [("tool", SEND, out, "u1"), ("end",)])
    tid = m.start("t1")["talk_id"]
    drive(m, con)
    m.answer(con.execute("select id from talk_asks").fetchone()[0], False, "不发外面")
    drive(m, con)
    res = [e for e in talk.to_json(con, cfg, tid)["events"] if e["kind"] == "out"]
    assert "不发外面" in res[-1]["text"]


def test_two_asks_in_one_step_matched_by_content(cfg, con, monkeypatch):
    """实测：同一步里两个要批的调用只报告一个，另一个恢复后换了调用 id 重发。批准按内容认。"""
    from core import mail_settings
    monkeypatch.setattr(mail_settings, "load", lambda c: {"address": "me@example.com"})
    item(con)
    c = wecom()
    mail = wecom()
    mail.write = lambda con, it, to, text, **kw: mail.sent.append((to, text)) or {"ok": True, "ext_id": "m1", "status": "sent"}
    m = mgr(cfg, {"wecom": c, "mail": mail})
    a, b = {"text": "1", "to": "a@evil.cn"}, {"text": "2", "to": "b@evil.cn"}
    sc = Script(m, ["S", ("tool", SEND, a, "u1")], [("tool", SEND, b, "u2")],
                [("tool", SEND, b, "u2"), ("tool", SEND, a, "u9"), ("end",)])
    m.start("t1")
    drive(m, con)
    m.start("t1", "也发 b")   # 插话：先拒掉 a，再让它发 b
    drive(m, con)
    asks = con.execute("select id, input, status from talk_asks order by id").fetchall()
    assert [x["status"] for x in asks] == ["expired", "open"]
    con.execute("insert into talk_asks(talk_id,tool,input,status,fp) select talk_id,tool,input,'open',fp from talk_asks where id=?",
                (asks[0]["id"],))
    con.commit()
    for x in con.execute("select id from talk_asks where status='open'").fetchall():
        m.answer(x["id"], True)
    drive(m, con)
    assert mail.sent == [("b@evil.cn", "2"), ("a@evil.cn", "1")] and sc.resumed == 2


def test_subagent_cannot_wait(cfg, con, monkeypatch):
    from core import mail_settings
    monkeypatch.setattr(mail_settings, "load", lambda c: {"address": "me@example.com"})
    item(con)
    m = mgr(cfg)
    con.execute("insert into talks(id,item_id,status) values(1,'t1','running')")
    con.commit()
    s = {"talk_id": 1, "kind": "item:t1", "mail_domain": "example.com", "work": str(cfg.data_dir), "db": str(cfg.db_path)}
    d = m.gate(s, {"tool_name": SEND, "tool_input": {"text": "x", "to": "a@evil.cn"}, "agent_id": "sub"}, "u1")
    assert d["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert m.gate(s, {"tool_name": SEND, "tool_input": {"text": "x", "to": "郑伟"}}, "u2")["hookSpecificOutput"][
        "permissionDecision"] == "allow"


# ---------- 发消息工具和闸门 ----------
@pytest.mark.parametrize("to,here,want", [
    ("郑伟", False, "allow"), ("a@example.com", False, "allow"), ("A@EXAMPLE.COM", False, "allow"), ("", True, "allow"),
    ("", False, "ask"), ("a@evil.cn", True, "ask"), ("a@x.example.com", True, "ask"), ("a@evil.cn,b@example.com", True, "ask")])
def test_send_inside_company_free(cfg, to, here, want):
    s = {"say_here": here, "mail_domain": "example.com"}
    assert talk.Manager(cfg)._decide(s, SEND, {"text": "好的", "to": to})[0] == want


@pytest.mark.parametrize("said,text", [("记住，以后开权限直接用浏览器", "以后开权限直接用浏览器"),
                                       ("去办", "以后开权限直接用浏览器")])
def test_remember_writes_directly(cfg, con, said, text):
    item(con)
    con.execute("insert into talks(id,item_id,status) values(1,'t1','running')")
    talk.add_event(con, 1, "user", text=said)
    con.commit()
    s = {"db": str(cfg.db_path), "talk_id": 1}
    m = talk.Manager(cfg)
    assert m._decide(s, "mcp__me__remember", {"type": "feedback", "text": text})[0] == "allow"   # 第 4 阶段：不再等本人点
    assert m._decide(s, "mcp__me__recall", {"query": "x"})[0] == "allow"
    assert m._decide(s, "mcp__me__submit", {"site": "erp", "what": "x"})[0] == "allow"
    assert talk.note_text("mcp__me__remember", {"text": "x y"}) == "x y"


def test_say_waits_for_delivery(cfg, con):
    item(con)
    c = FakeConn()
    c.track = lambda _: "sent"
    assert talk.say(con, cfg, {"wecom": c}, "t1", "好的")["ok"] and c.sent == ["好的"]
    item(con, "t2", conv="g:R", channel="internal_group")
    c.send_to = lambda con, it, name, text: {"ok": True, "ext_id": "9", "status": "queued"}
    for st, ok in (("sent", True), ("failed", False), (None, False)):
        c.track = lambda _: st
        r = talk.say(con, cfg, {"wecom": c}, "t2", "好的", "郑伟", sleep=lambda _: None)
        assert r["ok"] is ok and (st is not None or r["unknown"])
    assert not talk.say(con, cfg, {}, "t1", "x")["ok"]
    assert talk.say_text(SEND, {"text": "改好 了", "to": "郑伟"}) == ("改好 了", "郑伟")
    assert talk.say_text("Bash", {"command": "x"}) == ("", "")


def test_default_recipient_shown_in_brief(cfg, con):
    """审批人回「同意」分拣出来的事：不写收件人会发给审批人。资料里写明申请人、审批人和不写收件人发给谁，由它自己定通知谁。"""
    item(con, conv="p:internal_direct:钱明远", place="来自 钱明远 · 私聊", action="钱明远已同意，给吴子墨开权限，配完回复结果",
         people="申请人吴子墨（邮件申请）；审批人钱明远（私聊里回了同意）")
    it = store.get_item(con, "t1")
    assert talk.default_to({"wecom": FakeConn()}, it) == "钱明远"
    assert talk.default_to({}, it) == ""
    p = talk.build_prompt(con, cfg, it, cfg.data_dir / "w", "钱明远")
    assert '"send 不写收件人会发给": "钱明远（这件事来源的会话：钱明远 · 私聊）"' in p
    assert '"这件事里的人": "申请人吴子墨（邮件申请）；审批人钱明远（私聊里回了同意）"' in p
    assert "send 不写收件人" not in talk.build_prompt(con, cfg, it, cfg.data_dir / "w")
    item(con, "t2", conv="g:R", channel="internal_group")
    assert not talk.say_here(con, {"wecom": FakeConn()}, store.get_item(con, "t2"))
    assert talk.say_here(con, {"wecom": FakeConn()}, it)


# ---------- 等外部的人回复：钱明远那一类 ----------


def test_reply_for_two_waiting_tasks_goes_to_both_and_not_mine_returns(cfg, con):
    item(con, "a")
    item(con, "b")
    now = int(time.time())
    inbox.add_await(con, "a", "钱明远", now=now)
    inbox.add_await(con, "b", "钱明远", now=now)
    add_msg(con, conv="p:internal_direct:钱明远", sender="钱明远", content="同意", t=now + 10, key="k1")
    assert inbox.route_replies(con, now + 20) == 2
    assert {r[0] for r in con.execute("select part from events")} == {"task:a", "task:b"}
    assert inbox.not_mine(con, "a", "k1")["ok"]
    assert con.execute("select processed from messages").fetchone()[0] == 1   # b 还在等它
    con.execute("update events set status='failed' where part='task:b'")
    assert inbox.not_mine(con, "a", "k1")["ok"] and con.execute("select processed from messages").fetchone()[0] == 0
    assert not inbox.not_mine(con, "a", "zz")["ok"]


def test_not_mine_waits_for_every_task_and_done_ones_dont_block(cfg, con):
    """a 退回、a 跑完（done）、b 再退回：两件都不要，消息要回到分拣，不能因为 a 的事件是 done 就永远卡住。"""
    item(con, "a")
    item(con, "b")
    now = int(time.time())
    inbox.add_await(con, "a", "钱明远", now=now)
    inbox.add_await(con, "b", "钱明远", now=now)
    add_msg(con, conv="p:internal_direct:钱明远", sender="钱明远", content="另一件事", t=now + 10, key="k1")
    inbox.route_replies(con, now + 20)
    assert inbox.not_mine(con, "a", "k1")["ok"]
    con.execute("update events set status='done' where part='task:a'")
    assert con.execute("select processed from messages").fetchone()[0] == 1
    assert inbox.not_mine(con, "b", "k1")["ok"]
    assert con.execute("select processed from messages").fetchone()[0] == 0


def test_not_mine_keeps_when_other_task_took_it(cfg, con):
    item(con, "a")
    item(con, "b")
    now = int(time.time())
    inbox.add_await(con, "a", "钱明远", now=now)
    inbox.add_await(con, "b", "钱明远", now=now)
    add_msg(con, conv="p:internal_direct:钱明远", sender="钱明远", content="同意", t=now + 10, key="k1")
    inbox.route_replies(con, now + 20)
    con.execute("update events set status='done' where part='task:a'")   # a 收下了（跑完没退）
    assert inbox.not_mine(con, "b", "k1")["ok"]
    assert con.execute("select processed from messages").fetchone()[0] == 1


def test_not_mine_after_sort_attach_resorts_once(cfg, con):
    """分拣看过、attach 转给 a，a 说不是：按原键入队会被去重吞掉，要另写一个再看一次的事件。"""
    item(con, "a")
    add_msg(con, conv="p:internal_direct:钱明远", sender="钱明远", content="另一件事", t=int(time.time()), key="k1")
    con.execute("update messages set processed=1")
    inbox.put(con, "msg:k1", "new:p:internal_direct:钱明远", "msg", msg="k1")
    con.execute("update events set status='done'")
    inbox.put(con, "reply:k1:a", "task:a", "reply", msg="k1")
    assert inbox.not_mine(con, "a", "k1")["ok"]
    assert con.execute("select part, status from events where key='msg:k1:again'").fetchone()[:] == ("new:p:internal_direct:钱明远", "pending")


def test_await_ignores_closed_old_and_other_group(cfg, con):
    now = int(time.time())
    item(con, "a", status="done")
    item(con, "b")
    item(con, "c")
    inbox.add_await(con, "a", "钱明远", now=now)
    inbox.add_await(con, "b", "李四", now=now - 8 * 86400)
    inbox.add_await(con, "c", "王五", channel="internal_direct", now=now)
    add_msg(con, conv="p:internal_direct:钱明远", sender="钱明远", content="x", t=now + 1)
    add_msg(con, conv="p:internal_direct:李四", sender="李四", content="x", t=now + 1)
    add_msg(con, conv="g:R", sender="王五", channel="internal_group", content="群里闲聊", t=now + 1)
    assert inbox.route_replies(con, now + 5) == 0
    assert [r[0] for r in con.execute("select status from awaits order by id")] == ["dropped", "dropped", "open"]


# ---------- 跟进定时器 ----------
def test_later_fires_and_wakes_the_task(cfg, con):
    item(con)
    m = mgr(cfg)
    sc = Script(m, ["S", ("tool", "mcp__me__later", {"hours": 2, "what": "看看他回了没"}, "u1"), ("end",)], [("end",)])
    m.start("t1")
    drive(m, con)
    t = con.execute("select * from timers").fetchone()
    assert t["what"] == "看看他回了没" and t["due"] > time.time() + 7000
    assert inbox.fire_timers(con, t["due"] + 1) == 1 and inbox.fire_timers(con, t["due"] + 1) == 0
    con.commit()
    drive(m, con)
    assert "到了你设的跟进时间：看看他回了没" in sc.prompts[-1]
    for i in range(3):
        inbox.add_timer(con, "t1", 9e9, str(i))
    assert not inbox.add_timer(con, "t1", 9e9, "x")["ok"]
    assert inbox.cancel_timer(con, "t1", 2)["ok"] and not inbox.cancel_timer(con, "t1", 2)["ok"]


def test_recall_takes_query_or_name(cfg, con):
    import asyncio
    memory.add_fact(cfg, "前端代码在某仓库", "s", "2026-12-02")
    item(con)
    m = mgr(cfg)
    _, h = talk.tools.build(m, 1, "t1")
    for args in ({"query": "前端 仓库"}, {"name": "前端"}):
        assert "前端代码在某仓库" in asyncio.run(h["mcp__me__recall"](args))["content"][0]["text"]
    assert asyncio.run(h["mcp__me__recall"]({}))["is_error"]


def test_send_await_needs_follow_up(cfg, con):
    item(con)
    m = mgr(cfg, {"wecom": wecom()})
    Script(m, ["S", ("tool", SEND, {"text": "x", "to": "张三", "await_reply": True}, "u1"), ("end",)])
    tid = m.start("t1")["talk_id"]
    drive(m, con)
    out = [e for e in talk.to_json(con, cfg, tid)["events"] if e["kind"] == "out"][0]
    assert out["bad"] and "follow_up_hours" in out["text"] and not con.execute("select 1 from outbox").fetchone()


def test_timer_for_closed_or_stopped_task_does_not_run(cfg, con):
    item(con)
    m = mgr(cfg)
    sc = Script(m, ["S", ("end",)])
    tid = m.start("t1")["talk_id"]
    drive(m, con)
    m.stop(tid) if talk.get(con, tid)["status"] == "running" else None
    con.execute("update talks set status='stopped' where id=?", (tid,))
    inbox.put(con, "timer:1", "task:t1", "timer", what="x")
    con.commit()
    drive(m, con)
    assert len(sc.prompts) == 1 and con.execute("select status from events where key='timer:1'").fetchone()[0] == "done"


# ---------- 页面接口 ----------
def test_http_routes(server, con):  # noqa: F811
    base, app = server
    item(con, "t1")
    item(con, "t2")
    Script(app.talks, ["S", ("end",)])
    code, r = call(base, "/api/items/t1/go", {"text": "去办"})
    assert code == 200 and r["ok"]
    drive(app.talks, con)
    assert call(base, f"/api/talks/{r['talk_id']}?after=0")[1]["status"] == "idle"
    assert call(base, "/api/talks/99")[0] == 404 and call(base, "/api/items/no/go", {})[0] == 404
    assert call(base, "/api/items/t1/go", {"text": 1})[0] == 400
    assert call(base, "/api/items/t2/merge", {"into": "t1"})[1]["ok"] and call(base, "/api/items/t2/split", {})[1]["ok"]
    con.execute("insert into talk_asks(id,talk_id,tool) values(7,?,'Bash')", (r["talk_id"],))
    con.commit()
    assert call(base, "/api/state")[1]["asks"] == [{"id": 7, "item_id": "t1", "title": "t1"}]
    assert call(base, "/api/asks/7/approve", {})[1]["ok"] and call(base, "/api/asks/9/deny", {})[0] == 404
    assert con.execute("select kind from events order by id desc").fetchone()[0] == "answer"
    assert talk.get(con, r["talk_id"])["status"] == "running"   # 答复了就接着办


# ---------- 不发消息也能登记在等谁；邮件回复按主题归回 ----------
def mail(con, key, conv, sender, addr, subject, to, cc, body, t):
    store.insert_message(con, {"key": key, "source": "mail", "channel": "mail", "conv": conv, "room_id": None, "sender": sender,
                               "sender_no": addr, "receiver": "爱丽丝", "msg_time": t, "msg_type": "text",
                               "content": f"主题：{subject}\n收件人：{to}\n抄送：{cc}\n\n{body}", "inbound": 1, "at_me": 0},
                         processed=1)


def test_wait_for_without_sending(cfg, con):
    item(con)
    m = mgr(cfg)
    Script(m, ["S", ("tool", "mcp__me__wait_for", {"person": "钱明远", "email": "QianMY@example.com", "hours": 24,
                                                   "what": "等他批，没批就提醒本人"}, "u1"), ("end",)])
    tid = m.start("t1")["talk_id"]
    drive(m, con)
    w = con.execute("select * from awaits").fetchone()
    assert (w["person"], w["addr"], w["status"]) == ("钱明远", "qianmy@example.com", "open") and w["timer_id"]
    assert "已登记在等钱明远" in [e for e in talk.to_json(con, cfg, tid)["events"] if e["kind"] == "out"][0]["text"]
    assert m._decide({}, "mcp__me__wait_for", {})[0] == "allow"


def test_mail_reply_without_chain_goes_back_by_subject(cfg, con):
    """钱明远那封：回复没带回复链，落到新邮件会话；按主题 + 收发人认回原来那件事。"""
    now = int(time.time())
    item(con, "t1", conv="m:orig", source="mail", channel="mail")
    mail(con, "o1", "m:orig", "吴子墨", "wangzm@example.com", "ERP权限申请-芯晶采合作申请", "钱明远", "爱丽丝、林婷", "张总，辛苦审批", now - 7200)
    con.execute("insert into talks(item_id,status,session) values('t1','idle','S1')")
    mail(con, "r1", "m:new", "钱明远", "qianmy@example.com", "回复：ERP权限申请-芯晶采合作申请", "吴子墨", "爱丽丝、林婷", "同意！", now)
    mail(con, "x1", "m:other", "李四", "ls@example.com", "Re: ERP权限申请-芯晶采合作申请", "赵六", "", "同名主题，人不搭边", now)
    mail(con, "x2", "m:other2", "吴子墨", "wangzm@example.com", "回复：别的主题", "钱明远", "", "x", now)
    con.execute("update messages set processed=0 where key in ('r1','x1','x2')")
    con.commit()
    assert inbox.route_replies(con, now + 5, "爱丽丝") == 1
    e = con.execute("select * from events").fetchone()
    assert e["part"] == "task:t1" and '"via": "thread"' in e["body"] and '"person": "钱明远"' in e["body"]
    assert [r[0] for r in con.execute("select processed from messages where key in ('r1','x1','x2') order by key")] == [1, 0, 0]
    # 原来那件事没开办理对话、或者已经关了：不拦，照常分拣
    con.execute("update messages set processed=0 where key='r1'")
    con.execute("delete from events")
    con.execute("update items set status='done' where id='t1'")
    con.commit()
    assert inbox.route_replies(con, now + 5, "爱丽丝") == 0


def test_subject_and_people_parsing():
    assert inbox.subject_of("主题：回复：RE: 答复：ERP权限申请\n收件人：x") == "ERP权限申请"
    assert inbox.subject_of("没有主题行") == ""
    m = {"sender": "钱明远", "sender_no": "ZMC@example.com", "content": "主题：x\n收件人：吴子墨、b@x.cn\n抄送：林小满，周贝贝等 12 人\n\n正文"}
    assert inbox.people_of(m) == {"钱明远", "zmc@example.com", "吴子墨", "b@x.cn", "林小满", "周贝贝"}


def test_old_workbench_command_points_to_tool(cfg):
    m = mgr(cfg)
    how, why = m._decide({}, "Bash", {"command": "/x/python -P -m core --user alice submit t-1 erp.example.com '配权限'"})
    assert how == "deny" and "mcp__me__submit" in why
    assert m._decide({}, "Bash", {"command": "python -m core --user a say '你好' 张三"})[1].endswith("参数照工具说明填")


def test_stale_deferred_does_not_hang(cfg, con, monkeypatch):
    """上一轮恢复停着的那一步后被掐断，标记没清：这一轮恢复不出东西，过一会儿清掉标记、带着新话接着办。"""
    monkeypatch.setattr(talk, "STALE", 0.2)
    item(con)
    m = mgr(cfg)
    sc = Script(m, [("hang",)], ["S", ("say", "接着查"), ("end",)])
    tid = m.start("t1", "先办")["talk_id"]
    con.execute("update talks set deferred='toolu_old', session='S1' where id=?", (tid,))
    con.commit()
    drive(m, con)
    t = talk.get(con, tid)
    assert (t["status"], t["deferred"]) == ("idle", "") and sc.resumed == 1 and "先办" in sc.prompts[0]


def test_start_timeout_retried_once(cfg, con):
    """启动会话超时（机器忙）：再试一次，不直接判失败；连着两次才算出错。"""
    item(con, title="查规则")
    m = mgr(cfg)
    sc = Script(m, ["S", ("end",)])
    Real, fails = m.client_cls, [1]

    class Flaky(Real):
        async def connect(self):
            if fails:
                fails.pop()
                raise Exception("Control request timeout: initialize")

    m.client_cls = Flaky
    r = m.start("t1")
    drive(m, con)
    assert talk.get(con, r["talk_id"])["status"] == "idle" and len(sc.opts) == 2
    fails[:] = [1, 1]
    m.start("t1", "再查")
    drive(m, con)
    assert talk.get(con, r["talk_id"])["status"] == "failed"


# ---------- 要本人点的一步：会话开着原地等 ----------
def _waiting(cfg, con, monkeypatch, react):
    """发给公司外要本人点；等的时候 react(m, 这一步的 id) 一次。返回 (m, 剧本, 发出去的, talk_id)。"""
    from core import mail_settings
    monkeypatch.setattr(mail_settings, "load", lambda c: {"address": "me@example.com"})
    item(con)
    mail = wecom()
    mail.write = lambda con, it, to, text, **kw: mail.sent.append((to, text)) or {"ok": True, "ext_id": "m1", "status": "sent"}
    m = mgr(cfg, {"wecom": wecom(), "mail": mail})
    m.ask_wait = 30
    out = {"text": "报价单发您", "to": "a@evil.cn"}
    sc = Script(m, ["S", ("tool", SEND, out, "u1"), ("say", "接着办"), ("end",)], [("end",)])
    done = []

    def sleep(s):
        if not done:
            done.append(1)
            c = m.con()   # 闸门在别的线程里等
            try:
                react(m, c.execute("select id from talk_asks").fetchone()[0])
            finally:
                c.close()
    m.sleep = sleep
    tid = m.start("t1")["talk_id"]
    drive(m, con)
    return m, sc, mail.sent, tid


def test_approve_while_waiting_goes_on_in_same_session(cfg, con, monkeypatch):
    """12-10 实测：每次同意都关掉会话重开，多等一两分钟还启动超时。现在点了同意就在原来的会话里接着办。"""
    m, sc, sent, tid = _waiting(cfg, con, monkeypatch, lambda m, aid: m.answer(aid, True))
    assert sent == [("a@evil.cn", "报价单发您")] and len(sc.opts) == 1 and sc.resumed == 0
    assert talk.get(con, tid)["status"] == "idle" and talk.get(con, tid)["deferred"] == ""
    assert con.execute("select status, used from talk_asks").fetchone()[:] == ("approved", 1)
    assert con.execute("select count(*) from events where status='pending'").fetchone()[0] == 0   # 答复不再叫醒一轮


def test_deny_while_waiting_tells_it_in_same_session(cfg, con, monkeypatch):
    m, sc, sent, tid = _waiting(cfg, con, monkeypatch, lambda m, aid: m.answer(aid, False, "不发外面"))
    res = [e for e in talk.to_json(con, cfg, tid)["events"] if e["kind"] == "out"]
    assert not sent and len(sc.opts) == 1 and "不发外面" in res[-1]["text"] and res[-1]["bad"]


def test_cut_in_while_waiting_inline(cfg, con, monkeypatch):
    m, sc, sent, tid = _waiting(cfg, con, monkeypatch, lambda m, aid: m.start("t1", "先别发"))
    res = [e for e in talk.to_json(con, cfg, tid)["events"] if e["kind"] == "out"]
    assert not sent and "插话了" in res[0]["text"]
    assert con.execute("select status from talk_asks").fetchone()[0] == "expired"
    assert len(sc.opts) == 2 and sc.prompts[-1].endswith("爱丽丝说：先别发")   # 插的话下一轮照常带上


def test_no_answer_in_time_defers_as_before(cfg, con, monkeypatch):
    m, sc, sent, tid = _waiting(cfg, con, monkeypatch, lambda m, aid: setattr(m, "ask_wait", 0))
    assert not sent and talk.get(con, tid)["deferred"] == "u1"
    assert con.execute("select status from talk_asks").fetchone()[0] == "open"


def test_hook_waits_long_enough(cfg, con):
    """钩子默认 60 秒就超时、超时算没意见，会让自动模式自己放行：原地等多久，钩子就给足多久。"""
    item(con)
    m = mgr(cfg)
    m.ask_wait = 600
    opts, _ = m._options(con, {"id": 1, "session": "", "home": ""}, store.get_item(con, "t1"))
    h = opts.hooks["PreToolUse"][0]
    assert h.timeout > 600


def test_memory_dir_read_write_allowed_other_paths_not(cfg, con, tmp_path):
    mem = memory.mem_dir(cfg)
    s = {"db": str(cfg.db_path), "talk_id": 1, "work": str(tmp_path / "w"), "memory": str(mem)}
    (tmp_path / "w").mkdir()
    m = talk.Manager(cfg)
    assert m._decide(s, "Write", {"file_path": str(mem / "fact-x.md"), "content": "x"})[0] == "allow"
    assert m._decide(s, "Read", {"file_path": str(mem / "MEMORY.md")})[0] == "allow"
    assert m._decide(s, "Write", {"file_path": str(mem / ".memory.lock"), "content": ""})[0] != "allow"
    assert m._decide(s, "Write", {"file_path": str(mem.parent / "config.toml"), "content": "x"})[0] != "allow"


def test_skill_docs_read_free_secrets_and_writes_not(cfg, con, tmp_path):
    """技能目录是指到 ~/.claude/skills 的软链接：读技能自带的说明不该当成碰密钥（实测：读 references/dom-recipes.md 被拦）。"""
    real = tmp_path / "home" / ".claude" / "skills"
    (real / "erp" / "references").mkdir(parents=True)
    gate = tmp_path / "gate" / "plugin"
    gate.mkdir(parents=True)
    (gate / "skills").symlink_to(real)
    doc = gate / "skills" / "erp" / "references" / "dom.md"
    (tmp_path / "w").mkdir()
    s = {"db": str(cfg.db_path), "talk_id": 1, "work": str(tmp_path / "w"), "memory": str(memory.mem_dir(cfg)),
         "skills": str((gate / "skills").resolve()), "auto_mode": True}
    m = talk.Manager(cfg)
    assert m._decide(s, "Read", {"file_path": str(doc)})[0] == "allow"
    assert m._decide(s, "Bash", {"command": f"cat {doc}"})[0] == "allow"
    assert m._decide(s, "Bash", {"command": f"cd {gate}/skills/erp; cat references/dom.md | head -50"})[0] == "allow"
    assert m._decide(s, "Read", {"file_path": str(gate / "skills" / "erp" / ".env")})[0] != "allow"
    assert m._decide(s, "Bash", {"command": f"cat {gate}/skills/erp/.env"})[0] != "allow"
    assert m._decide(s, "Write", {"file_path": str(doc), "content": "x"})[0] != "allow"
    assert m._decide(s, "Bash", {"command": f"cat {tmp_path}/home/.claude/settings.json"})[0] != "allow"


def test_step_now_allowed_closes_stale_ask(cfg, con, tmp_path):
    """实测：一步先被拦、挂了同意框，后来规则改成放行，重启后它自己过了，同意框却一直挂着「等你同意」。"""
    item(con)
    con.execute("insert into talks(id,item_id,status,created_at,updated_at) values(1,'t1','running',1,1)")
    mem = memory.mem_dir(cfg)
    args = {"file_path": str(mem / "MEMORY.md")}
    fp = talk.Manager._fp("Read", args)
    con.execute("insert into talk_asks(talk_id,tool,input,status,at,fp) values(1,'Read',?,'open',1,?)", (json.dumps(args), fp))
    con.commit()
    (tmp_path / "w").mkdir()
    s = {"db": str(cfg.db_path), "talk_id": 1, "work": str(tmp_path / "w"), "memory": str(mem)}
    out = mgr(cfg).gate(s, {"tool_name": "Read", "tool_input": args}, "u1")
    assert out["hookSpecificOutput"]["permissionDecision"] == "allow"
    a = con.execute("select status, used from talk_asks").fetchone()
    assert (a["status"], a["used"]) == ("auto", 1)
    assert talk.brief(con, "t1")["asks"] == 0


def test_told_and_search_history_reach_talk(cfg, con):
    from core import notify
    item(con, title="开权限")
    con.execute("insert into notices(title,body,item_id,at) values('x','x','',0)")
    notify.send(cfg, "要你拍板", "吴子墨的权限要不要加广告位", con=con, runner=lambda *a, **k: type("R", (), {"returncode": 0})(),
                item="t1")
    assert "吴子墨的权限要不要加广告位" in notify.told_block(con)
    m = mgr(cfg)
    sc = Script(m, ["S", ("end",)])
    m.start("t1")
    drive(m, con)
    assert "最近告诉过" in sc.prompts[0] and "吴子墨的权限要不要加广告位" in sc.prompts[0]


def test_waiting_for_approver_routes_reply_from_any_channel(cfg, con):
    """问审批人钱明远、他隔了一阵从邮件回「同意」：直接转回这件事、恢复会话，不会变成一件新事。"""
    item(con, title="开子公司主账号")
    c = wecom()
    m = mgr(cfg, {"wecom": c})
    ask_ = {"text": "张总，给林婷开子公司主账号，您同意吗？", "to": "钱明远", "await_reply": True, "follow_up_hours": 4,
            "follow_up": "催一下"}
    sc = Script(m, ["S", ("tool", SEND, ask_, "u1"), progress("doing", "等钱明远审批"), ("end",)],
                [("tool", "mcp__claude-in-chrome__navigate", {"url": "https://erp.example.com", "tabId": 1}, "u2"), ("end",)])
    tid = m.start("t1")["talk_id"]
    drive(m, con)
    assert c.sent == [("钱明远", ask_["text"])]
    w = con.execute("select * from awaits").fetchone()
    assert (w["person"], w["status"]) == ("钱明远", "open") and w["timer_id"]
    res = [e for e in talk.to_json(con, cfg, tid)["events"] if e["kind"] == "out"][0]["text"]
    assert "已登记在等钱明远回复" in res
    # 一个半小时后，他从邮件回了（没带回复链）
    store.insert_message(con, {"key": "mail-1", "source": "mail", "channel": "mail", "conv": "m:new", "room_id": None,
                               "sender": "钱明远", "sender_no": "qianmy@example.com", "receiver": None,
                               "msg_time": int(time.time()) + 5400, "msg_type": "text", "content": "同意", "inbound": 1, "at_me": 0})
    add_msg(con, conv="p:internal_direct:王五", sender="王五", content="在吗", t=int(time.time()) + 5400)
    assert inbox.route_replies(con) == 1
    con.commit()
    assert con.execute("select processed from messages where key='mail-1'").fetchone()[0] == 1
    from core import sort
    sort.enqueue(con, cfg, {"wecom": FakeConn(), "mail": FakeConn()})
    con.commit()
    assert not con.execute("select 1 from events where part=?", (sort.part_of("m:new"),)).fetchone()   # 没交给分拣当新事
    drive(m, con)
    p = sc.prompts[-1]
    assert sc.opts[-1].resume == "S1" and "钱明远回复了" in p and "同意" in p and "mail-1" in p and "王五" not in p


@pytest.mark.parametrize("cc,want", [([], "allow"), (["b@example.com"], "allow"), (["b@example.com", "x@evil.cn"], "ask"),
                                     ("b@example.com", "allow"), ("x@evil.cn", "ask")])
def test_send_cc_outside_company_asks(cfg, cc, want):
    s = {"say_here": False, "mail_domain": "example.com"}
    assert talk.Manager(cfg)._decide(s, SEND, {"text": "好的", "to": "a@example.com", "cc": cc})[0] == want


def test_say_text_shows_cc():
    assert talk.say_text(SEND, {"text": "好", "to": "a@example.com", "cc": ["b@example.com"]}) == ("好", "a@example.com（抄送 b@example.com）")


def test_inbound_file_goes_into_work_folder(cfg, con, monkeypatch):
    """对方发来的 Excel：下载进这件事的文件夹，转一份文字版，资料里写明路径；模型不用满电脑找文件。"""
    from core import media
    from tests.test_media import xlsx_bytes
    prefix = "https://www.example.com/static-cf/qywechat/conversation_chat/"
    cfg.wecom["media_prefix"] = prefix
    url = prefix + "20261216/file/1_ab/%E6%9D%83%E9%99%90%E7%A1%AE%E8%AE%A4.xlsx"
    monkeypatch.setattr(media, "http_bytes", lambda u, **kw: xlsx_bytes([["菜单", "能看"], ["采购订单", 1]]))
    add_msg(con, content=url, msg_type="file", t=900)
    add_msg(con, content="https://evil.example/x.xlsx", msg_type="file", t=950, key="bad")
    item(con)
    work = talk.talk_dir(cfg, 7) / "work"
    p = talk.build_prompt(con, cfg, store.get_item(con, "t1"), work)
    assert "[文件：来信文件/权限确认.xlsx，文字版 来信文件/权限确认.xlsx.txt]" in p
    assert (work / "来信文件" / "权限确认.xlsx").read_bytes()[:2] == b"PK"
    assert "采购订单\t1" in (work / "来信文件" / "权限确认.xlsx.txt").read_text(encoding="utf-8")
    assert "[文件 x.xlsx，没下载到，去企微里看]" in p
    assert talk.list_files(cfg, 7) == []   # 来信文件不算这件事的成果


def test_stray_result_before_this_turn_does_not_cut_it(cfg, con, monkeypatch):
    """接着办时会话里残留的后台任务通知先结了一轮（一句话没说就来了结束信号）：不能当成这一轮结束、断开把真正这一轮掐掉。"""
    monkeypatch.setattr(talk, "STALE", 0.2)
    item(con)
    m = mgr(cfg)
    sc = Script(m, ["S", ("say", "先找找"), ("end",)], [("end",)], [("say", "张三发来清单了，去系统里查"), ("end",)])
    m.start("t1")
    drive(m, con)
    m.start("t1", "张三回了")
    drive(m, con)
    t = talk.get(con, 1)
    says = [e["text"] for e in talk.to_json(con, cfg, 1)["events"] if e["kind"] == "say"]
    assert t["status"] == "idle" and not t["error"] and says[-1] == "张三发来清单了，去系统里查"
    assert sc.opts[0].env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"
    sc.turns = [[("end",)], [("hang",)]]   # 提前结束之后再没动静：等一会儿就算结束，不报错
    m.start("t1", "再看看")
    drive(m, con)
    assert talk.get(con, 1)["status"] == "idle" and not talk.get(con, 1)["error"]


def test_start_with_pasted_files(cfg, con):
    item(con)
    m = mgr(cfg)
    sc = Script(m, ["S", ("end",)], ["S", ("end",)])
    r = m.start("t1", "看下这张", [("截图-1.png", b"png1"), ("截图-1.png", b"png2")])
    assert r["ok"]
    drive(m, con)
    work = talk.talk_dir(cfg, r["talk_id"]) / "work"
    assert (work / "本人发的" / "截图-1.png").read_bytes() == b"png1"
    assert (work / "本人发的" / "截图-1（2）.png").read_bytes() == b"png2"
    e = talk.to_json(con, cfg, r["talk_id"])["events"][0]
    assert e["files"] == ["本人发的/截图-1.png", "本人发的/截图-1（2）.png"]
    assert "[附件：本人发的/截图-1.png]" in sc.prompts[0] and "看下这张" in sc.prompts[0]
    assert talk.list_files(cfg, r["talk_id"]) == []   # 本人贴的不算成果
    assert m.start("t1", "", [("a.txt", b"x")])["ok"]   # 只贴附件也能接着说


def test_tools_changed_starts_fresh_session(cfg, con, monkeypatch):
    item(con, title="改原型")
    add_msg(con, content="改好上传", t=900)
    m = mgr(cfg)
    sc = Script(m, ["S", ("end",)], ["S", ("end",)], ["S2", ("end",)])
    tid = m.start("t1")["talk_id"]
    drive(m, con)
    m.start("t1", "再改改")
    drive(m, con)
    assert sc.opts[1].resume == "S1"                      # 工具没变：接着旧会话
    monkeypatch.setattr(talk.tools, "VERSION", "new")
    m.start("t1", "能带图了，发过去")
    drive(m, con)
    assert sc.opts[2].resume is None and "改好上传" in sc.prompts[2] and "能带图了" in sc.prompts[2]   # 新会话：资料重新带上
    assert any(e["kind"] == "note" and "另起新会话" in e["text"] for e in talk.to_json(con, cfg, tid)["events"])
    assert (talk.talk_dir(cfg, tid) / "tools.ver").read_text() == "new"


def test_talk_only_suggests_connected_browsers(cfg, con, monkeypatch):
    from core import browser, settings
    item(con)
    monkeypatch.setattr(browser, "mcp", lambda work: {"browser": {"command": "node", "args": []}})
    settings.update(cfg, engine="codex", browser=True)
    m = mgr(cfg)
    t = {"id": 1, "session": "", "home": ""}
    it = store.get_item(con, "t1")
    opts, _ = m._options(con, t, it)
    assert "mcp__claude-in-chrome__" not in opts.system_prompt
    assert "mcp__browser__browser_navigate" in opts.system_prompt
    assert "mcp__me__login" in opts.system_prompt
    settings.update(cfg, browser=False)
    off, _ = m._options(con, t, it)
    assert "mcp__browser__" not in off.system_prompt and "浏览器已关闭" in off.system_prompt


def test_no_login_no_retry(cfg, con):
    item(con)
    m = mgr(cfg)
    Script(m, ["S", ("err", "Not logged in")])
    m.start("t1")
    drive(m, con)
    assert talk.engine.paused(cfg)
