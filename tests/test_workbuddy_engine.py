"""WorkBuddy 设置与模型路由，只用临时账号和模拟 CLI。"""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core import claude_home, codex, engine, llm, settings, store, talk
from tests.test_talk_run import item, mgr
from tests.test_web import call, server  # noqa: F401


@pytest.fixture(autouse=True)
def no_other_providers(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("不应调用其他模型")

    monkeypatch.setattr(llm, "run_claude", unexpected)
    monkeypatch.setattr(codex, "run", unexpected)
    monkeypatch.setattr(llm, "exe", lambda: "/fake/claude")
    monkeypatch.setattr(codex, "exe", lambda: None)


def test_workbuddy_http_probe_before_save(cfg, server, monkeypatch):  # noqa: F811
    from core import workbuddy, workbuddy_setup

    settings.update(cfg, engine="codex", setup="engine")
    monkeypatch.setattr(workbuddy_setup, "exe", lambda: "/fake/codebuddy")
    monkeypatch.setattr(workbuddy_setup, "status", lambda run: "ok")
    probe = Mock(side_effect=[llm.AuthError("401 secret-test"), {"n": 3}, {"n": 2}, {"n": 2}])
    monkeypatch.setattr(workbuddy, "run", probe)
    base, _ = server
    assert call(base, "/api/engine")[1]["states"]["workbuddy"] == "ok"
    probe.assert_not_called()
    for _ in range(2):
        response = call(base, "/api/engine", {"engine": "workbuddy"})[1]
        assert not response["ok"] and "secret-test" not in response["error"]
        assert settings.load(cfg)["setup"] == "engine" and engine.name(cfg) == "codex"
    assert call(base, "/api/engine", {"engine": "workbuddy"})[1]["ok"]
    assert probe.call_count == 3
    assert settings.load(cfg)["setup"] == "was"
    assert call(base, "/api/state")[1]["settings"]["engine"] == "workbuddy"
    assert call(base, "/api/engine/test", {})[1]["ok"]
    assert probe.call_count == 4
    assert call(base, "/api/engine", {"engine": "codex"})[1]["ok"]
    assert engine.name(cfg) == "codex"


def test_workbuddy_launch_setup(cfg, monkeypatch):
    from core import workbuddy_setup

    launch = Mock(return_value={"ok": True})
    monkeypatch.setattr(workbuddy_setup, "setup", launch)
    popen = Mock()
    assert engine.setup(cfg, {"engine": "workbuddy"}, popen)["ok"]
    launch.assert_called_once_with(cfg, popen)
    assert engine.name(cfg) == "claude"


def test_workbuddy_routes_model_and_media(cfg, monkeypatch):
    from core import workbuddy

    cfg = replace(cfg, extra={"workbuddy": {"model": "chosen"}, "codex": {"model": "other"}})
    ask = engine.ask(cfg)
    settings.update(cfg, engine="workbuddy")
    response = Mock(return_value={"answer": 42})
    monkeypatch.setattr(workbuddy, "run", response)
    images = [cfg.home / "task.png"]
    assert ask("问题", "要求", {}, images=images, timeout=12) == {"answer": 42}
    kw = response.call_args.kwargs
    assert kw["images"] == images and kw["timeout"] == 12 and kw["want"] == "chosen"
    assert issubclass(engine.client(cfg), workbuddy.WorkBuddyClient)
    response.side_effect = llm.AuthError("401")
    with pytest.raises(llm.AuthError):
        ask("问题", "要求", {})
    assert not engine.paused(cfg)
    assert "WorkBuddy" in engine.auth_hint(cfg)


def test_workbuddy_isolates_claude_login(cfg, monkeypatch):
    cfg = replace(cfg, extra={"work": {"env_keep": [engine.KEY, engine.URL, llm.TOKEN_ENV]}})
    settings.update(cfg, engine="workbuddy")
    monkeypatch.setattr(llm, "_held", {llm.TOKEN_ENV: "held-test"})
    for key in (engine.KEY, engine.URL, llm.TOKEN_ENV):
        monkeypatch.setenv(key, "test-value")
    monkeypatch.setattr(llm, "load_token", lambda: pytest.fail("意外读取了 Claude 的令牌"))
    monkeypatch.setattr(claude_home, "sync", lambda c: pytest.fail("意外写入了 Claude 的指令"))
    engine.prepare(cfg)
    assert engine.key_env(cfg) == {}
    assert not any(k.startswith(("ANTHROPIC_", "CLAUDE")) for k in llm.child_env(cfg))
    assert cfg.me in claude_home.instructions(cfg)
    assert engine.save(cfg, {"engine": "claude"})["ok"]
    assert engine.paused(cfg)


@pytest.mark.parametrize("other", ["codex", "claude"])
def test_workbuddy_uses_separate_talk_sessions(cfg, con, other):
    item(con)
    manager = mgr(cfg)
    tid = manager.start("t1")["talk_id"]
    version = talk.talk_dir(cfg, tid) / "tools.ver"
    settings.update(cfg, engine=other)
    manager._tools_changed(con, talk.get(con, tid))
    con.execute("update talks set session='old' where id=?", (tid,))
    settings.update(cfg, engine="workbuddy")
    assert not manager._tools_changed(con, talk.get(con, tid))["session"]
    assert version.read_text().endswith(":workbuddy")
    con.execute("update talks set session='wb' where id=?", (tid,))
    assert manager._tools_changed(con, talk.get(con, tid))["session"] == "wb"
    settings.update(cfg, engine=other)
    assert not manager._tools_changed(con, talk.get(con, tid))["session"]


def test_workbuddy_talk_checks_tools_and_uses_own_errors(cfg, con, monkeypatch):
    item(con)
    settings.update(cfg, engine="workbuddy", browser=False)
    judge = Mock(return_value=lambda *args: (False, "需确认"))
    monkeypatch.setattr(engine, "judge", judge)
    manager = mgr(cfg)
    opts, _ = manager._options(con, {"id": 1, "session": "", "home": ""}, store.get_item(con, "t1"))
    assert opts.hooks["PreToolUse"]
    judge.assert_called_once()
    for error in ("401", "rate limit"):
        message = talk._human(SimpleNamespace(subtype="error", result=error), "workbuddy")
        assert "WorkBuddy" in message and "Claude" not in message


def test_deferred_session_from_another_provider_is_not_resumed(cfg, con):
    item(con)
    manager = mgr(cfg)
    tid = manager.start("t1")["talk_id"]
    manager._tools_changed(con, talk.get(con, tid))
    con.execute("update talks set session='old', deferred='tool' where id=?", (tid,))
    settings.update(cfg, engine="workbuddy")
    row = manager._tools_changed(con, talk.get(con, tid))
    assert not row["session"] and not row["deferred"]


def test_slow_workbuddy_probe_does_not_override_a_new_choice(cfg, monkeypatch):
    from core import workbuddy

    def switch(*args, **kwargs):
        settings.update(cfg, engine="codex")
        return {"n": 2}

    monkeypatch.setattr(workbuddy, "run", switch)
    assert not engine.save(cfg, {"engine": "workbuddy"})["ok"]
    assert engine.name(cfg) == "codex"


def test_switch_does_not_change_inflight_provider(cfg):
    settings.update(cfg, engine="workbuddy")
    with engine.for_turn(cfg, "workbuddy"):
        settings.update(cfg, engine="codex")
        assert engine.name(cfg) == "workbuddy"
        assert engine.client(cfg).engine == "workbuddy"
    assert engine.name(cfg) == "codex"


def test_workbuddy_quota_during_talk(cfg, con, monkeypatch):
    import asyncio

    from core.workbuddy import WorkBuddyError

    item(con)
    settings.update(cfg, engine="workbuddy", browser=False)
    manager = mgr(cfg)
    tid = manager.start("t1")["talk_id"]

    async def fail(*args):
        raise WorkBuddyError("WorkBuddy 额度不足")

    monkeypatch.setattr(manager, "_connect", fail)
    asyncio.run(manager._session(tid, "t1"))
    assert "WorkBuddy 额度不足" in talk.get(con, tid)["error"]
