"""每夜整理记忆（core/dream.py）：版本、资料、闸门、调度。"""
import json
import time

from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, TextBlock, ToolUseBlock

from core import dream, memory, proposals, store, talk
from tests.helpers import add_card


def test_versions_diff_revert(cfg):
    m = memory.add_fact(cfg, "开权限走 ERP", "s", "2026-12-11")
    dream.ensure_repo(cfg)
    assert dream.snapshot(cfg, "没改") is None
    memory.add_fact(cfg, "钱明远是审批人", "s", "2026-12-11")
    rev = dream.snapshot(cfg, f"{dream.DREAM_PREFIX} 2026-12-11")
    vs = dream.versions(cfg)
    assert vs[0]["rev"] == rev and vs[0]["msg"].startswith(dream.DREAM_PREFIX)
    assert any(f["what"] == "新记" and f["title"] == "钱明远是审批人" for f in vs[0]["files"])
    assert dream.last_dream(cfg)["rev"] == rev
    assert "钱明远是审批人" in dream.diff(cfg, rev)
    assert dream.diff(cfg, "../x") is None
    assert dream.revert(cfg, rev) == {"ok": True}
    names = set(memory.load_all(cfg))
    assert m.name in names and len(names) == 1
    assert "钱明远" not in (cfg.memory_dir / "MEMORY.md").read_text()


def _talk(con, title="开权限"):
    con.execute("insert into items(id,kind,title,status) values('t1','todo',?,'open')", (title,))
    con.execute("insert into talks(id,item_id,status,created_at,updated_at) values(1,'t1','idle',?,?)", (time.time(), time.time()))
    for kind, body in [("user", {"text": "去办"}), ("tool", {"tool": "mcp__me__send", "what": "发给吴子墨"}),
                       ("out", {"text": "发出去了", "bad": False}), ("say", {"text": "办好了"})]:
        talk.add_event(con, 1, kind, **body)
    con.execute("insert into feedback(item_id,card,kind,outcome,reason,before,after,at) "
                "values('t1','grant','todo','rejected','发错人了','','',?)", (time.time(),))
    con.commit()


def test_prepare_writes_talks_and_feedback(cfg, con, tmp_path):
    _talk(con)
    has, prompt = dream.prepare(con, cfg, tmp_path, 0)
    assert has and "1 次办理" in prompt
    text = next((tmp_path / "办理记录").glob("1-*.md")).read_text()
    assert f"{cfg.me}：去办" in text and "调工具 mcp__me__send 发给吴子墨" in text and "分身：办好了" in text
    assert "发错人了" in (tmp_path / f"{cfg.me}的改动和驳回.md").read_text()
    assert dream.prepare(con, cfg, tmp_path / "x", time.time() + 99)[0] is False


def fake_client(script, seen, dreamer):
    class Client:
        def __init__(self, opts):
            self.opts = opts
            seen.append(opts)

        async def connect(self):
            pass

        async def query(self, prompt):
            seen.append(prompt)

        async def disconnect(self):
            pass

        async def receive_response(self):
            hook = self.opts.hooks["PreToolUse"][0].hooks[0]
            yield SystemMessage("init", {"session_id": "S"})
            for name, inp in script:
                d = await hook({"tool_name": name, "tool_input": inp}, "u", None)
                how = d["hookSpecificOutput"]["permissionDecision"]
                seen.append((name, how))
                yield AssistantMessage([ToolUseBlock("u", name, inp)], "m")
                if how == "allow" and name == "Write":
                    open(inp["file_path"], "w").write(inp["content"])
                if how == "allow" and name.startswith(dream.PREFIX):
                    await dreamer.tools[name](inp)
            yield AssistantMessage([TextBlock("合并了两条")], "m")
            yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                                session_id="S", result="ok")
    return Client


def test_run_end_to_end(cfg, con):
    _talk(con)
    add_card(cfg, "grant", "开权限")
    mem = memory.mem_dir(cfg)
    note = "---\nname: fact-x\ndescription: 权限配完通知申请人\nmetadata:\n  type: fact\n---\n申请人是提单的人\n"
    script = [("Write", {"file_path": str(mem / "fact-x.md"), "content": note}),
              ("Write", {"file_path": str(cfg.cards_dir / "grant.md"), "content": "x"}),
              ("Write", {"file_path": str(mem / ".git" / "config"), "content": "x"}),
              ("Bash", {"command": "ls"}),
              ("Read", {"file_path": str(cfg.cards_dir / "grant.md")}),
              (dream.PREFIX + "propose_rule", {"card": "grant", "rule": "配完通知申请人", "why": "被驳回过"})]
    seen, logs = [], []
    d = dream.Dreamer(cfg, log=logs.append)
    d.client_cls = fake_client(script, seen, d)
    now = time.time()
    rev = d.run(now)
    assert rev and dream.versions(cfg)[0]["msg"].startswith(dream.DREAM_PREFIX)
    assert ("Write", "allow") in seen and seen.count(("Write", "deny")) == 2 and ("Bash", "deny") in seen
    assert ("Read", "allow") in seen
    assert (mem / "fact-x.md").exists() and (cfg.cards_dir / "grant.md").read_text() != "x"
    assert [p["kind"] for p in proposals.list_open(con)] == ["rule"]
    assert store.meta_get(con, "dream:day") == time.strftime("%Y-%m-%d", time.localtime(now))
    assert not d.due(con, now) and any("改了" in x for x in logs)


def test_revoked_login_blocks_new_dreamer(cfg, con, monkeypatch):
    _talk(con)
    calls = []
    async def reject(*args):
        calls.append(1)
        raise RuntimeError("401 OAuth token revoked")
    monkeypatch.setattr(dream.Dreamer, "_once", reject)
    for n in range(2):
        dream.Dreamer(cfg).run(time.time() + n * 86400)
    assert calls == [1] and dream.engine.paused(cfg)


def test_due_and_manager_schedules(cfg, con):
    d = dream.Dreamer(cfg, log=lambda *a: None)
    night = time.mktime(time.strptime("2026-12-11 02:00", "%Y-%m-%d %H:%M"))
    assert not d.due(con, night)                    # 还没到点
    assert d.due(con, night + 2 * 3600)
    m = talk.Manager(cfg, {}, log=lambda *a: None, notify_fn=lambda *a, **k: False)
    m.dreamer = type("D", (), {"due": lambda self, con: True})()
    assert m.tick(spawn=False) == ["dream"]
    assert m.tick(spawn=False) == []               # 名额占着，不重复开


def test_nothing_today_skips_without_llm(cfg, con):
    d = dream.Dreamer(cfg, log=lambda *a: None, client_cls=lambda o: (_ for _ in ()).throw(AssertionError("不该调")))
    assert d.run() is None and store.meta_get(con, "dream:day")


def test_memory_page_shows_last_dream(cfg, con):
    from core import web
    memory.add_fact(cfg, "x", "s", "2026-12-11")
    dream.ensure_repo(cfg)
    memory.add_fact(cfg, "y", "s", "2026-12-11")
    dream.snapshot(cfg, f"{dream.DREAM_PREFIX} 2026-12-11")
    app = type("A", (), {"cfg": cfg, "conns": {}})()
    v = web.memory_view(con, app)
    assert v["dream"]["n"] == 1
    json.dumps(v, ensure_ascii=False)
