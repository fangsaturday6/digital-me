import json
import os
import time

import pytest

from core import actions, oslib, perms, store, talk, web
from tests.helpers import FakeConn, add_msg
from tests.test_web import call, server  # noqa: F401

@pytest.fixture(autouse=True)
def no_short_login(monkeypatch):
    """测试里不去查真的登录。"""
    from core import browser
    monkeypatch.setattr(browser, "_ready", {"at": time.time() + 1e6, "ok": False})


NOREP = {"needed": False, "draft": "", "ask": "", "card": "", "hint": ""}


def todo(title, msgs=(1,), same_as="", **kw):
    return {"title": title, "action": title + "的做法", "ask": "", "card": "", "hint": "改原型", "link": "",
            "same_as": same_as, "msgs": list(msgs), **kw}




class Grp(FakeConn):
    def only_at_me(self, channel):
        return channel.endswith("group")


def item(con, id, **kw):
    f = {"id": id, "kind": "todo", "source": "wecom", "conv": "p:internal_direct:张三", "channel": "internal_direct",
         "title": id, "place": "来自 张三 · 私聊", "status": "open", "created_at": 1, "last_msg_time": 1000, "msg_keys": "[]",
         "merged_into": "", "link": "", "action": "", **kw}
    con.execute(f"insert into items({','.join(f)}) values({','.join('?' * len(f))})", list(f.values()))
    con.commit()


# ---------- 一件事合成一条 ----------


def test_manual_merge_flattens_and_refuses(cfg, con):
    for i in ("a", "b", "c"):
        item(con, i)
    assert actions.merge(con, "a", "b")["ok"] and actions.merge(con, "b", "c")["ok"]
    assert {r["item_id"] for r in con.execute("select item_id from item_parts")} == {"c"}
    assert {r["id"] for r in con.execute("select id from items")} == {"c"}
    assert not actions.merge(con, "c", "c")["ok"] and not actions.merge(con, "c", "a")["ok"]
    assert not actions.merge(con, "x", "c")["ok"] and not actions.split(con, "c")["ok"]
    assert actions.split(con, "a")["ok"] and store.get_item(con, "a")["status"] == "open"
    assert {r["id"] for r in con.execute("select id from item_parts")} == {"b"}


# ---------- 群里只认 @本人 ----------


def test_quoted_at_me_does_not_count(cfg):
    from core.connectors.wecom import Wecom
    w = Wecom(cfg, http=lambda *a: "")
    rec = {"from": "李四", "to": "", "room_id": "R", "msg_time": 1, "msg_type": "text"}
    q = '这是一条引用/回复消息：\n"张三：\n@爱丽丝 看下"\n------\n'
    assert w.to_message(59, {**rec, "content": q + "好的"})["at_me"] == 0
    assert w.to_message(59, {**rec, "content": q + "@爱丽丝 你看"})["at_me"] == 1


# ---------- 闸门 ----------
def spec(tmp_path, **kw):
    w = tmp_path / "work"
    w.mkdir(exist_ok=True)
    rules = {"allow": [f"Bash({c}:*)" for c in perms.READ_ONLY] + ["Bash(ones detail *)"], "ask": [], "deny": [], "kinds": {}}
    return {"work": str(w), "rules": rules, "talk_id": 1, "wait": 5, **kw}


def decide(s, tool, inp):
    return perms.decide(s, tool, inp)[0]


@pytest.mark.parametrize("tool,inp,want", [
    ("Read", {"file_path": "a.txt"}, "allow"), ("Read", {"file_path": "/etc/passwd"}, "defer"), ("Read", {}, "defer"),
    ("Write", {"file_path": "sub/a.md"}, "allow"), ("Write", {"file_path": "../a"}, "defer"),
    ("Write", {"file_path": "r/.GIT/config"}, "ask"), ("Write", {"file_path": "out/x"}, "defer"),
    ("Glob", {"pattern": "**/*.py"}, "allow"), ("Glob", {"pattern": "/etc/*"}, "defer"), ("Glob", {"pattern": "../*"}, "defer"),
    ("Grep", {"pattern": "x"}, "allow"), ("Grep", {"pattern": "x", "path": "/"}, "ask"),
    ("Bash", {"command": "ones detail 7"}, "allow"), ("Bash", {"command": "ones message 7 hi"}, "defer"),
    ("Bash", {"command": "ones detail 7; rm x"}, "defer"), ("Bash", {"command": "x", "run_in_background": True}, "deny"),
    ("WebFetch", {"url": "https://a"}, "defer"), ("Task", {}, "allow"), ("Skill", {}, "allow"), ("CronCreate", {}, "deny"),
    ("mcp__x__y", {}, "deny")])
def test_hook_decide(tmp_path, tool, inp, want):
    s = spec(tmp_path)
    if not os.path.lexists(tmp_path / "work" / "out"):
        os.symlink("/tmp", tmp_path / "work" / "out")
    assert decide(s, tool, inp) == want


def test_chrome_tools_need_the_server(tmp_path):
    s = spec(tmp_path, servers=["claude-in-chrome"])
    assert decide(s, "mcp__claude-in-chrome__read_page", {}) == "allow"
    assert decide(spec(tmp_path), "mcp__claude-in-chrome__read_page", {}) == "deny"


def test_memory_and_proposal_sources(server, con, cfg):  # noqa: F811
    from core import memory, proposals
    base, app = server
    add_msg(con, content="加厂牌要找刘维", t=1000)
    pid = proposals.add(con, "fact", "", "x", {"fact": "x", "source": "wecom p:internal_direct:张三", "t": 2000}, key="x")
    con.commit()
    p = call(base, "/api/proposals")[1]["proposals"][0]
    assert "张三 · 私聊" in p["source_label"] and p["has_msgs"]
    assert call(base, f"/api/proposals/{pid}/msgs")[1]["msgs"][0]["text"] == "加厂牌要找刘维"
    m = memory.add_fact(cfg, "加厂牌找刘维", f"proposal {pid}", "2026-12-02")
    f = call(base, "/api/memory")[1]["facts"][0]
    assert "张三" in f["source_label"] and f["has_msgs"]
    assert call(base, f"/api/memory/{m.name}/msgs")[1]["msgs"]
    n = memory.add_fact(cfg, "别的", "本人记下", "2026-12-02")
    f = next(x for x in call(base, "/api/memory")[1]["facts"] if x["name"] == n.name)
    assert f["source_label"] == "本人记下" and not f["has_msgs"]
    c = memory.add_commitment(cfg, "张三", "交稿", "", "mine", "wecom x", "2026-12-02")
    assert call(base, f"/api/memory/{c.name}/drop", {})[1]["ok"]
    assert memory.load_all(cfg)[c.name].meta["status"] == "dropped"


# ---------- 同类只问一次 ----------
CH = "mcp__claude-in-chrome__"


def ask(cfg, con, s, tool, inp, ok=True):
    """跑一次闸门（Manager._ask）；要问就替本人答了再跑一次。返回 (放行?, 问了没有)。"""
    n = con.execute("select count(*) from talk_asks").fetchone()[0]
    if not con.execute("select 1 from talks where id=?", (s["talk_id"],)).fetchone():
        con.execute("insert into talks(id,item_id,status) values(?,'t1','running')", (s["talk_id"],))
        con.commit()
    m = talk.Manager(cfg, notify_fn=lambda *a, **k: False)
    got, _ = m._ask(s, tool, inp, "u1", "")
    if got is None:
        con.execute("update talk_asks set status=? where status='open'", ("approved" if ok else "denied",))
        con.commit()
        got, _ = m._ask(s, tool, inp, "u1", "")
    return got, con.execute("select count(*) from talk_asks").fetchone()[0] > n


def gspec(cfg, tmp_path, hint="开角色权限", **kw):
    return spec(tmp_path, db=str(cfg.db_path), kind="hint:" + hint, kind_label=hint, servers=["claude-in-chrome"], **kw)


def test_same_kind_asked_once(cfg, con, tmp_path):
    s = gspec(cfg, tmp_path)
    nav, click = {"url": "https://erp.example.com/home", "tabId": 1}, {"action": "left_click", "tabId": 1}
    assert ask(cfg, con, s, CH + "navigate", nav) == (True, True)
    assert ask(cfg, con, s, CH + "computer", click) == (True, False)
    push = {"command": "git push origin a"}
    assert ask(cfg, con, s, "Bash", push) == (True, True)
    assert ask(cfg, con, {**s, "talk_id": 2}, "Bash", {"command": "git push origin b"}) == (True, False)   # 同类别的办理也不再问
    other = gspec(cfg, tmp_path, "改原型")
    assert ask(cfg, con, other, "Bash", push, ok=False) == (False, True)
    assert ask(cfg, con, other, "Bash", push, ok=False) == (False, True)   # 不同意不记
    assert ask(cfg, con, s, CH + "navigate", {"url": "https://evil.cn", "tabId": 1}, ok=False) == (False, True)
    g = perms.all_json(cfg)
    assert {x["act"] for x in g} == {"Browser(site:erp.example.com)", "Bash(git push:*)"}
    assert perms.drop(cfg, next(x["id"] for x in g if x["act"].startswith("Bash")))["ok"]
    assert ask(cfg, con, s, "Bash", push) == (True, True)


@pytest.mark.parametrize("tool,inp", [
    ("Bash", {"command": "py -m core --user a say t1 好的"}), ("mcp__me__send", {"text": "好的", "to": "a@evil.cn"}),
    ("mcp__me__remember", {"type": "fact", "text": "x"}),
    ("Bash", {"command": "cat ~/.ssh/id_rsa"}), ("Bash", {"command": "cat ../gate/mcp.json"}), ("Read", {"file_path": "~/.config/was/env"}),
    ("Grep", {"pattern": "x", "path": "~"}), ("Write", {"file_path": "~/.zshrc"}), ("Write", {"file_path": "r/.git/config"}),
    ("mcp__achat__send_message", {}), (CH + "file_upload", {"tabId": 1}), (CH + "computer", {"action": "left_click", "tabId": 9})])
def test_never_remembered(cfg, con, tmp_path, tool, inp):
    s = gspec(cfg, tmp_path)
    assert ask(cfg, con, s, tool, inp) == (True, True) and ask(cfg, con, s, tool, inp) == (True, True)
    assert perms.all_json(cfg) == []


def test_dedicated_window_rules(cfg, con, tmp_path):
    s = gspec(cfg, tmp_path)
    p = "mcp__browser__browser_"
    s["servers"].append("browser")
    assert decide(s, p + "snapshot", {}) == "allow" and decide(s, p + "run_code_unsafe", {}) == "deny"
    assert decide(s, p + "snapshot", {"filename": "/x"}) == "defer" == decide(s, p + "click", {})
    assert ask(cfg, con, s, p + "navigate", {"url": "https://erp.example.com"}) == (True, True)
    assert ask(cfg, con, s, p + "click", {"target": "e1"}) == (True, False)
    assert ask(cfg, con, s, p + "file_upload", {"paths": []}) == (True, True)
    assert ask(cfg, con, s, p + "tabs", {"action": "new", "url": "https://erp.example.com/home"}) == (True, False)
    assert decide(s, p + "tabs", {"action": "new"}) == "allow" and decide(s, p + "tabs", {"action": "close"}) == "defer"
    perms.forget_tab(s)
    assert ask(cfg, con, s, p + "click", {"target": "e1"}) == (True, True)


def test_dedicated_window_starts_once():
    from core import browser
    st, opened = [False], []
    assert browser.ensure(lambda *a, **k: (opened.append(1), st.__setitem__(0, True)), lambda: st[0], lambda _: 0)
    assert browser.ensure(None, lambda: True) and len(opened) == 1


def test_bash_kinds(tmp_path):
    k = lambda c: perms.action(spec(tmp_path), "Bash", {"command": c})[0]  # noqa: E731
    assert k("git push origin a") == k("git push origin b") == "Bash(git push:*)"
    for c in ("git push --force origin a", "git push -f", "git push origin a; rm x", "git -c x=y push"):
        assert k(c) == f"Bash({c})"
    spec(tmp_path)
    f = tmp_path / "work" / "a.py"
    f.write_text("1")
    a = k("python3 a.py")
    f.write_text("2")
    assert a == a and a != k("python3 a.py")


def test_mcp_and_skills_without_personal_hooks(cfg, tmp_path):
    (tmp_path / ".claude" / "skills").mkdir(parents=True)
    (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"digital-buyer": {}, "pencil": {"command": "x"}}}))
    assert list(talk.mcp_servers(cfg, tmp_path)) == ["pencil"]
    assert (talk.skill_plugin(tmp_path / "g", tmp_path) / "skills").is_symlink()


def test_grants_routes(server, cfg):  # noqa: F811
    base, _ = server
    perms.remember(cfg, "hint:x", "x", "Read(//**)", "看本机文件")
    g = call(base, "/api/grants")[1]["grants"]
    assert g[0]["label"] == "看本机文件" and call(base, f"/api/grants/{g[0]['id']}/drop", {})[1]["ok"]
    assert call(base, f"/api/grants/{g[0]['id']}/drop", {})[0] == 404


def test_memory_search_route(server, con, cfg):  # noqa: F811
    from core import memory
    from urllib.parse import quote
    base, _ = server
    f = memory.add_fact(cfg, "前端代码在某仓库", "s", "2026-12-02")
    assert call(base, "/api/memory/search?q=" + quote("前端仓库"))[1]["found"][0]["name"] == f.name
    assert call(base, "/api/memory/search?q=" + f.name)[1]["found"][0]["text"] == "前端代码在某仓库"
    assert call(base, "/api/memory/search?q=zzzz")[1]["found"] == []


def test_talk_done_does_not_override_mine(cfg, con):
    item(con, "t1")
    m = talk.Manager(cfg)
    con.execute("insert into talks(id,item_id,status) values(7,'t1','stopped')")
    con.commit()
    m.progress(7, "done", "办好了")
    m._finish(con, 7, "")   # 本人叫停了
    assert store.get_item(con, "t1")["status"] == "open"
    con.execute("update talks set status='running' where id=7")
    con.execute("update items set status='dropped' where id='t1'")
    con.commit()
    m.progress(7, "done", "办好了")
    m._finish(con, 7, "")
    assert store.get_item(con, "t1")["status"] == "dropped" and not m.outcomes


def test_reopen_drops_adopted_feedback(cfg, con):
    item(con, "t1", card="x")
    for _ in range(2):
        assert actions.finish(con, {}, "t1", "done")["ok"] and actions.reopen(con, "t1")["ok"]
    assert con.execute("select count(*) from feedback").fetchone()[0] == 0
    item(con, "m-x")
    con.execute("update items set status='done' where id='m-x'")
    con.commit()
    assert not actions.reopen(con, "m-x")["ok"]


def test_page_switches_open_done_and_dropped(server):  # noqa: F811
    html = call(server[0], "/")[1]
    for box in ("open", "done", "dropped"):
        assert f'id="box-{box}"' in html and f'data-box="{box}"' in html


# ---------- 同一个人在别的会话里说的同一件事 ----------
# ---------- 在等谁批：看人，不看渠道 ----------


def test_open_file_stays_inside_and_never_runs(server, con, cfg, monkeypatch):  # noqa: F811
    base, app = server
    work = talk.talk_dir(app.cfg, 1) / "work"
    (work / "发客户").mkdir(parents=True)
    for n in ("发客户/清单.html", "a.command", "b.zip"):
        (work / n).write_text("x")
    (work.parent / "secret.txt").write_text("x")
    (work / "link.txt").symlink_to(work.parent / "secret.txt")
    ran = []
    monkeypatch.setattr(oslib.subprocess, "run", lambda cmd, **k: ran.append(cmd))
    for n, direct in (("发客户/清单.html", True), ("a.command", False), ("b.zip", False), ("发客户", False)):
        assert call(base, "/api/talks/1/open", {"path": n})[1]["ok"]
        assert (ran[-1][1] != "-R") is direct and ran[-1][-1] == str((work / n).resolve())
    for n in ("../secret.txt", "link.txt", "/etc/hosts", "没有.txt", "a\0b"):
        assert call(base, "/api/talks/1/open", {"path": n})[0] == 404
    assert call(base, "/api/talks/1/open", {"path": 1})[0] == 400 and len(ran) == 4
