"""网页操作自动复用专用窗口。对话里的按钮只显示窗口，不恢复办理或重放操作。"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from core import browser, cdp, oslib, settings, talk
from tests.test_web import call, server  # noqa: F401


@pytest.mark.parametrize("reply", [
    "另外，你的 Chrome 暂时没连上，麻烦连一下插件。ERP 还没改。",
    "现在连不上你的 Chrome，先停下。",
    "仍等 Chrome 连上后开通。",
    "Chrome 仍未连上，权限还没开。",
    "专用窗口没连上，请检查浏览器。",
    "请在专用窗口里登录后告诉我。",
])
def test_last_browser_request(cfg, con, reply):
    tid = con.execute("insert into talks(item_id,status) values('t1','idle')").lastrowid
    talk.add_event(con, tid, "say", text=reply)
    assert talk.to_json(con, cfg, tid)["browser_prompt"]
    con.execute("update talks set status='running' where id=?", (tid,))
    assert not talk.to_json(con, cfg, tid)["browser_prompt"]
    con.execute("update talks set status='idle' where id=?", (tid,))
    settings.update(cfg, browser=False)
    assert not talk.to_json(con, cfg, tid)["browser_prompt"]
    settings.update(cfg, browser=True)
    for kind, text in [("out", reply), ("user", reply), ("say", "Chrome 已连上，已经办完了。"),
                       ("say", "ERP 没连上。正在用 Chrome 查。"), ("say", "这次可以用专用窗口吗？")]:
        talk.add_event(con, tid, kind, text=text)
        assert not talk.to_json(con, cfg, tid)["browser_prompt"]


def test_browser_instruction():
    hint = talk.browser_help(True, False, True)
    assert "默认直接使用" in hint and "无需询问" in hint and "这次可以用专用窗口吗" not in hint
    assert "9222" in hint and "mcp__claude-in-chrome__" not in hint
    assert "这次可以用专用窗口吗" not in talk.browser_help(False, False, True)


def test_show_api(request, cfg, monkeypatch):
    base, app = request.getfixturevalue("server")
    path = "/api/browser/show"
    monkeypatch.setattr(app.talks, "start", lambda *a: pytest.fail("不应继续办理"))
    shown = []
    monkeypatch.setattr(browser, "show", lambda: shown.append(1) or True)
    assert call(base, path, {}, origin="https://evil.example")[0] == 403
    settings.update(cfg, browser=False)
    assert not call(base, path, {})[1]["ok"]
    settings.update(cfg, browser=True)
    settings.update(cfg, disabled=True)
    assert not call(base, path, {})[1]["ok"]
    settings.update(cfg, disabled=False)
    with monkeypatch.context() as guest:
        guest.setattr(cfg, "guest", True)
        assert not call(base, path, {})[1]["ok"]
    assert not shown
    assert call(base, path, {}) == (200, {"ok": True})
    assert shown == [1]
    monkeypatch.setattr(browser, "show", lambda: False)
    assert not call(base, path, {})[1]["ok"]


def test_show_window(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(browser, "HOME", tmp_path)
    monkeypatch.setattr(browser, "ensure", lambda: True)
    monkeypatch.setattr(oslib, "activate_chrome", lambda home: calls.append(home) or True)
    pages = [{"type": "worker"}, {"type": "page", "id": "AB12"}]

    def http(port, path, method="GET"):
        assert port == browser.PORT
        calls.append((path, method))
        return json.dumps(pages).encode()
    monkeypatch.setattr(cdp, "_http", http)
    assert browser.show()
    assert calls == [("/json/list", "GET"), ("/json/activate/AB12", "GET"), tmp_path]
    pages.clear()
    assert browser.show()
    assert calls[-2:] == [("/json/new?about%3Ablank", "PUT"), tmp_path]
    monkeypatch.setattr(browser, "ensure", lambda: False)
    assert not browser.show()

    def unavailable():
        raise FileNotFoundError("private path")

    monkeypatch.setattr(browser, "ensure", unavailable)
    assert not browser.show()


@pytest.mark.parametrize("targets", [{}, [{"type": "page", "id": "../bad"}]])
def test_invalid_targets(monkeypatch, targets):
    monkeypatch.setattr(cdp, "_http", lambda port, path: json.dumps(targets))
    with pytest.raises(cdp.CDPError):
        cdp.activate(1234)


def test_activate_only_dedicated_profile(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(oslib.sys, "platform", "darwin")

    def run(args, **kw):
        calls.append(args[-1])
        return SimpleNamespace(returncode=0, stdout="true\n")

    monkeypatch.setattr(oslib.subprocess, "run", run)
    lock = tmp_path / "SingletonLock"
    lock.symlink_to("test-host-invalid")
    assert not oslib.activate_chrome(tmp_path) and not calls
    lock.unlink()
    lock.symlink_to("test-host-123")
    assert oslib.activate_chrome(tmp_path) and calls == ["123"]


def test_browser_action_in_chat_only(cfg, con):
    from core.web import WEB
    from tests.test_talk_run import Script, drive, item

    item(con)
    sent = []
    m = talk.Manager(cfg, notify_fn=lambda *a, **kw: sent.append(kw), ready=lambda env: False)
    Script(m, ["S", ("say", "请在专用窗口里登录。"), ("end",)],
           ["S", ("say", "已经连上。"), ("end",)])
    m.start("t1")
    drive(m, con)
    tid = talk.latest(con, "t1")["id"]
    assert not sent and talk.to_json(con, cfg, tid)["browser_prompt"]
    m.start("t1", "可以了")
    drive(m, con)
    assert not sent and not talk.to_json(con, cfg, tid)["browser_prompt"]
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert "dlg-browser" not in html and "browserDialog" not in html
    assert 'id="browser-show"' in html and "d.browser_prompt" in html


@pytest.mark.parametrize("engine", ["claude", "codex", "api"])
def test_dedicated_default_even_with_old_session(cfg, con, monkeypatch, engine):
    from core import store
    from tests.test_talk_run import item

    item(con)
    settings.update(cfg, browser=True, engine=engine)
    monkeypatch.setattr(browser, "mcp", lambda work: {"browser": {"command": "node", "args": []}})
    monkeypatch.setattr(talk, "mcp_servers", lambda cfg: {})
    launched = []
    monkeypatch.setattr(browser, "ensure", lambda: launched.append(True) or True)
    m = talk.Manager(cfg, ready=lambda env: True)
    opts, _ = m._options(con, {"id": 1, "session": "previous", "home": ""}, store.get_item(con, "t1"))
    assert "no-chrome" in opts.extra_args and "browser" in opts.mcp_servers
    assert "默认直接使用" in opts.system_prompt and "mcp__claude-in-chrome__" not in opts.system_prompt
    assert not launched
    hook = opts.hooks["PreToolUse"][0].hooks[0]
    result = asyncio.run(hook({"tool_name": "mcp__browser__browser_tabs", "tool_input": {"action": "new"}}, "t1", None))
    assert result["hookSpecificOutput"]["permissionDecision"] == "allow" and launched == [True]
    assert not con.execute("select 1 from talk_asks").fetchone()
